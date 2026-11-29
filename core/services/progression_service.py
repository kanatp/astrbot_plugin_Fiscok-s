"""
话题自动行进服务 (TopicProgressionService) - v2.0 拟人化状态机增强版

核心升级：
1. 三态自主状态机：
   - [CONTINUE: 下一步]：单向连续推进（故事讲述、长篇推演、工作汇报），5秒后自动发起下一轮；
   - [WAIT: 期待用户行动]：交互式多步任务（如健身打卡、辅导教学），交待完本阶段后安静等待用户在现实中行动，
     不进行无意义的主动轰炸；用户发来消息后携期待上下文接续推进；
   - [DONE]：任务圆满收尾。
2. 全量继承角色人设与情感羁绊：
   推进请求不再使用空白系统提示词，完整注入原生人设基线、自我设定、隔离情绪与四阶羁绊指南，
   杜绝模型退化为冰冷机器人的“元提示词失控”。
3. 元状态旁白自语过滤（Meta-hallucination Filter）：
   自动检测并滤除类似“（当前阶段输出）”、“（静默监听持续中...）”等内部状态机自语，
   若整轮无实际聊天内容则静默挂起，绝不将系统旁白发给用户。
4. 严格规范的日志追踪：
   - ［log］开启了持续进行任务
   - ［log］在发送下一任务前等待中
   - ［log］收到用户信息，重置等待时间
   - ［log］下一请求已发送
   - ［log］模型判断任务完成（注：用户终止也输出这个）
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from ..api.provider_utils import get_aux_provider

_PROGRESSION_TAG_RE = re.compile(
    r'\[(CONTINUE\s*:[^\]]*|WAIT\s*:[^\]]*|PAUSE\s*:[^\]]*|DONE)\]',
    re.IGNORECASE,
)
_DEFAULT_STOP_WORDS = ("停止", "停下", "别讲了", "闭嘴", "打住", "结束任务", "不用说了", "不用讲了", "退下")

# 过滤模型在纠结静默时脑补的系统元状态旁白（如中文或英文括号包裹的系统声明）
_META_HALLUCINATION_RE = re.compile(
    r'^[（\(].*?(?:当前阶段|静默监听|无新输入|等待用户|维持纯被动|无新消息产出|被动响应|系统状态|思考过程|监听持续).*?[）\)]\s*$',
    re.MULTILINE | re.IGNORECASE,
)


class ProgressionSession:
    def __init__(
        self,
        umo: str,
        user_id: str,
        nickname: str,
        task_goal: str,
        next_step: str,
        max_rounds: int = 12,
        interval_seconds: float = 5.0,
        reset_seconds: float = 3.5,
        llm_provider_id: str = "",
    ):
        self.umo = umo
        self.user_id = user_id
        self.nickname = nickname
        self.task_goal = task_goal
        self.next_step = next_step
        self.round = 1
        self.max_rounds = max(1, max_rounds)
        self.interval_seconds = max(1.0, interval_seconds)
        self.reset_seconds = max(1.0, reset_seconds)
        self.llm_provider_id = llm_provider_id
        self.pending_user_messages: List[str] = []
        self.timer_task: Optional[asyncio.Task] = None
        self.state = "continue"  # "continue" (主动倒计时) 或 "wait_user" (安静等待用户发来新消息)
        self.wait_expectation: str = ""
        self.is_waiting: bool = False
        self.is_active: bool = True
        self.started_at: float = time.time()
        self.last_active_at: float = time.time()


class TopicProgressionService:
    def __init__(self, plugin: Any):
        self.plugin = plugin
        self._sessions: Dict[str, ProgressionSession] = {}

    def is_active(self, umo: str) -> bool:
        session = self._sessions.get(umo)
        return bool(session and session.is_active)

    def get_session(self, umo: str) -> Optional[ProgressionSession]:
        return self._sessions.get(umo)

    def get_all_active_sessions(self) -> List[Dict[str, Any]]:
        result = []
        for umo, s in self._sessions.items():
            if s.is_active:
                result.append({
                    "umo": umo,
                    "user_id": s.user_id,
                    "nickname": s.nickname,
                    "task_goal": s.task_goal,
                    "next_step": s.next_step,
                    "state": s.state,
                    "wait_expectation": s.wait_expectation,
                    "round": s.round,
                    "max_rounds": s.max_rounds,
                    "is_waiting": s.is_waiting,
                    "pending_count": len(s.pending_user_messages),
                    "started_at": s.started_at,
                })
        return result

    def stop_session(self, umo: str, reason: str = "") -> bool:
        session = self._sessions.pop(umo, None)
        if not session:
            return False

        session.is_active = False
        session.is_waiting = False
        if session.timer_task and not session.timer_task.done():
            session.timer_task.cancel()

        log_reason = f"（{reason}）" if reason else ""
        logger.info(f"[Fiscok's][progression] ［log］模型判断任务完成{log_reason}")
        return True

    def check_and_strip_tags(self, text: str) -> Tuple[str, Optional[str], Optional[str], bool]:
        """
        从文本中检查并裁剪三态控制标记，同时过滤元状态自语。
        :return: (clean_text, next_step, wait_expectation, is_done)
        """
        if not text:
            return text, None, None, False

        match = _PROGRESSION_TAG_RE.search(text)
        tag_type = None
        tag_val = None

        if match:
            raw_tag = match.group(1).strip()
            text = _PROGRESSION_TAG_RE.sub('', text).strip()
            if raw_tag.upper() == "DONE":
                tag_type = "DONE"
            elif ":" in raw_tag:
                kind, val = raw_tag.split(":", 1)
                tag_type = kind.strip().upper()
                tag_val = val.strip()

        # 过滤模型可能产生的元状态旁白（如“（当前阶段输出）”、“（静默监听...）”）
        clean_text = _META_HALLUCINATION_RE.sub('', text).strip()
        clean_text = re.sub(r'\n{3,}', '\n\n', clean_text).strip()

        if tag_type == "DONE":
            return clean_text, None, None, True
        if tag_type == "CONTINUE":
            return clean_text, tag_val or "接续推进下一阶段", None, False
        if tag_type in ("WAIT", "PAUSE"):
            return clean_text, None, tag_val or "等待用户完成打卡或提供反馈", False

        return clean_text, None, None, False

    def on_model_reply(
        self,
        umo: str,
        user_id: str,
        nickname: str,
        raw_text: str,
        config: Dict[str, Any],
    ) -> str:
        """模型回复产生后分析状态"""
        clean_text, next_step, wait_exp, is_done = self.check_and_strip_tags(raw_text)

        if not config.get("available", True):
            return clean_text

        if is_done:
            if self.is_active(umo):
                self.stop_session(umo, "模型任务达成 [DONE]")
            return clean_text

        is_group = ":group:" in umo or ":group_message:" in umo
        if is_group and not config.get("allow_group", True):
            return clean_text

        max_rounds = int(config.get("max_rounds", 12) or 12)
        interval = float(config.get("interval_seconds", 5.0) or 5.0)
        reset_sec = float(config.get("reset_seconds_on_user_input", 3.5) or 3.5)
        llm_provider = str(config.get("llm_provider_id", "") or "")

        # 情况 1: 遇到 [WAIT: expectation] 进入等待用户交互挂起态
        if wait_exp:
            session = self._sessions.get(umo)
            if not session or not session.is_active:
                task_goal = clean_text[:80] + ("…" if len(clean_text) > 80 else "")
                session = ProgressionSession(
                    umo=umo,
                    user_id=user_id,
                    nickname=nickname,
                    task_goal=task_goal,
                    next_step="",
                    max_rounds=max_rounds,
                    interval_seconds=interval,
                    reset_seconds=reset_sec,
                    llm_provider_id=llm_provider,
                )
                self._sessions[umo] = session
                logger.info(f"[Fiscok's][progression] ［log］开启了持续进行任务（交互式挂起态: 等待用户「{wait_exp}」）")

            session.state = "wait_user"
            session.wait_expectation = wait_exp
            session.is_waiting = True
            # 取消自动定时器，安静等待用户在现实中行动或发送消息
            if session.timer_task and not session.timer_task.done():
                session.timer_task.cancel()
            session.timer_task = None
            logger.info(f"[Fiscok's][progression] 任务进入阶段性静默挂起：安静等待用户反馈（期待: {wait_exp}）")
            return clean_text

        # 情况 2: 遇到 [CONTINUE: next_step] 单向长任务连续推进
        if next_step:
            session = self._sessions.get(umo)
            if not session or not session.is_active:
                task_goal = clean_text[:80] + ("…" if len(clean_text) > 80 else "")
                session = ProgressionSession(
                    umo=umo,
                    user_id=user_id,
                    nickname=nickname,
                    task_goal=task_goal,
                    next_step=next_step,
                    max_rounds=max_rounds,
                    interval_seconds=interval,
                    reset_seconds=reset_sec,
                    llm_provider_id=llm_provider,
                )
                self._sessions[umo] = session
                logger.info(f"[Fiscok's][progression] ［log］开启了持续进行任务（会话: {umo}）")
            else:
                session.state = "continue"
                session.next_step = next_step
                session.round += 1

            self._schedule_next_step(session)

        return clean_text

    async def handle_user_intercept(self, event: Any, config: Dict[str, Any]) -> bool:
        """
        在用户消息到达时进行拦截处理。
        支持：终止词安全退出、挂起态精准接续、等待倒计时重置。
        """
        umo = getattr(event, "unified_msg_origin", "")
        session = self._sessions.get(umo)
        if not session or not session.is_active:
            return True

        message = (getattr(event, "message_str", "") or "").strip()
        if not message:
            return True

        # 检查是否命中终止关键词
        stop_keywords_raw = str(config.get("stop_keywords", "") or "")
        stop_words = [w.strip() for w in re.split(r'[,，\s]+', stop_keywords_raw) if w.strip()]
        if not stop_words:
            stop_words = list(_DEFAULT_STOP_WORDS)

        if any(w in message for w in stop_words):
            self.stop_session(umo, "用户输入终止指令")
            if hasattr(event, "stop_event"):
                event.stop_event()
            try:
                await self.plugin.context.send_message(
                    umo, MessageChain(chain=[Plain("好的，持续任务已为你停止啦~")])
                )
            except Exception:
                pass
            return False

        # 如果会话处于 [WAIT] 挂起态（例如等待用户打卡照或回复）：
        # 用户的这次输入就是关键的驱动输入！立即激活引擎执行下一轮接续！
        if session.state == "wait_user":
            session.pending_user_messages.append(message)
            logger.info(f"[Fiscok's][progression] 收到用户挂起反馈，激活接续推进: {message[:40]}")
            session.state = "continue"
            session.is_waiting = False
            session.round += 1
            if hasattr(event, "stop_event"):
                event.stop_event()
            asyncio.create_task(self._execute_next_step(session))
            return False

        # 如果会话处于 [CONTINUE] 倒计时等待窗口：
        if session.is_waiting:
            session.pending_user_messages.append(message)
            logger.info(f"[Fiscok's][progression] ［log］收到用户信息，重置等待时间（内容: {message[:40]}）")
            if session.timer_task and not session.timer_task.done():
                session.timer_task.cancel()
            session.timer_task = asyncio.create_task(
                self._wait_and_proceed(session, delay=session.reset_seconds)
            )
            if hasattr(event, "stop_event"):
                event.stop_event()
            return False

        return True

    def _schedule_next_step(self, session: ProgressionSession) -> None:
        session.is_waiting = True
        if session.timer_task and not session.timer_task.done():
            session.timer_task.cancel()

        logger.info(f"[Fiscok's][progression] ［log］在发送下一任务前等待中（预计等待 {session.interval_seconds:.1f}s）")
        session.timer_task = asyncio.create_task(
            self._wait_and_proceed(session, delay=session.interval_seconds)
        )

    async def _wait_and_proceed(self, session: ProgressionSession, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        session.is_waiting = False
        if not session.is_active or session.state == "wait_user":
            return

        await self._execute_next_step(session)

    def _assemble_system_prompt(self, session: ProgressionSession) -> str:
        """为自主推进任务完整继承当前会话的人设基线、情绪、好感度与羁绊指南"""
        parts = []
        try:
            # 1. 尝试获取 AstrBot 原生人设
            persona_mgr = getattr(self.plugin.context, "persona_manager", None)
            if persona_mgr and hasattr(persona_mgr, "personas_v3"):
                for p in persona_mgr.personas_v3:
                    if p.get("prompt"):
                        parts.append(str(p["prompt"]).strip())
                        break
        except Exception:
            pass

        # 2. 演化自我设定
        overlay = str(getattr(self.plugin, "_persona_overlay", "") or "").strip()
        if overlay and self.plugin.config.get("persona_evolution_config", {}).get("available", False):
            parts.append(f"你的自我设定：{overlay}")

        # 3. 隔离情绪与好感羁绊
        if hasattr(self.plugin, "emotion_service") and self.plugin.emotion_service:
            current_emo = self.plugin.get_current_emotion(session.umo)
            affinity = self.plugin.data_manager.get_user_affinity(session.user_id, session.nickname)
            bond_stage, stage_guidance = self.plugin.emotion_service.get_bond_stage(affinity)
            parts.append(
                f"<关系与状态>\n"
                f"当前心情：{current_emo}\n"
                f"对「{session.nickname}」的好感度：{affinity}/100\n"
                f"羁绊关系：{bond_stage}\n"
                f"相处指南：{stage_guidance}\n"
                f"表达要求：始终严格保持角色人设的可爱口吻，禁止使用系统监督员、客观公文式或冷冰冰的旁白；不要输出诸如“（当前阶段输出）”、“（静默监听持续中）”等状态声明。\n"
                f"</关系与状态>"
            )

        return "\n\n".join(parts)

    async def _execute_next_step(self, session: ProgressionSession) -> None:
        umo = session.umo
        if session.round > session.max_rounds:
            self.stop_session(umo, f"已达最大连续推进轮数上限 ({session.max_rounds})")
            return

        logger.info(f"[Fiscok's][progression] ［log］下一请求已发送（第 {session.round} 轮）")

        user_interruption = ""
        if session.pending_user_messages:
            merged_user_msg = "；".join(session.pending_user_messages)
            session.pending_user_messages.clear()
            if session.wait_expectation:
                user_interruption = (
                    f"\n【用户根据你之前的期待给出了反馈】：{merged_user_msg}\n"
                    f"（你之前在等待用户：{session.wait_expectation}。现在用户已经行动/给出了反馈，请亲切地针对反馈予以评价或解答，并顺畅接续后续内容！）\n"
                )
                session.wait_expectation = ""
            else:
                user_interruption = (
                    f"\n【用户在中途提出的反馈/疑问】：{merged_user_msg}\n"
                    f"（请先自然切题地回应并解答用户的疑问，然后再顺畅地接续后续任务内容）\n"
                )

        step_prompt = (
            f"请自主推进当前正在进行的任务：\n"
            f"【任务总体目标】：{session.task_goal}\n"
            f"【当前阶段推进要求】：{session.next_step or '继续接续后续内容'}\n"
            f"{user_interruption}"
            f"【控制标记规范】：\n"
            f"1. 如果当前任务需要给对方留出在现实中行动或思考的时间（例如需要对方发打卡照、测数据、去现场等），请在末尾附带 [WAIT: 简述等待对方做什么]；\n"
            f"2. 如果属于单方面连续长篇推演/讲故事/汇报，请在末尾附带 [CONTINUE: 下一步做什么]；\n"
            f"3. 如果任务全部圆满结束，请在末尾附带 [DONE]。\n"
            f"重要原则：只输出角色对话内容本身，绝对不要输出任何系统旁白或带括号的状态自言自语（如禁止输出类似“（静默监听中）”）。"
        )

        try:
            context = self.plugin.context
            provider = await get_aux_provider(context, session.llm_provider_id)
            contexts = await self.plugin.conversation_contexts(umo, limit=8)
            system_prompt = self._assemble_system_prompt(session)

            response = await provider.text_chat(
                prompt=step_prompt,
                contexts=contexts,
                system_prompt=system_prompt,
            )
            raw_reply = str(getattr(response, "completion_text", "") or "").strip()
            if not raw_reply:
                self.stop_session(umo, "模型返回为空")
                return

            clean_text, next_step, wait_exp, is_done = self.check_and_strip_tags(raw_reply)

            # 如果清洗完后为空（例如模型只输出了元状态旁白），则不发废话
            if not clean_text:
                logger.info(f"[Fiscok's][progression] 本轮模型仅产生内部元状态自语，已自动过滤且不发送空消息")
                if is_done:
                    self.stop_session(umo, "模型任务目标达成")
                elif wait_exp:
                    session.state = "wait_user"
                    session.wait_expectation = wait_exp
                    session.is_waiting = True
                return

            await self._send_progression_reply(umo, clean_text)
            await self.plugin._append_assistant_history(umo, clean_text)

            if is_done:
                self.stop_session(umo, "模型任务目标达成")
            elif wait_exp:
                session.state = "wait_user"
                session.wait_expectation = wait_exp
                session.is_waiting = True
                logger.info(f"[Fiscok's][progression] 任务进入阶段性静默挂起：等待用户「{wait_exp}」")
            elif next_step:
                session.state = "continue"
                session.round += 1
                session.next_step = next_step
                self._schedule_next_step(session)
            else:
                self.stop_session(umo, "模型任务自然完结")

        except Exception as e:
            logger.warning(f"[Fiscok's][progression] 执行自主推进请求异常: {e}")
            self.stop_session(umo, f"异常中断: {e}")

    async def _send_progression_reply(self, umo: str, text: str) -> None:
        if not text:
            return

        seg_cfg = self.plugin.config.get("segmented_parser_config", {})
        if seg_cfg.get("available", False):
            lines = [line.strip() for line in text.split("\n") if line.strip()]
            base_interval = float(seg_cfg.get("send_interval", 0.5) or 0.5)
            dynamic_typing = seg_cfg.get("dynamic_typing", True)

            for i, line in enumerate(lines):
                if dynamic_typing and hasattr(self.plugin, "typing_service"):
                    delay = self.plugin.typing_service.calculate_delay(line, base=base_interval)
                else:
                    delay = base_interval

                if i > 0 and delay > 0:
                    await asyncio.sleep(delay)

                await self.plugin.context.send_message(
                    umo, MessageChain(chain=[Plain(line)])
                )
        else:
            await self.plugin.context.send_message(
                umo, MessageChain(chain=[Plain(text)])
            )
