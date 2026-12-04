from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, register
from astrbot.api.provider import ProviderRequest
from astrbot.api import logger, AstrBotConfig
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.api.message_components import Node, Plain, Image, Nodes, Reply, Forward, At

from .core.api.bili_apis import get_bvid
from .core.api.storage_apis import DataManager
from .core.api.meme_apis import generate_meme_description
from .core.api.emotion_apis import analyze_emotion_state
from .core.api.provider_utils import close_aux_providers
from .core.api.topic_memory_apis import (
    get_text_embedding,
    extract_topic_memories,
    retrieve_topics,
    resolve_embedding_provider,
)
from .core.api.topic_tracking_apis import decide_topic_continuation
from .core.api.proactive_chat_apis import generate_proactive_message
from .core.api.persona_evolution_apis import evolve_persona
from .core.api.personal_memory_apis import (
    extract_personal_memories,
    find_similar_memory,
    retrieve_memories,
)
from .core.api.persona_image_apis import (
    list_persona_images,
    resolve_persona_image,
    resolve_reference_image,
    format_image_list,
)
from .core.api.wiro_image_apis import generate_image
from astrbot.core.message.message_event_result import MessageChain
from .core.prompts import (
    format_meme_placeholder_injection,
    format_persona_image_injection,
    format_image_gen_injection,
    format_emotion_state_injection,
    format_persona_overlay_injection,
    format_topic_memory_injection,
    format_personal_memory_injection,
    PERSONAL_MEMORY_CATEGORY_LABELS,
)
from .core.prompt_library import PromptLibrary, get_prompt
from .core.services import (
    NicknameAnchorService,
    MergeService,
    EmotionService,
    TypingService,
    CommitmentTrackerService,
    PresenceService,
    ProactiveService,
    TopicProgressionService,
    CLMContextService,
)
from .core.services.progression_service import _PROGRESSION_TAG_RE
from .core.net.twitter_fetch import fetch_twitter_data, check_availability
from .core.net.instagram_fetch import create_loader, fetch_instagram_posts, fetch_instagram_stories, check_instagram_access

import subprocess
import asyncio
import random
import sys
import time
import aiohttp
import aiofiles
import json
from pathlib import Path
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from typing import List, Dict, Any, Optional
import re

# @ 机器人后等待用户下一条消息的时长（秒），与核心的等待窗口保持一致
MENTION_WAIT_SECONDS = 60

# 回复贴表情：常用 QQ 表情 ID（OneBot face 段），配置里用中文名或直接写数字 ID
FACE_PRESETS = {
    '微笑': 14, '调皮': 12, '呲牙': 13, '偷笑': 20, '可爱': 21, '白眼': 22,
    '得意': 4, '流泪': 5, '害羞': 6, '大哭': 9, '酷': 16, '疑问': 32,
    '流汗': 27, '憨笑': 28, '滑稽': 87, '赞': 75, '玫瑰': 66, '拥抱': 49,
    '抓狂': 18, '傲慢': 23, '悠闲': 29, '衰': 36, '再见': 39,
    '呲牙笑': 13, '睡': 8, '难过': 15, '发怒': 11, '尴尬': 10,
}

# 模型偶尔会把 AstrBot 注入的内部提示（<system_reminder> 等）原样复述给用户，
# 这里统一在发送前清理，避免内部信息泄露
_INTERNAL_REMINDER_BLOCK = re.compile(r'<system_reminder>.*?</system_reminder>', re.S | re.I)
_INTERNAL_REMINDER_TAG = re.compile(r'</?system_reminder>', re.I)
_INTERNAL_META_LINES = (
    re.compile(r'^\s*User ID:\s*\S+\s*,\s*Nickname:.*$', re.M | re.I),
    re.compile(r'^\s*Current datetime:\s*.*Weekday:.*$', re.M | re.I),
    re.compile(r'^\s*Group name:\s+.*$', re.M | re.I),
)


def _strip_internal_leaks(text: str) -> str:
    """清除模型误复述的内部提示、元信息行以及可能残留泄露的表情包/生图/人设图占位符与空标签"""
    if not text:
        return text
    text = _INTERNAL_REMINDER_BLOCK.sub('', text)
    text = _INTERNAL_REMINDER_TAG.sub('', text)
    for pattern in _INTERNAL_META_LINES:
        text = pattern.sub('', text)
    # 防御性清理未闭合或缺失冒号的占位符（如 [draw]描述, [pic:id], [meme:情绪], [coyote:wave] 等）
    text = re.sub(r'[\[【](?:draw|pic|meme|表情|表情包|emoji|coyote)\s*[:：].*?[\]】]', '', text, flags=re.I)
    text = re.sub(r'\[(?:draw|pic|meme|表情|表情包|emoji|coyote)\].*?(?=(?:\n|$))', '', text, flags=re.I)
    text = re.sub(r'\[/(?:draw|pic|meme|表情|表情包|emoji|coyote)\]', '', text, flags=re.I)
    text = re.sub(r'[\[【](?:draw|pic|meme|表情|表情包|emoji|coyote)\s*[:：]?\s*[\]】]', '', text, flags=re.I)
    # 防御性清理可能残留的任务控制标记
    text = re.sub(r'\[(?:CONTINUE|WAIT|PAUSE|DONE)\s*[:：]?.*?\]', '', text, flags=re.I)
    # 彻底清理孤立的空方括号或空中文括号（如 [] 或 【】 或 [ ] 等）
    text = re.sub(r'[\[【]\s*[\]】]', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    return text


@register("Fiscok-s Plugins", "Fiscok", "Fiscok自用插件", "3.5")
class Core(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.running = True

        self.config = config
        self.plugin_data_path = get_astrbot_data_path() + "/plugin_data/" + self.name
        self.data_manager = DataManager(self.plugin_data_path, config)
        # 提示词库：只由插件 WebUI 维护，不进入 AstrBot 插件配置
        self.prompt_library = PromptLibrary(self)

        # 初始化核心服务层（用户身份锚定、消息合并、情绪隔离衰减、拟真打字、在场协同、约定关怀、主动聊天持久化、话题自动行进）
        self.nickname_service = NicknameAnchorService(self.data_manager.root)
        self.merge_service = MergeService()
        self.emotion_service = EmotionService(self.data_manager, self.config)
        self.typing_service = TypingService()
        self.presence_service = PresenceService()
        self.commitment_service = CommitmentTrackerService(self.data_manager.root)
        self.proactive_service = ProactiveService(self.data_manager.root)
        self.progression_service = TopicProgressionService(self)
        self.clm_context_service = CLMContextService(self, self.data_manager.root)

        # 后台任务：辅助调用（情绪分析/表情包学习）异步执行，避免阻塞主对话
        self._background_tasks: set = set()
        self._emotion_lock = asyncio.Lock()
        self._emotion_pending: set = set()
        self._topic_pending: set = set()

        # 个人长期记忆（仅私聊）：抽取任务防重与按用户的消息计数
        self._personal_memory_pending: set = set()
        self._personal_memory_counters: Dict[str, int] = {}

        # 群聊话题跟踪会话（umo -> 会话状态），仅内存驻留
        self._topic_sessions: Dict[str, Dict] = {}

        # 主动发起聊天：群聊最近消息缓冲与各群发言状态（由 ProactiveService 持久化托管）
        self._group_recent: Dict[str, List[str]] = {}
        self._group_last_activity: Dict[str, float] = {}
        self._proactive_states: Dict[str, Dict] = self.proactive_service.all_states()

        # 连续消息合并：同一会话中短期内连发的几条消息（由 MergeService 状态托管）
        self._merge_pending: Dict[str, Dict] = {}

        # @ 后的等待窗口：核心等待要等首次回复生成完才注册，这里提前登记补上空窗
        self._mention_waiting: Dict[str, tuple] = {}

        # 桌面端被裁剪的图片/表情包意图：不进入可见文本，但交给动作规划器编排
        self._suzu_clipped_tags: Dict[str, Dict[str, List[str]]] = {}

        # 人设演化：插件侧可演化、可回滚的“自我设定”，与原生人设叠加注入
        self._persona_overlay = str(self.data_manager.get_evolved_persona().get('persona', '') or '')
        self._persona_recent: Dict[str, List[str]] = {}
        self._persona_reply_count = 0
        self._persona_evolve_pending = False

        self.rssHub_base_url = self.config.get('twitter_subscription_config', {}).get("rssHub_url", "")
        self.rssHub_port = self.config.get('twitter_subscription_config', {}).get("rssHub_port", 1200)
        self.rssHub_full_url = f"{self.rssHub_base_url}:{self.rssHub_port}" if self.rssHub_base_url else ""
        if not self.rssHub_base_url:
            logger.warning(f"[Fiscok's][twitter_push]未配置 RSSHub 基础 URL，推特订阅功能将无法使用，请在配置中添加 rsshub_base_url")

        # 添加缓存轮询更新任务
        asyncio.create_task(self.twitter_cache_update())

        # 添加定时推送推特内容任务
        self.timer = AsyncIOScheduler()
        time_list = self.config.get('twitter_subscription_config', {}).get("twitter_push_time", [])
        for time_str in time_list:
            self.timer.add_job(
                self.twitter_scheduled_push,
                'cron',
                hour=int(time_str.split(":")[0]),
                minute=int(time_str.split(":")[1])
            )

        # --- 加载统一 cookie 文件 ---
        self.cookies_path = Path(self.plugin_data_path) / "cookies.json"
        self.cookies = self._load_cookies()

        # --- Instagram 订阅初始化 ---
        self.ins_loader = None
        ins_config = self.config.get('instagram_subscription_config', {})
        if ins_config.get('instagram_subscription_available', False):
            ins_cookies = self.cookies.get('instagram', {})
            self.ins_loader = create_loader(ins_cookies)
            if self.ins_loader:
                asyncio.create_task(self.instagram_cache_update())
                for time_str in ins_config.get('instagram_push_time', []):
                    self.timer.add_job(
                        self.instagram_scheduled_push,
                        'cron',
                        hour=int(time_str.split(":")[0]),
                        minute=int(time_str.split(":")[1])
                    )
                logger.info("[Fiscok's][instagram] Instagram 订阅功能已初始化")
            else:
                logger.warning("[Fiscok's][instagram] Instagram cookies 无效或未配置，订阅功能未启用")

        # 启动定时任务
        self.timer.start()

        # 小铃桌面端桥接（可选，配置 suzu_bridge_config 后启用）
        self.suzu_bridge = None
        self._init_suzu_bridge(config)

        # 主动发起聊天：周期性检查冷场群聊
        self._spawn_background(self._proactive_loop())

        # 话题跟踪：后台巡检空闲超时，避免没有新消息时话题一直不结束
        self._spawn_background(self._topic_session_loop())

        # 情绪半衰衰减巡检：平滑恢复长时间未互动的会话情绪
        self._spawn_background(self._emotion_decay_loop())

        # 机器人自主日常生活日程引擎：夜间自动规划
        self._spawn_background(self._bot_life_schedule_loop())
        self._spawn_background(self._ensure_today_life_schedule())

    async def _emotion_decay_loop(self):
        """周期性巡检情绪惯性并平滑衰减"""
        while self.running:
            try:
                await asyncio.sleep(900)
                if hasattr(self, "emotion_service") and self.emotion_service:
                    await self.emotion_service.decay_heartbeat(decay_minutes=45.0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[Fiscok's][emotion] 情绪半衰期衰减巡检异常: {e}")
                await asyncio.sleep(60)

    async def _ensure_today_life_schedule(self):
        """启动后延迟 5 秒检查今日自主日程是否已生成，未生成则在后台规划"""
        await asyncio.sleep(5)
        life_cfg = self.config.get('bot_life_config', {})
        if not life_cfg.get('available', True):
            return
        today_str = time.strftime("%Y-%m-%d", time.localtime())
        if self.proactive_service._daily_life.get("date") != today_str:
            logger.info(f"[Fiscok's][bot_life] 今日 ({today_str}) 自主生活日程尚未生成，正在启动后台初始化规划...")
            await self._generate_today_life_schedule()

    async def _bot_life_schedule_loop(self):
        """每夜自动巡检并生成下一天/今天的自主生活日程"""
        while self.running:
            try:
                await asyncio.sleep(600)  # 每 10 分钟检查一次
                life_cfg = self.config.get('bot_life_config', {})
                if not life_cfg.get('available', True) or not life_cfg.get('auto_generate_daily', True):
                    continue
                lt = time.localtime()
                gen_hour = int(life_cfg.get('generate_hour', 3) or 3)
                today_str = time.strftime("%Y-%m-%d", lt)
                if self.proactive_service._daily_life.get("date") != today_str:
                    if lt.tm_hour >= gen_hour:
                        await self._generate_today_life_schedule()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[Fiscok's][bot_life] 日程巡检异常: {e}")
                await asyncio.sleep(60)

    async def _generate_today_life_schedule(self) -> bool:
        """调用模型自主规划今日生活日程"""
        life_cfg = self.config.get('bot_life_config', {})
        provider_id = str(life_cfg.get('llm_provider_id', '') or '')
        persona_prompt = self._persona_overlay or ""
        recent_topics = ""
        try:
            # 提取近期话题记忆辅助日程主题
            topics = self.data_manager.get_all_topics() if hasattr(self.data_manager, "get_all_topics") else []
            if topics:
                recent_topics = "、".join([t.get('text', '')[:20] for t in topics[-4:] if t.get('text')])
        except Exception:
            pass
        return await self.proactive_service.generate_daily_schedule(
            context=self.context,
            provider_id=provider_id,
            prompt_library=self.prompt_library,
            persona_prompt=persona_prompt,
            recent_topics=recent_topics,
        )

    @property
    def current_emotion(self) -> str:
        """获取默认隔离情绪（兼容未指定会话的旧代码或 Live2D 桌面端）"""
        desktop_uid = str(getattr(getattr(self, "suzu_bridge", None), "memory_user_id", "") or "default_private")
        if hasattr(self, "emotion_service") and self.emotion_service:
            return self.emotion_service.get_current_emotion(desktop_uid)
        return "平静"

    @current_emotion.setter
    def current_emotion(self, value: str):
        desktop_uid = str(getattr(getattr(self, "suzu_bridge", None), "memory_user_id", "") or "default_private")
        if hasattr(self, "emotion_service") and self.emotion_service:
            self.emotion_service.set_emotion(desktop_uid, value)

    def get_current_emotion(self, scope_key: str) -> str:
        """获取指定会话或用户当前的情绪状态（带惯性自然衰减）"""
        if hasattr(self, "emotion_service") and self.emotion_service:
            return self.emotion_service.get_current_emotion(scope_key)
        return "平静"

    @filter.event_message_type(filter.EventMessageType.ALL, priority=sys.maxsize - 5)
    async def anchor_user_identity_on_message(self, event: AstrMessageEvent):
        """
        在消息到达时统一锚定用户 ID 与首次登记固定昵称，防止后续所有处理逻辑中昵称漂移；
        同时记录 QQ 端的活跃在场状态与作息时段。
        """
        try:
            sender_id = event.get_sender_id()
            if sender_id and sender_id != event.get_self_id():
                self.nickname_service.anchor_event(event)
                self.presence_service.record_qq_active(sender_id)
                self.proactive_service.record_user_activity_hour(sender_id)
        except Exception as e:
            logger.warning(f"[Fiscok's][identity] 锚定用户身份失败: {e}")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def meme_learn_on_message(self, event: AstrMessageEvent):
        """
        在每次收到消息时触发表情包偷取判定（后台异步执行，不阻塞主对话）
        """
        # 桌面端注入的截图是当前画面，不是用户发来的表情包，跳过偷取
        if event.get_extra('_suzu_pipeline'):
            return
        meme_config = self.config.get('meme_config', {})
        if not meme_config.get('meme_available', False):
            return

        # 忽略引用和转发消息
        if event.message_obj and event.message_obj.message:
            for component in event.message_obj.message:
                if isinstance(component, (Reply, Forward)):
                    return

        # 偷取概率随表情包数量衰减
        learn_max = meme_config.get('emoji_learn_max', 0.3)
        learn_min = meme_config.get('emoji_learn_min', 0.02)
        current_count = self.data_manager.get_meme_count()
        max_cache = meme_config.get('meme_cache_size', 200)
        learn_probability = learn_max - (learn_max - learn_min) * min(current_count / max_cache, 1.0)
        learn_probability = max(learn_probability, learn_min)

        if random.random() >= learn_probability:
            return

        # 同步提取图片地址与来源后再交给后台任务，避免 event 被回收/复用后读到错误数据
        image_urls = self._extract_emoji_urls(event)
        if not image_urls:
            return
        source = f"group_{event.get_group_id()}" if event.get_group_id() else "private"
        self._spawn_background(self._learn_meme_from_message(image_urls, source, meme_config))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def ensure_user_affinity_on_message(self, event: AstrMessageEvent):
        """
        在每次收到消息时确保该用户的好感度记录已初始化（新用户从初始值开始，默认 50）
        """
        emotion_config = self.config.get('emotion_config', {})
        if not emotion_config.get('available', False):
            return

        sender_id = event.get_sender_id()
        if not sender_id or sender_id == event.get_self_id():
            return

        try:
            self.data_manager.get_user_affinity(sender_id, event.get_sender_name())
        except Exception as e:
            logger.warning(f"[Fiscok's][emotion] 初始化用户好感度失败: {e}")

    @filter.event_message_type(filter.EventMessageType.ALL, priority=sys.maxsize)
    async def empty_mention_wait_on_message(self, event: AstrMessageEvent):
        """
        @ 机器人后进入“等待下一条消息”窗口。

        核心实现的等待要等首次回复生成完成后才注册，用户抢在回复前发下一条
        （尤其语音/图片这类没有文字的消息）会漏掉；这里在收到 @ 的当下就登记，
        把这段空窗补上。仅当核心的 empty_mention_waiting 开启时生效。
        """
        try:
            umo = event.unified_msg_origin
            sender_id = event.get_sender_id()
            if not sender_id or sender_id == event.get_self_id():
                return

            try:
                astrbot_config = self.context.get_config(umo=umo)
            except Exception:
                return
            if not astrbot_config.get('platform_settings', {}).get('empty_mention_waiting', True):
                return

            now = time.time()
            pending = self._mention_waiting.get(umo)
            if pending:
                if now - pending[1] > MENTION_WAIT_SECONDS:
                    self._mention_waiting.pop(umo, None)
                elif pending[0] == sender_id:
                    # 同一个人在下一条消息里没带 @：补一次唤醒
                    self._mention_waiting.pop(umo, None)
                    if not event.is_at_or_wake_command:
                        event.is_at_or_wake_command = True
                        event.is_wake = True
                        logger.info(f"[Fiscok's][wait] @ 后的下一条消息已唤醒：{umo}")

            # 本条本身就是“只有 @”或“只有唤醒前缀”：登记等待
            messages = event.get_messages()
            if len(messages) != 1:
                return
            component = messages[0]
            is_empty_mention = isinstance(component, At) and str(component.qq) == str(event.get_self_id())
            if not is_empty_mention:
                wake_prefix = astrbot_config.get('wake_prefix', [])
                if isinstance(wake_prefix, str):
                    wake_prefix = [wake_prefix]
                text = str(getattr(component, 'text', '') or '').strip()
                is_empty_mention = isinstance(component, Plain) and bool(text) and text in [
                    str(prefix) for prefix in wake_prefix if str(prefix)
                ]
            if is_empty_mention:
                self._mention_waiting[umo] = (sender_id, now)
                while len(self._mention_waiting) > 500:
                    self._mention_waiting.pop(next(iter(self._mention_waiting)))
        except Exception as e:
            logger.warning(f"[Fiscok's][wait] 处理 @ 等待窗口失败: {e}")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def topic_learn_on_message(self, event: AstrMessageEvent):
        """
        在每次收到消息时触发话题记忆判定（后台异步执行，不阻塞主对话）
        """
        topic_config = self.config.get('topic_memory_config', {})
        if not topic_config.get('available', False):
            return

        # 忽略引用和转发消息
        if event.message_obj and event.message_obj.message:
            for component in event.message_obj.message:
                if isinstance(component, (Reply, Forward)):
                    return

        # 概率节流，控制辅助 LLM 成本
        if random.random() >= topic_config.get('analyze_probability', 0.2):
            return

        message = event.message_str
        if not message:
            return

        # 同步取出必要信息后再交给后台任务，避免 event 被回收/复用后读到错误数据
        sender_id = event.get_sender_id()
        if not sender_id or sender_id == event.get_self_id():
            return
        self._schedule_topic_learning(
            sender_id, event.get_sender_name(), message, topic_config, event.unified_msg_origin
        )

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def personal_memory_learn_on_message(self, event: AstrMessageEvent):
        """
        个人长期记忆：仅私聊触发，按条数节流，后台异步抽取“原子事实”写入该用户记忆
        """
        memory_config = self.config.get('personal_memory_config', {})
        if not memory_config.get('available', False):
            return

        # 仅私聊
        if event.get_group_id():
            return

        sender_id = event.get_sender_id()
        if not sender_id or sender_id == event.get_self_id():
            return

        message = (event.message_str or '').strip()
        if not message or message.startswith(('/', '／')):
            return

        every = max(1, int(memory_config.get('extract_every_messages', 6) or 6))
        count = self._personal_memory_counters.get(sender_id, 0) + 1

        # 用户在纠正/否认记忆：不等抽取周期，立即处理
        correction_cues = ('记错', '记岔', '更正', '别记', '忘掉', '说错', '删掉', '不是这样', '不是这个')
        is_correction = any(cue in message for cue in correction_cues)
        if not is_correction and count < every:
            self._personal_memory_counters[sender_id] = count
            return
        self._personal_memory_counters[sender_id] = 0

        self._learn_personal_memory(
            sender_id,
            event.get_sender_name() or '对方',
            message,
            memory_config,
        )

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def topic_tracking_on_message(self, event: AstrMessageEvent):
        """
        群聊话题跟踪：机器人发言后开启话题，在话题存续期间判定新消息是否相关，
        由模型决定是否续聊以及何时结束参与
        """
        track_config = self.config.get('topic_tracking_config', {})
        if not track_config.get('available', False):
            return

        # 仅处理群聊，且只跟踪他人消息（忽略机器人自己发出的消息）
        if not event.get_group_id():
            return
        sender_id = event.get_sender_id()
        if not sender_id or sender_id == event.get_self_id():
            return

        umo = event.unified_msg_origin
        session = self._topic_sessions.get(umo)
        if session is None:
            return

        message = (event.message_str or '').strip()
        # 忽略空消息与斜杠指令
        if not message or message.startswith(('/', '／')):
            return

        nickname = event.get_sender_name() or '群友'
        ttl = float(track_config.get('ttl_seconds', 90) or 0)

        # 空闲超时：长时间无人发言则结束
        if ttl > 0 and time.time() - session.get('last_active', 0) > ttl:
            self._end_topic_session(umo, '空闲超时')
            return

        self._append_recent(session, nickname, message, track_config)
        # 有新消息即视为群聊仍活跃，空闲超时从最后一条消息开始计算
        session['last_active'] = time.time()

        # 被 @/唤醒：本体将直接回复，此处只记录并保活
        if event.is_at_or_wake_command:
            session['idle_since'] = 0
            return

        max_rounds = int(track_config.get('max_rounds', 8) or 0)
        if max_rounds > 0 and session.get('auto_rounds', 0) >= max_rounds:
            self._end_topic_session(umo, '达到最大续聊轮数')
            return

        # 同一话题串行判定，避免多条消息并发触发重复回复
        async with session['lock']:
            # 等待锁期间话题可能已被结束或重建
            if self._topic_sessions.get(umo) is not session:
                return
            if ttl > 0 and time.time() - session.get('last_active', 0) > ttl:
                self._end_topic_session(umo, '空闲超时')
                return
            decision = await decide_topic_continuation(
                self.context,
                provider_id=track_config.get('llm_provider_id', ''),
                nickname=nickname,
                message=message,
                topic=session.get('topic', ''),
                # 最后一条是当前消息本身，已单独作为「新消息」传入
                recent=list(session.get('recent', []))[:-1],
            )

        # 判定失败时不发言，避免误触发
        if not decision:
            logger.info(f"[Fiscok's][track] 判定无结果，跳过本次发言：{nickname}：{message[:40]}")
            return

        # 判定期间话题可能已被后台巡检结束
        if self._topic_sessions.get(umo) is not session:
            return

        logger.info(
            f"[Fiscok's][track] 判定结果 respond={decision.get('respond')} "
            f"end={decision.get('end')} | {nickname}：{message[:40]}"
        )

        # 未续上（无关或模型认为该收尾）不立即结束：
        # 从这里开始计时，持续到时长仍没人把话题接回来才真正结束；
        # 期间只要续上一次就重置计时，避免热闹群里一段无关闲聊把话题掐掉
        if decision.get('end') or not decision.get('respond'):
            idle_end = float(track_config.get('unrelated_end_seconds', 180) or 0)
            now = time.time()
            if not session.get('idle_since'):
                session['idle_since'] = now
                if idle_end > 0:
                    logger.info(
                        f"[Fiscok's][track] 本次未续上，开始无关计时 {idle_end:.0f}s"
                        f"（end={decision.get('end')}）：{nickname}：{message[:40]}"
                    )
                return

            elapsed = now - session['idle_since']
            if idle_end > 0 and elapsed >= idle_end:
                self._end_topic_session(umo, f'无关内容持续 {elapsed:.0f}s 未续上')
                return

            logger.info(
                f"[Fiscok's][track] 仍未续上，无关计时 {elapsed:.0f}/{idle_end:.0f}s"
                f"（end={decision.get('end')}）：{nickname}：{message[:40]}"
            )
            return

        session['auto_rounds'] = session.get('auto_rounds', 0) + 1
        session['idle_since'] = 0
        session['last_active'] = time.time()

        conversation = await self._get_or_create_conversation(event)
        logger.info(
            f"[Fiscok's][track] 续聊话题（第 {session['auto_rounds']} 轮，"
            f"话题：{session.get('topic', '')[:40]}）：{message[:40]}"
        )
        yield event.request_llm(
            prompt=message,
            conversation=conversation,
            system_prompt=get_prompt('topic_tracking_reply_injection'),
        )

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def proactive_buffer_on_message(self, event: AstrMessageEvent):
        """
        主动发起聊天：记录群聊最近消息与活跃时间，供判定“冷场”与生成话题参考
        """
        proactive_config = self.config.get('proactive_chat_config', {})
        is_private = not event.get_group_id()
        if is_private:
            if not proactive_config.get('private_available', False):
                return
        elif not proactive_config.get('available', False):
            return

        sender_id = str(event.get_sender_id() or "").strip()
        self_id = str(event.get_self_id() or "").strip()
        if not sender_id or (self_id and sender_id == self_id):
            return
        # 私聊主动仅对白名单用户生效（留空表示不限制）
        if is_private and not self._is_user_allowed(sender_id, proactive_config):
            return

        message = (event.message_str or '').strip()
        if not message or message.startswith(('/', '／')):
            return

        umo = event.unified_msg_origin
        self._group_last_activity[umo] = time.time()

        # 准确记录发言人称谓（带（对方）/（群友）后缀），避免在主动发言时和机器人自身混淆
        sender_name = event.get_sender_name() or ('对方' if is_private else '群友')
        if is_private and hasattr(self, "nickname_service") and self.nickname_service:
            sender_name = self.nickname_service.get_anchored_nickname(sender_id, sender_name)
        label = f"{sender_name}（对方）" if is_private else f"{sender_name}（群友）"

        self._append_group_line(
            umo, label, message, proactive_config
        )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=sys.maxsize - 10)
    async def merge_fragments_on_message(self, event: AstrMessageEvent):
        """
        连续消息合并：对方把一句话分几条发来时，先等一小会儿，
        若期间还有新消息则本条不单独回复，由最后一条带上全部片段一起进入 LLM。
        委托给 MergeService 处理，修复优先级过低、并发串台与 Plain 组件链未同步的问题。
        """
        merge_config = self.config.get('message_merge_config', {})
        try:
            should_continue = await self.merge_service.handle_message(event, merge_config)
            if not should_continue:
                return
        except Exception as e:
            logger.warning(f"[Fiscok's][merge] 连续消息合并处理异常: {e}")

    @filter.event_message_type(filter.EventMessageType.ALL, priority=sys.maxsize - 12)
    async def progression_intercept_on_message(self, event: AstrMessageEvent):
        """
        话题自动行进：在等待发送下一阶段期间拦截用户发言，重置倒计时并合并提问；若命中终止词则安全退出
        """
        prog_cfg = self.config.get('topic_progression_config', {})
        if not prog_cfg.get('available', True):
            return
        try:
            should_continue = await self.progression_service.handle_user_intercept(event, prog_cfg)
            if not should_continue:
                return
        except Exception as e:
            logger.warning(f"[Fiscok's][progression] 拦截用户插话异常: {e}")

    @filter.on_llm_request()
    async def on_llm_request_progression_protocol_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        在 LLM 请求阶段注入连续任务自主行进协议说明（条件式动态装配：仅在已有行进任务或用户有多步推进意图时注入，避免闲聊膨胀）
        """
        prog_cfg = self.config.get('topic_progression_config', {})
        if not prog_cfg.get('available', True):
            return
        if event.get_group_id() and not prog_cfg.get('allow_group', True):
            return

        umo = event.unified_msg_origin
        is_active = hasattr(self, "progression_service") and self.progression_service.is_active(umo)
        user_msg = (event.message_str or "").strip()
        needs_prog = is_active or (
            len(user_msg) >= 4 and any(
                kw in user_msg for kw in (
                    "讲个故事", "继续讲", "讲故事", "长篇", "推演", "方案",
                    "分步", "带我", "持续", "监督我", "打卡", "多阶段", "每天提醒"
                )
            )
        )
        if not needs_prog:
            return

        protocol = self.prompt_library.get('topic_progression_protocol')
        if protocol:
            req.system_prompt = f"{req.system_prompt or ''}\n{protocol}".strip()

    @filter.on_llm_request()
    async def on_llm_request_topic_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        在 LLM 请求阶段用当前消息做词向量检索，把相关话题记忆作为补充信息注入 system_prompt
        """
        topic_config = self.config.get('topic_memory_config', {})
        if not topic_config.get('available', False):
            return

        query = event.message_str
        if not query:
            return

        provider_id = topic_config.get('embedding_provider_id', '')
        try:
            # 未配置 Embedding Provider 时该功能静默禁用
            if resolve_embedding_provider(self.context, provider_id) is None:
                return

            query_vector = await get_text_embedding(self.context, provider_id, query)
            if not query_vector:
                return

            topics = self.data_manager.get_topics(event.unified_msg_origin)
            if not topics:
                return

            matched = retrieve_topics(
                topics,
                query_vector,
                top_k=topic_config.get('retrieve_top_k', 3),
                min_similarity=topic_config.get('min_similarity', 0.5),
            )
            if not matched:
                return

            # 截断单条记忆内容 + 控制注入总量
            max_chars = int(topic_config.get('max_content_chars', 60) or 0)
            max_injection_chars = int(topic_config.get('max_injection_chars', 200) or 0)
            items = []
            total_chars = 0
            for topic in matched:
                text = str(topic.get('text', '')).strip()
                if not text:
                    continue
                if max_chars > 0 and len(text) > max_chars:
                    text = text[:max_chars] + '…'
                if max_injection_chars > 0 and total_chars + len(text) > max_injection_chars:
                    break
                items.append({'text': text, 'owner_id': str(topic.get('owner_id', '') or '')})
                total_chars += len(text)

            injection = format_topic_memory_injection(items, show_owner=bool(event.get_group_id()))
            if injection:
                req.system_prompt = f"{req.system_prompt or ''}\n{injection}"
                logger.info(
                    f"[Fiscok's][topic] 已注入 {len(items)} 条相关记忆: "
                    f"{[item['text'][:20] for item in items]}"
                )
        except Exception as e:
            logger.warning(f"[Fiscok's][topic] 检索/注入话题记忆失败，不影响主请求: {e}")

    @filter.on_llm_request()
    async def on_llm_request_clm_context_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        CLM 自主上下文管理：接替 AstrBot 原生上下文策略（基于 Meta FAIR 顶会论文 Context Language Models），
        注入结构化工作记忆账本 (Context File)，替换冗长历史为最新紧凑缓冲，并在后台自动调度自主整理循环。
        """
        cfg = self.config.get('context_optimize_config', {})
        try:
            self.clm_context_service.process_llm_request(event, req, cfg)
        except Exception as e:
            logger.warning(f"[Fiscok's][clm] 上下文接管处理异常: {e}")

    @filter.on_llm_request()
    async def on_llm_request_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        在获取 LLM 回复之前拦截请求：概率注入占位符说明，引导 LLM 生成表情包占位符
        """
        meme_config = self.config.get('meme_config', {})
        if not meme_config.get('meme_available', False):
            return

        # --- 占位符注入流程 ---
        attach_probability = meme_config.get('emoji_attach_positive', 0.7)
        if random.random() < attach_probability:
            placeholder_tag = meme_config.get('placeholder_tag', 'meme')
            req.system_prompt += format_meme_placeholder_injection(placeholder_tag)

    @filter.on_llm_request()
    async def on_llm_request_persona_image_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        把可用人设图清单注入提示词（意图感知装配：有看图意图时注入清单，平时仅注入极简规则，节省 400+ Token）
        """
        image_config = self.config.get('persona_image_config', {})
        if not image_config.get('available', False):
            return
        # 桌面端回复由桥接处理，不能把图片发到真实 QQ
        if event.get_extra('_suzu_pipeline'):
            return

        try:
            images = list_persona_images(Path(self.plugin_data_path), image_config)
            if not images:
                return

            user_msg = (event.message_str or "").strip()
            has_visual_intent = any(
                kw in user_msg for kw in (
                    "照", "自拍", "立绘", "样子", "长相", "穿", "长啥样", "看看你",
                    "发张图", "发图", "好看", "生活照", "衣服", "jk", "女仆", "裙子"
                )
            )

            placeholder_tag = str(image_config.get('placeholder_tag') or 'pic').strip() or 'pic'
            if has_visual_intent:
                # 用户有明显看图意图，注入可用生活照清单
                injection = format_persona_image_injection(
                    placeholder_tag,
                    format_image_list(images, image_config.get('max_items', 12)),
                )
                req.system_prompt = f"{req.system_prompt or ''}\n{injection}"
            else:
                # 普通闲聊仅注入极简一行规则，节省大量注意力与 Token
                sample_ids = "/".join([img["id"] for img in images[:3]])
                compact_hint = f"可分享生活照 [{placeholder_tag}:图ID]（如 {sample_ids}），仅在分享自己生活或对方想看时附带，非必要不用。"
                req.system_prompt = f"{req.system_prompt or ''}\n{compact_hint}"
        except Exception as e:
            logger.warning(f"[Fiscok's][image] 注入人设图清单失败，不影响主请求: {e}")

    @filter.on_llm_request()
    async def on_llm_request_image_gen_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        注入生图占位符说明，让模型在对方想看画时触发生图 API
        """
        gen_config = self.config.get('image_gen_config', {})
        if not gen_config.get('available', False):
            return
        if not str(gen_config.get('model') or '').strip():
            return
        if event.get_extra('_suzu_pipeline'):
            return

        try:
            placeholder_tag = str(gen_config.get('placeholder_tag') or 'draw').strip() or 'draw'
            injection = format_image_gen_injection(
                placeholder_tag, gen_config.get('max_per_turn', 1)
            )
            req.system_prompt = f"{req.system_prompt or ''}\n{injection}"
        except Exception as e:
            logger.warning(f"[Fiscok's][image] 注入生图说明失败，不影响主请求: {e}")

    @filter.on_llm_request()
    async def on_llm_request_emotion_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        在 LLM 请求阶段注入当前已知的情绪/好感度状态（不阻塞主请求）；
        情绪/好感度分析改为后台异步执行，更新结果供下一轮请求使用。
        使用固定锚定昵称与会话隔离情绪。
        """
        emotion_config = self.config.get('emotion_config', {})
        if not emotion_config.get('available', False):
            return

        sender_id = event.get_sender_id()
        if not sender_id or sender_id == event.get_self_id():
            return

        try:
            raw_nickname = event.get_sender_name() or "对方"
            nickname = self.nickname_service.get_anchored_nickname(sender_id, raw_nickname)
            scope_key = self.emotion_service.get_scope_key(event)
            current_emo = self.emotion_service.get_current_emotion(scope_key)
            affinity = self.data_manager.get_user_affinity(sender_id, nickname)
            bond_stage, stage_guidance = self.emotion_service.get_bond_stage(affinity)
            injection = format_emotion_state_injection(
                nickname,
                current_emo,
                affinity,
                bond_stage=bond_stage,
                stage_guidance=stage_guidance,
            )
            req.system_prompt = f"{req.system_prompt or ''}\n{injection}"

            # 后台异步分析，更新隔离情绪与该用户好感度（供后续请求使用）
            self._schedule_emotion_analysis(sender_id, nickname, event.message_str, emotion_config, scope_key=scope_key)
        except Exception as e:
            logger.warning(f"[Fiscok's][emotion] 注入情绪状态失败，不影响主请求: {e}")

    @filter.on_llm_request()
    async def on_llm_request_persona_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        人设演化：注入当前“自我设定”，并记录对话用于后续演化参考
        """
        persona_config = self.config.get('persona_evolution_config', {})
        if not persona_config.get('available', False):
            return

        try:
            injection = format_persona_overlay_injection(self._persona_overlay)
            if injection:
                req.system_prompt = f"{req.system_prompt or ''}\n{injection}"

            sender_id = event.get_sender_id() or ""
            nickname = self.nickname_service.get_anchored_nickname(sender_id, event.get_sender_name() or '对方')
            self._append_persona_line(
                event.unified_msg_origin, nickname, event.message_str, persona_config
            )
        except Exception as e:
            logger.warning(f"[Fiscok's][persona] 注入自我设定失败，不影响主请求: {e}")

    @filter.on_llm_request()
    async def on_llm_request_personal_memory_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        个人长期记忆：仅私聊，按当前消息检索少量相关记忆，压缩后注入 system_prompt
        """
        memory_config = self.config.get('personal_memory_config', {})
        if not memory_config.get('available', False):
            return

        # 仅私聊
        if event.get_group_id():
            return

        sender_id = event.get_sender_id()
        query = (event.message_str or '').strip()
        if not sender_id or not query:
            return

        try:
            embedding_provider_id = memory_config.get('embedding_provider_id', '')
            if resolve_embedding_provider(self.context, embedding_provider_id) is None:
                return

            query_vector = await get_text_embedding(self.context, embedding_provider_id, query)
            if not query_vector:
                return

            memories = self.data_manager.get_personal_memories(sender_id)
            if not memories:
                return

            matched = retrieve_memories(
                memories,
                query_vector,
                top_k=int(memory_config.get('retrieve_top_k', 4) or 4),
                min_similarity=float(memory_config.get('min_similarity', 0.45) or 0.45),
            )
            if not matched:
                return

            # 压缩注入体积：单条截断 + 总量上限
            max_item_chars = int(memory_config.get('max_item_chars', 60) or 0)
            max_injection_chars = int(memory_config.get('max_injection_chars', 220) or 0)
            items = []
            total_chars = 0
            for memory in matched:
                text = str(memory.get('text', '')).strip()
                if not text:
                    continue
                if max_item_chars > 0 and len(text) > max_item_chars:
                    text = text[:max_item_chars] + '…'
                if max_injection_chars > 0 and total_chars + len(text) > max_injection_chars:
                    break
                items.append({'category': memory.get('category', ''), 'text': text})
                total_chars += len(text)

            anchored_nickname = self.nickname_service.get_anchored_nickname(sender_id, event.get_sender_name() or '对方')
            injection = format_personal_memory_injection(
                anchored_nickname, items
            )
            if injection:
                req.system_prompt = f"{req.system_prompt or ''}\n{injection}"
                logger.info(f"[Fiscok's][memory] 已注入 {len(items)} 条个人记忆")

            # 注入待办约定与情感关怀备忘（到期回响）
            due_items = self.commitment_service.get_due_commitments(sender_id)
            if due_items:
                care_injection = self.commitment_service.format_care_injection(due_items, anchored_nickname)
                if care_injection:
                    req.system_prompt = f"{req.system_prompt or ''}\n{care_injection}"
                    for item in due_items:
                        self.commitment_service.mark_fulfilled(sender_id, item['id'])
                    logger.info(f"[Fiscok's][care] 已注入 {len(due_items)} 条关怀备忘")
        except Exception as e:
            logger.warning(f"[Fiscok's][memory] 检索/注入个人记忆失败，不影响主请求: {e}")

    @filter.on_llm_request()
    async def on_llm_request_suzu_environment_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        Live2D 桌面端注入事件时，把桌面环境摘要补进系统提示词（仅该注入事件携带）
        """
        summary = event.get_extra('_suzu_environment')
        if not summary:
            return
        req.system_prompt = f"{req.system_prompt or ''}\n<桌面环境>\n{summary}\n</桌面环境>"

    @filter.on_llm_response()
    async def on_llm_response_persona_hook(self, event: AstrMessageEvent, resp):
        """
        人设演化：记录自己的发言，按配置的回复条数周期触发一次后台演化
        """
        persona_config = self.config.get('persona_evolution_config', {})
        if not persona_config.get('available', False):
            return

        try:
            reply = (getattr(resp, 'completion_text', '') or '').strip()
            if not reply:
                return

            umo = event.unified_msg_origin
            self._append_persona_line(umo, '我', reply, persona_config)

            every = int(persona_config.get('evolve_every_messages', 10) or 0)
            if every <= 0:
                return
            self._persona_reply_count += 1
            if self._persona_reply_count < every or self._persona_evolve_pending:
                return

            dialogue = '\n'.join(self._persona_recent.get(umo, []))
            if not dialogue:
                return

            self._persona_reply_count = 0
            self._persona_evolve_pending = True
            self._spawn_background(self._run_persona_evolution(dialogue, persona_config))
        except Exception as e:
            logger.warning(f"[Fiscok's][persona] 记录人设演化素材失败，不影响主流程: {e}")

    def _append_persona_line(self, umo: str, speaker: str, message: str, cfg: Dict):
        """记录一条人设演化参考对话（单条截断，按配置保留条数）"""
        message = (message or '').strip()
        if not message:
            return
        max_chars = int(cfg.get('review_line_chars', 80) or 0)
        if max_chars > 0 and len(message) > max_chars:
            message = message[:max_chars] + '…'

        lines = self._persona_recent.setdefault(umo, [])
        lines.append(f"{speaker}：{message}")

        max_lines = int(cfg.get('review_recent_lines', 8) or 0)
        if max_lines > 0 and len(lines) > max_lines:
            del lines[:len(lines) - max_lines]

    async def _run_persona_evolution(self, dialogue: str, cfg: Dict):
        """后台调用辅助模型演化自我设定，成功则持久化并即时生效"""
        try:
            max_chars = int(cfg.get('max_chars', 200) or 200)
            result = await evolve_persona(
                self.context,
                provider_id=cfg.get('llm_provider_id', ''),
                current_persona=self._persona_overlay,
                dialogue=dialogue,
                max_chars=max_chars,
                compress_prompt=self.prompt_library.get('persona_compress'),
            )
            if not result or not result.get('changed'):
                return

            persona = (result.get('persona', '') or '').strip()
            if not persona or persona == self._persona_overlay:
                return

            if self.data_manager.save_evolved_persona(persona, result.get('reason', '')):
                self._persona_overlay = persona
                logger.info(f"[Fiscok's][persona] 人设已演化：{persona[:60]}")
        except Exception as e:
            logger.warning(f"[Fiscok's][persona] 后台人设演化失败，不影响主流程: {e}")
        finally:
            self._persona_evolve_pending = False

    def _schedule_emotion_analysis(self, sender_id: str, nickname: str, message: str, emotion_config: Dict, scope_key: str = ""):
        """
        将情绪/好感度分析放入后台异步执行（委托给 EmotionService，按用户级别细粒度锁，会话情绪隔离）
        """
        if not scope_key:
            scope_key = sender_id
        self._spawn_background(
            self.emotion_service.schedule_analysis(
                self.context,
                scope_key=scope_key,
                sender_id=sender_id,
                nickname=nickname,
                message=message,
                emotion_config=emotion_config,
            )
        )

    def _schedule_topic_learning(self, sender_id: str, nickname: str, message: str, topic_config: Dict, scope: str = ''):
        """
        将话题记忆抽取放入后台异步执行（同一用户同一会话串行，避免重复堆积）
        """
        pending_key = f"{sender_id}:{scope}"
        if pending_key in self._topic_pending:
            return
        self._topic_pending.add(pending_key)

        async def _run():
            try:
                # 让模型结合该会话已有记忆，输出 add/update/delete 操作
                existing = self.data_manager.get_topics(scope)
                operations = await extract_topic_memories(
                    self.context,
                    llm_provider_id=topic_config.get('llm_provider_id', ''),
                    nickname=nickname,
                    message=message,
                    existing=existing,
                    max_ops=topic_config.get('max_ops_per_extract', 3),
                    sender_id=sender_id,
                )

                for operation in operations:
                    action = operation.get('action')
                    if action == 'delete':
                        if operation.get('id'):
                            self.data_manager.delete_topic(operation['id'])
                        continue

                    text = operation.get('text', '')
                    vector = await get_text_embedding(
                        self.context,
                        topic_config.get('embedding_provider_id', ''),
                        text,
                    )
                    if not vector:
                        logger.warning("[Fiscok's][topic] 记忆向量计算失败，跳过该条")
                        continue

                    if action == 'update':
                        if not operation.get('id') or not self.data_manager.update_topic(
                            operation['id'],
                            text=text, vector=vector, importance=operation.get('importance'),
                            owner_id=sender_id, owner_name=nickname,
                        ):
                            logger.warning("[Fiscok's][topic] 更新记忆失败或未找到目标条目，已跳过")
                        continue

                    # add：与该会话已有记忆高度相似时视为同一事实，改为更新
                    current = self.data_manager.get_topics(scope)
                    threshold = float(topic_config.get('dedupe_similarity', 0.88) or 0.88)
                    similar = find_similar_memory(current, vector, threshold=threshold)
                    if similar:
                        self.data_manager.update_topic(
                            similar['id'],
                            text=text, vector=vector, importance=operation.get('importance'),
                            owner_id=sender_id, owner_name=nickname,
                        )
                    else:
                        self.data_manager.add_topic(
                            scope, text, vector, operation.get('importance', 3),
                            owner_id=sender_id, owner_name=nickname,
                        )
            except Exception as e:
                logger.warning(f"[Fiscok's][topic] 后台话题记忆抽取失败，不影响主请求: {e}")
            finally:
                self._topic_pending.discard(pending_key)

        self._spawn_background(_run())

    def _learn_personal_memory(self, sender_id: str, nickname: str, message: str, memory_config: Dict):
        """
        后台抽取个人长期记忆：新增/更新/删除原子事实，并把写入规模控制在配置上限内
        """
        if sender_id in self._personal_memory_pending:
            return
        self._personal_memory_pending.add(sender_id)

        async def _run():
            try:
                existing = self.data_manager.get_personal_memories(sender_id)
                operations = await extract_personal_memories(
                    self.context,
                    provider_id=memory_config.get('llm_provider_id', ''),
                    nickname=nickname,
                    message=message,
                    existing=existing,
                    max_ops=memory_config.get('max_ops_per_extract', 3),
                )

                for operation in operations:
                    action = operation.get('action')
                    if action == 'delete':
                        if operation.get('id'):
                            self.data_manager.delete_personal_memory(sender_id, operation['id'])
                        continue

                    text = operation.get('text', '')
                    vector = await get_text_embedding(
                        self.context,
                        memory_config.get('embedding_provider_id', ''),
                        text,
                    )
                    if not vector:
                        logger.warning("[Fiscok's][memory] 记忆向量计算失败，跳过该条")
                        continue

                    if action == 'update':
                        memory_id = operation.get('id', '')
                        if not memory_id or not self.data_manager.update_personal_memory(
                            sender_id, memory_id,
                            text=text, vector=vector, importance=operation.get('importance'),
                        ):
                            logger.warning("[Fiscok's][memory] 更新记忆失败或未找到目标条目，已跳过")
                        continue

                    # add：与已有记忆高度相似时视为同一事实，改为更新，避免重复膨胀
                    current = self.data_manager.get_personal_memories(sender_id)
                    threshold = float(memory_config.get('dedupe_similarity', 0.88) or 0.88)
                    similar = find_similar_memory(current, vector, threshold=threshold)
                    if similar:
                        self.data_manager.update_personal_memory(
                            sender_id, similar['id'],
                            text=text, vector=vector, importance=operation.get('importance'),
                        )
                    else:
                        self.data_manager.add_personal_memory(
                            sender_id,
                            operation.get('category', 'profile'),
                            text,
                            vector,
                            operation.get('importance', 3),
                        )
                        # 如果是具有时效性的计划、约定或重要生活事件，同步登记至关怀追踪器
                        cat = str(operation.get('category', 'profile')).lower()
                        if cat in ('plan', 'event') or any(k in text for k in ('明天', '下周', '考', '病', '去', '约', '手术', '答辩', '面试', '感冒')):
                            self.commitment_service.add_commitment(
                                sender_id,
                                topic=text,
                                concern_type=cat,
                            )
            except Exception as e:
                logger.warning(f"[Fiscok's][memory] 后台个人记忆抽取失败，不影响主请求: {e}")
            finally:
                self._personal_memory_pending.discard(sender_id)

        self._spawn_background(_run())

    def _build_topic_seed(self, trigger: str, reply: str, track_config: Dict) -> str:
        """
        构造话题种子（触发消息 + 机器人回复），截断以控制判定 token
        """
        seed = f"用户：{trigger}\n我：{reply}" if reply else f"用户：{trigger}"
        max_chars = int(track_config.get('topic_seed_chars', 80) or 0)
        if max_chars > 0 and len(seed) > max_chars:
            seed = seed[:max_chars] + '…'
        return seed

    @staticmethod
    def _append_recent(session: Dict, nickname: str, message: str, track_config: Dict):
        """
        记录最近群聊消息：单条截断，并按配置保留条数
        """
        message = (message or '').strip()
        if not message:
            return

        max_chars = int(track_config.get('recent_line_chars', 60) or 0)
        if max_chars > 0 and len(message) > max_chars:
            message = message[:max_chars] + '…'

        recent = session.setdefault('recent', [])
        recent.append(f"{nickname}：{message}")

        max_lines = int(track_config.get('recent_lines', 4) or 0)
        if max_lines > 0 and len(recent) > max_lines:
            del recent[:len(recent) - max_lines]

    def _end_topic_session(self, umo: str, reason: str):
        """结束话题跟踪会话"""
        if self._topic_sessions.pop(umo, None) is not None:
            logger.info(f"[Fiscok's][track] 结束话题跟踪（{reason}）")

    async def _topic_session_loop(self):
        """
        话题跟踪的后台巡检：没有新消息时也按时结束会话。

        之前的超时只在收到新消息时惰性判断，群里安静下来后话题永远不会结束；
        这里每 5 秒扫一次，空闲超时与无关内容计时都能真正触发。
        """
        while self.running:
            try:
                await asyncio.sleep(5)
                self._sweep_topic_sessions()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[Fiscok's][track] 话题会话巡检失败: {e}")

    def _sweep_topic_sessions(self):
        """按配置结束空闲/长期未续上的话题会话"""
        track_config = self.config.get('topic_tracking_config', {})
        if not track_config.get('available', False) or not self._topic_sessions:
            return

        ttl = float(track_config.get('ttl_seconds', 90) or 0)
        idle_end = float(track_config.get('unrelated_end_seconds', 180) or 0)
        now = time.time()
        for umo, session in list(self._topic_sessions.items()):
            if ttl > 0 and now - session.get('last_active', 0) > ttl:
                self._end_topic_session(umo, '空闲超时')
                continue
            idle_since = session.get('idle_since') or 0
            if idle_end > 0 and idle_since and now - idle_since >= idle_end:
                self._end_topic_session(
                    umo, f'无关内容持续 {now - idle_since:.0f}s 未续上'
                )

    async def _get_or_create_conversation(self, event: AstrMessageEvent):
        """
        获取当前群聊对话，不存在时创建，用于续聊时复用上下文
        """
        umo = event.unified_msg_origin
        manager = self.context.conversation_manager
        conversation_id = await manager.get_curr_conversation_id(umo)
        if not conversation_id:
            conversation_id = await manager.new_conversation(
                umo, platform_id=event.get_platform_id()
            )
        return await manager.get_conversation(umo, conversation_id)

    @staticmethod
    def _history_text(content: Any) -> str:
        """从会话历史 content 中提取纯文字，跳过图片/工具等非文本块"""
        if isinstance(content, str):
            return content.strip()
        if not isinstance(content, list):
            return ''
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                text = block.strip()
            elif isinstance(block, dict) and block.get('type') == 'text':
                text = str(block.get('text') or '').strip()
            else:
                text = ''
            if text:
                parts.append(text)
        return '\n'.join(parts).strip()

    async def conversation_contexts(self, umo: str, limit: int = 16) -> List[Dict[str, str]]:
        """
        读取 AstrBot 同一会话的最近历史（仅文字）。

        主动发言不是由主流程触发的，但它应该和正常对话共用一份上下文，
        因此生成前从这里取近期对话，发送后再写回同一份历史。
        """
        if not umo:
            return []
        try:
            manager = self.context.conversation_manager
            conversation_id = await manager.get_curr_conversation_id(umo)
            if not conversation_id:
                return []
            conversation = await manager.get_conversation(umo, conversation_id)
            history = json.loads(conversation.history) if conversation and conversation.history else []
        except Exception as e:
            logger.warning(f"[Fiscok's][context] 读取会话历史失败: {e}")
            return []
        if not isinstance(history, list):
            return []

        contexts: List[Dict[str, str]] = []
        for record in history[-(limit * 2):]:
            if not isinstance(record, dict):
                continue
            role = record.get('role')
            if role not in ('user', 'assistant'):
                continue
            text = self._history_text(record.get('content'))
            text = _strip_internal_leaks(text)
            if text:
                sender_name = str(record.get('name') or record.get('sender_name') or '').strip()
                item: Dict[str, str] = {'role': role, 'content': text}
                if sender_name:
                    item['name'] = sender_name
                contexts.append(item)
        return contexts[-limit:]

    def _get_bot_display_name(self, umo: str = "") -> str:
        """获取机器人的展示名称（优先从当前人设获取，如小铃、鱼豆腐）"""
        try:
            persona_mgr = getattr(self.context, "persona_manager", None)
            if persona_mgr:
                personas = getattr(persona_mgr, "personas_v3", None)
                if personas and isinstance(personas, list) and personas[0].get("name"):
                    return str(personas[0]["name"]).strip()
                default_p = getattr(persona_mgr, "default_persona", None)
                if isinstance(default_p, dict) and default_p.get("name"):
                    return str(default_p["name"]).strip()
        except Exception:
            pass
        return "我"

    async def _append_assistant_history(self, umo: str, text: str) -> None:
        """把主动发言写回 AstrBot 同一会话历史，保证后续正常对话能看到这句话"""
        await self.append_history(umo, 'assistant', text)

    async def append_history(self, umo: str, role: str, text: str) -> None:
        """往 AstrBot 会话历史追加一条消息（role 仅接受 user/assistant）"""
        text = (text or '').strip()
        if not text or role not in ('user', 'assistant'):
            return
        try:
            manager = self.context.conversation_manager
            conversation_id = await manager.get_curr_conversation_id(umo)
            history: List[Dict[str, Any]] = []
            if conversation_id:
                conversation = await manager.get_conversation(umo, conversation_id)
                if conversation and conversation.history:
                    history = json.loads(conversation.history)
                    if not isinstance(history, list):
                        history = []
            elif role == 'user':
                # 用户首次发言时才创建会话，避免主动发言凭空造出一条空对话
                conversation_id = await manager.new_conversation(
                    umo, platform_id=umo.split(':', 1)[0]
                )
            else:
                return
            history.append({'role': role, 'content': text, 'timestamp': int(time.time())})
            await manager.update_conversation(umo, conversation_id, history=history)
        except Exception as e:
            logger.warning(f"[Fiscok's][context] 写回会话历史失败: {e}")

    async def knowledge_injection(
        self,
        umo: str,
        query: str,
        nickname: str = '',
        is_group: bool = False,
        owner_id: str = '',
        include_personal: bool = True,
    ) -> str:
        """
        用与主对话相同的规则检索话题记忆/个人记忆，返回可拼进 system_prompt 的文本。

        主动发言、桌面直连等不经过 on_llm_request 的链路都调用它，
        从而与正常对话共享同一份知识库。
        """
        query = (query or '').strip()
        parts: List[str] = []

        topic_config = self.config.get('topic_memory_config', {})
        if query and topic_config.get('available', False):
            try:
                provider_id = topic_config.get('embedding_provider_id', '')
                if resolve_embedding_provider(self.context, provider_id) is not None:
                    query_vector = await get_text_embedding(self.context, provider_id, query)
                    topics = self.data_manager.get_topics(umo) if query_vector else []
                    if topics:
                        matched = retrieve_topics(
                            topics,
                            query_vector,
                            top_k=topic_config.get('retrieve_top_k', 3),
                            min_similarity=topic_config.get('min_similarity', 0.5),
                        )
                        max_chars = int(topic_config.get('max_content_chars', 60) or 0)
                        max_injection_chars = int(topic_config.get('max_injection_chars', 200) or 0)
                        items = []
                        total_chars = 0
                        for topic in matched:
                            text = str(topic.get('text', '')).strip()
                            if not text:
                                continue
                            if max_chars > 0 and len(text) > max_chars:
                                text = text[:max_chars] + '…'
                            if max_injection_chars > 0 and total_chars + len(text) > max_injection_chars:
                                break
                            items.append({
                                'text': text,
                                'owner_id': str(topic.get('owner_id', '') or ''),
                            })
                            total_chars += len(text)
                        injection = format_topic_memory_injection(items, show_owner=is_group)
                        if injection:
                            parts.append(injection)
            except Exception as e:
                logger.warning(f"[Fiscok's][topic] 主动链路检索话题记忆失败: {e}")

        personal_config = self.config.get('personal_memory_config', {})
        if include_personal and owner_id and not is_group and query and personal_config.get('available', False):
            try:
                embedding_provider_id = personal_config.get('embedding_provider_id', '')
                if resolve_embedding_provider(self.context, embedding_provider_id) is not None:
                    query_vector = await get_text_embedding(self.context, embedding_provider_id, query)
                    memories = self.data_manager.get_personal_memories(owner_id) if query_vector else []
                    if memories:
                        matched = retrieve_memories(
                            memories,
                            query_vector,
                            top_k=int(personal_config.get('retrieve_top_k', 4) or 4),
                            min_similarity=float(personal_config.get('min_similarity', 0.45) or 0.45),
                        )
                        max_item_chars = int(personal_config.get('max_item_chars', 60) or 0)
                        max_injection_chars = int(personal_config.get('max_injection_chars', 220) or 0)
                        items = []
                        total_chars = 0
                        for memory in matched:
                            text = str(memory.get('text', '')).strip()
                            if not text:
                                continue
                            if max_item_chars > 0 and len(text) > max_item_chars:
                                text = text[:max_item_chars] + '…'
                            if max_injection_chars > 0 and total_chars + len(text) > max_injection_chars:
                                break
                            items.append({'category': memory.get('category', ''), 'text': text})
                            total_chars += len(text)
                        injection = format_personal_memory_injection(nickname or '对方', items)
                        if injection:
                            parts.append(injection)
            except Exception as e:
                logger.warning(f"[Fiscok's][memory] 主动链路检索个人记忆失败: {e}")

        return '\n\n'.join(parts)

    # --- 主动发起聊天 ---

    @staticmethod
    def _random_silence(cfg: Dict, is_private: bool = False) -> float:
        """
        随机生成“冷场多久后尝试开口”的间隔（秒），避免固定节奏。
        私聊使用独立的下限/上限，默认间隔更长，避免打扰
        """
        if is_private:
            min_minutes = float(cfg.get('private_min_silence_minutes', 120) or 0)
            max_minutes = float(cfg.get('private_max_silence_minutes', 360) or 0)
        else:
            min_minutes = float(cfg.get('min_silence_minutes', 30) or 0)
            max_minutes = float(cfg.get('max_silence_minutes', 90) or 0)
        if max_minutes < min_minutes:
            max_minutes = min_minutes
        return random.uniform(min_minutes, max_minutes) * 60.0

    @staticmethod
    def _is_user_allowed(sender_id: str, cfg: Dict) -> bool:
        """私聊主动的用户白名单匹配（QQ 号，逗号分隔；留空表示不限制，对所有私聊用户生效）"""
        if not sender_id:
            return False
        whitelist = str(cfg.get('private_whitelist', '') or '').strip()
        if not whitelist:
            return True
        items = [item.strip() for item in whitelist.replace('，', ',').split(',') if item.strip()]
        return sender_id in items

    def _append_group_line(self, umo: str, nickname: str, message: str, cfg: Dict):
        """
        记录群聊最近一条消息（单条截断、按配置保留条数）
        """
        message = (message or '').strip()
        if not message:
            return

        max_chars = int(cfg.get('recent_line_chars', 80) or 0)
        if max_chars > 0 and len(message) > max_chars:
            message = message[:max_chars] + '…'

        lines = self._group_recent.setdefault(umo, [])
        lines.append(f"{nickname}：{message}")

        max_lines = int(cfg.get('recent_lines', 8) or 0)
        if max_lines > 0 and len(lines) > max_lines:
            del lines[:len(lines) - max_lines]

    @staticmethod
    def _is_group_allowed(umo: str, cfg: Dict) -> bool:
        """群聊白名单匹配（按 umo 或群号子串，留空表示全部）"""
        whitelist = str(cfg.get('group_whitelist', '') or '').strip()
        if not whitelist:
            return True
        items = [item.strip() for item in whitelist.replace('，', ',').split(',') if item.strip()]
        return any(item in umo for item in items)

    @staticmethod
    def _in_active_hours(cfg: Dict) -> bool:
        """是否在允许主动发言的时段（支持跨零点，如 23~7）"""
        start = int(cfg.get('quiet_hours_start', 0) or 0)
        end = int(cfg.get('quiet_hours_end', 7) or 0)
        hour = time.localtime().tm_hour
        if start == end:
            return True
        if start < end:
            return not (start <= hour < end)
        return not (hour >= start or hour < end)

    def _describe_now(self, user_id: str = "") -> str:
        """当前时间描述、机器人虚拟生活日常与用户作息习惯提示（用于提示词，让发言符合作息）"""
        if hasattr(self, "proactive_service") and self.proactive_service:
            return self.proactive_service.get_circadian_hint(user_id=user_id)
        weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
        lt = time.localtime()
        hour = lt.tm_hour
        if hour < 6:
            period = '凌晨'
        elif hour < 11:
            period = '上午'
        elif hour < 14:
            period = '中午'
        elif hour < 18:
            period = '下午'
        elif hour < 23:
            period = '晚上'
        else:
            period = '深夜'
        return f"{weekdays[lt.tm_wday]}{period} {lt.tm_hour:02d}:{lt.tm_min:02d}"

    async def _proactive_loop(self):
        """
        主动发起聊天：周期性检查冷场群聊，由模型决定是否开口
        """
        while self.running:
            try:
                cfg = self.config.get('proactive_chat_config', {})
                interval = max(15, int(cfg.get('check_interval_seconds', 60) or 60))
                await asyncio.sleep(interval)
                if not cfg.get('available', False) and not cfg.get('private_available', False):
                    continue
                await self._check_proactive(cfg)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[Fiscok's][proactive] 主动聊天检查失败: {e}")
                await asyncio.sleep(60)

    async def _check_proactive(self, cfg: Dict):
        """遍历候选群聊：满足冷场、时段、冷却、日上限后，随机尝试开口"""
        if not self._in_active_hours(cfg):
            return

        now = time.time()
        today = time.strftime('%Y-%m-%d', time.localtime(now))
        cooldown = float(cfg.get('cooldown_minutes', 20) or 0) * 60
        probability = float(cfg.get('speak_probability', 0.6) or 0)

        for umo, state in list(self._proactive_states.items()):
            try:
                is_private = bool(state.get('is_private'))
                if is_private:
                    if not cfg.get('private_available', False):
                        continue
                    sender_id = state.get('sender_id', '')
                    if not self._is_user_allowed(sender_id, cfg):
                        continue
                    # 检查是否处于 PC 在场状态，若配置了在场避让且在场则抑制手机 QQ 私聊主动打扰
                    suppress_enabled = bool(cfg.get('suppress_on_desktop_presence', True))
                    if hasattr(self, "presence_service") and self.presence_service.should_suppress_qq_proactive(sender_id, suppress_enabled):
                        logger.info(f"[Fiscok's][proactive] 用户 {sender_id} 处于 PC 在场状态，根据配置抑制 QQ 私聊主动打扰")
                        continue
                    min_silence = float(cfg.get('private_min_silence_minutes', 120) or 0) * 60
                    daily_limit = int(cfg.get('private_daily_limit', 3) or 0)
                else:
                    if not cfg.get('available', False):
                        continue
                    if not self._is_group_allowed(umo, cfg):
                        continue
                    min_silence = float(cfg.get('min_silence_minutes', 30) or 0) * 60
                    daily_limit = int(cfg.get('daily_limit_per_group', 6) or 0)

                if state.get('daily_date') != today:
                    state['daily_date'] = today
                    state['daily_count'] = 0
                if daily_limit > 0 and state.get('daily_count', 0) >= daily_limit:
                    continue

                last_active = max(
                    self._group_last_activity.get(umo, 0),
                    state.get('last_spoke_at', 0),
                )
                if now - last_active < min_silence:
                    continue
                if now < state.get('next_try', 0):
                    continue
                if cooldown > 0 and now - state.get('last_spoke_at', 0) < cooldown:
                    continue

                # 冷场满足后也不是必然开口，保留随机性
                if probability > 0 and random.random() > probability:
                    state['next_try'] = now + self._random_silence(cfg, is_private) * random.uniform(0.5, 1.0)
                    continue

                text = await self._generate_proactive_text(umo, state, cfg)
                if not text:
                    state['next_try'] = now + self._random_silence(cfg, is_private)
                    continue

                if not await self._send_proactive(umo, text, cfg, is_private):
                    state['next_try'] = now + self._random_silence(cfg, is_private)
                    continue

                spoke_at = time.time()
                next_try = spoke_at + self._random_silence(cfg, is_private)
                self.proactive_service.record_spoke(
                    umo, text, next_try, max_last_messages=int(cfg.get('last_messages', 3) or 0)
                )
            except Exception as e:
                logger.warning(f"[Fiscok's][proactive] 处理群聊 {umo} 主动发言失败: {e}")

    async def _recent_for_proactive(
        self, umo: str, cfg: Dict, is_private: bool, bot_name: str = "你", user_name: str = "对方"
    ) -> List[str]:
        """
        主动发言的近期上下文：优先用 AstrBot 同一会话历史（与正常聊天一致），
        没有历史时回退到插件自己的最近消息缓冲。
        严格使用清晰角色前缀（你（bot_name） vs user_name（对方/群友）），杜绝模型角色混淆。
        """
        max_chars = int(cfg.get('recent_line_chars', 80) or 0)
        limit = int(cfg.get('recent_lines', 8) or 8)
        lines: List[str] = []
        try:
            contexts = await self.conversation_contexts(umo, limit=limit)
        except Exception:
            contexts = []
        for item in contexts:
            text = item.get('content') or ''
            text = _strip_internal_leaks(text)
            if not text:
                continue
            if max_chars > 0 and len(text) > max_chars:
                text = text[:max_chars] + '…'

            if item.get('role') == 'assistant':
                speaker = f"你（{bot_name}）"
            else:
                if is_private:
                    speaker = f"{user_name}（对方）"
                else:
                    sender = item.get('name') or user_name or '群友'
                    speaker = f"{sender}（群友）"

            # 避免出现诸如 "小明（群友）：[小明]: 你好" 的二次重复
            text = re.sub(r'^[\[【].+?[\]】]\s*[:：]?\s*', '', text)
            lines.append(f"{speaker}：{text}")

        if not lines:
            lines = list(self._group_recent.get(umo, []))
        return lines

    async def _generate_proactive_text(self, umo: str, state: Dict, cfg: Dict) -> str:
        """结合人格、情绪、好感度、时间与会话记录生成一条主动消息"""
        is_private = bool(state.get('is_private'))
        bot_name = self._get_bot_display_name(umo)
        user_name = state.get('nickname') or ('对方' if is_private else '群友')
        if is_private and state.get('sender_id') and hasattr(self, "nickname_service") and self.nickname_service:
            user_name = self.nickname_service.get_anchored_nickname(state['sender_id'], user_name)

        recent = await self._recent_for_proactive(
            umo, cfg, is_private, bot_name=bot_name, user_name=user_name
        )
        if not recent:
            return ''

        persona_prompt = ''
        try:
            persona_obj = await self.context.persona_manager.get_default_persona_v3(umo)
            if isinstance(persona_obj, dict):
                persona_prompt = persona_obj.get('prompt', '') or ''
        except Exception:
            persona_prompt = ''

        # 带上当前情绪状态，让主动发言的语气和近期状态一致
        scope_key = umo if not is_private else str(state.get('sender_id') or umo)
        current_emo = self.emotion_service.get_current_emotion(scope_key)
        if current_emo:
            persona_prompt = f"{persona_prompt}\n\n你现在的心情：{current_emo}".strip()

        # 带上演化出的自我设定（开启人设演化时生效）
        if self._persona_overlay and self.config.get('persona_evolution_config', {}).get('available', False):
            persona_prompt = f"{persona_prompt}\n\n你的自我设定：{self._persona_overlay}".strip()

        # 私聊时检查是否有已到期且待关怀的约定备忘（被惦记感）
        due_items = []
        if is_private and state.get('sender_id'):
            due_items = self.commitment_service.get_due_commitments(state['sender_id'])
            if due_items:
                anchored_nick = self.nickname_service.get_anchored_nickname(state['sender_id'], state.get('nickname') or '')
                care_injection = self.commitment_service.format_care_injection(due_items, anchored_nick)
                if care_injection:
                    persona_prompt = f"{persona_prompt}\n\n{care_injection}".strip()

        # 私聊时带上对该用户的好感度，让亲近程度和关系一致
        if is_private and state.get('sender_id'):
            try:
                affinity = self.data_manager.get_user_affinity(
                    state['sender_id'], state.get('nickname')
                )
                persona_prompt = f"{persona_prompt}\n\n你对 TA 的好感度：{affinity}/100".strip()
            except Exception:
                pass

        # 与正常对话共用同一份知识库：检索话题记忆/个人记忆
        query = ''
        for line in reversed(recent):
            if '（对方）：' in line or '（群友）：' in line:
                query = line.split('：', 1)[-1].strip()
                break
            for prefix in ('对方：', '群友：'):
                if line.startswith(prefix):
                    query = line[len(prefix):]
                    break
            if query:
                break
        knowledge = await self.knowledge_injection(
            umo,
            query or (recent[-1] if recent else ''),
            nickname=user_name,
            is_group=not is_private,
            owner_id=str(state.get('sender_id') or ''),
        )
        if knowledge:
            persona_prompt = f"{persona_prompt}\n\n{knowledge}".strip()

        # 主动生活照片/立绘随拍分享机制：在私聊中允许主动附带生活随拍
        image_config = self.config.get('persona_image_config', {})
        if is_private and image_config.get('available', False) and image_config.get('allow_proactive_share', True):
            try:
                images = list_persona_images(Path(self.plugin_data_path), image_config)
                if images:
                    placeholder_tag = str(image_config.get('placeholder_tag') or 'pic').strip() or 'pic'
                    persona_prompt = (
                        f"{persona_prompt}\n\n"
                        f"你如果在聊天中想向对方主动分享自己此刻的生活随拍或自拍照，可在句末附带生活照占位符 [{placeholder_tag}:图片ID]"
                        f"（可用生活照ID：{format_image_list(images, 8)}）。仅在分享生活或氛围自然时附带，不要强行发图。"
                    ).strip()
            except Exception:
                pass

        # 主动搭话中的表情包支持（按概率轻量注入）
        meme_config = self.config.get('meme_config', {})
        if meme_config.get('meme_available', False) and random.random() < float(meme_config.get('emoji_attach_positive', 0.6) or 0.6):
            m_tag = str(meme_config.get('placeholder_tag') or 'meme').strip() or 'meme'
            persona_prompt = (
                f"{persona_prompt}\n\n"
                f"在句末可顺手附带一个贴合情绪的表情包 [{m_tag}:开心/难过/惊讶/无语/愤怒/困惑/害羞/搞笑]，非必要不用。"
            ).strip()

        # 主动搭话中的 AI 生图支持（想向对方主动分享画作或眼前画面）
        gen_config = self.config.get('image_gen_config', {})
        if gen_config.get('available', False) and str(gen_config.get('model') or '').strip():
            d_tag = str(gen_config.get('placeholder_tag') or 'draw').strip() or 'draw'
            persona_prompt = (
                f"{persona_prompt}\n\n"
                f"若你想向对方主动分享自己画好的画、眼前的生动美景或想象画面，可在句末附带生图占位符 [{d_tag}:生动详细的画面描述]（非必要不用）。"
            ).strip()

        text = await generate_proactive_message(
            self.context,
            provider_id=cfg.get('llm_provider_id', ''),
            persona_prompt=persona_prompt,
            time_desc=self._describe_now(user_id=str(state.get('sender_id') or '')),
            recent=recent,
            last_messages=list(state.get('last_messages', [])),
            nickname=user_name,
            bot_name=bot_name,
            is_private=is_private,
        )
        if not text:
            return ''

        if due_items and is_private and state.get('sender_id'):
            for item in due_items:
                self.commitment_service.mark_fulfilled(state['sender_id'], item['id'])

        max_chars = int(cfg.get('max_chars', 120) or 0)
        if max_chars > 0 and len(text) > max_chars:
            text = text[:max_chars] + '…'
        return text

    async def _send_proactive(self, umo: str, text: str, cfg: Dict, is_private: bool = False) -> bool:
        """发送主动消息；支持多模态（文本、表情包、人设生活照、Wiro 生图）与分段发送"""
        if not text:
            return False

        images_to_send = []
        memes_to_send = []
        draw_requests = []

        # 1. 提取并分离表情包
        meme_config = self.config.get('meme_config', {})
        if meme_config.get('meme_available', False):
            m_tag = str(meme_config.get('placeholder_tag') or 'meme').strip() or 'meme'
            text, emotions, _ = self._extract_meme_tags(text, m_tag)
            for emo in emotions:
                meme = self.data_manager.find_meme_by_emotion(emo)
                if meme:
                    p = self.data_manager.meme_library_root / meme.get('filename', '')
                    if p.exists():
                        memes_to_send.append(str(p))

        # 2. 提取并分离生图请求
        gen_config = self.config.get('image_gen_config', {})
        if gen_config.get('available', False) and str(gen_config.get('model') or '').strip():
            d_tag = str(gen_config.get('placeholder_tag') or 'draw').strip() or 'draw'
            text, draws, _ = self._extract_draw_prompt_tags(text, d_tag, limit=1)
            draw_requests.extend(draws)

        # 3. 提取并分离人设生活随拍照
        image_config = self.config.get('persona_image_config', {})
        if is_private and image_config.get('available', False):
            tag = str(image_config.get('placeholder_tag') or 'pic').strip() or 'pic'
            text, keys, _ = self._extract_persona_image_tags(text, tag)
            if keys:
                images = list_persona_images(Path(self.plugin_data_path), image_config)
                for key in keys:
                    img = resolve_persona_image(images, key)
                    if img:
                        images_to_send.append(img['path'])

        # 4. 防御性清除内部泄漏与多余空标签
        text = _strip_internal_leaks(text).strip()
        if not text:
            return False

        seg_cfg = self.config.get('segmented_parser_config', {})
        if seg_cfg.get('available', False):
            lines = [line.strip() for line in text.split('\n') if line.strip()]
            interval = float(seg_cfg.get('send_interval', 0.5) or 0)
        else:
            lines = [text]
            interval = 0

        sent = 0
        total_delay = 0.0
        for index, line in enumerate(lines):
            if index and interval > 0:
                await asyncio.sleep(interval)
                total_delay += interval
            if await self.context.send_message(umo, MessageChain().message(line)):
                sent += 1

        if not sent:
            logger.warning("[Fiscok's][proactive] 主动发言发送失败（未找到对应平台）")
            return False

        logger.info(f"[Fiscok's][proactive] 主动发言：{text[:60]}")
        self._group_last_activity[umo] = time.time()
        bot_name = self._get_bot_display_name(umo)
        self._append_group_line(umo, f"你（{bot_name}）", text, cfg)
        # 写回同一份 AstrBot 会话历史，后续正常对话和下一次主动发言都能看到
        await self._append_assistant_history(umo, text)

        # 5. 异步发送多模态附件（表情包、生活随拍、Wiro 生图）
        post_delay = 0.4
        for meme_path in memes_to_send:
            asyncio.create_task(self._send_meme_separately(umo, meme_path, delay=post_delay))
            post_delay += 0.35

        for img_path in images_to_send:
            asyncio.create_task(self._send_image_separately(umo, img_path, label='生活随拍', delay=post_delay))
            post_delay += 0.4

        for prompt in draw_requests:
            asyncio.create_task(self._draw_and_send(umo, prompt))

        # 若开启了话题跟踪，把这次主动发言也作为一个话题起点（话题跟踪仅针对群聊）
        track_config = self.config.get('topic_tracking_config', {})
        if not is_private and track_config.get('available', False):
            self._start_topic_session(umo, text, list(self._group_recent.get(umo, [])), track_config)

        return True

    def _start_topic_session(self, umo: str, topic: str, recent: List[str], track_config: Dict):
        """以机器人发言为起点开启话题会话"""
        now = time.time()
        max_chars = int(track_config.get('topic_seed_chars', 80) or 0)
        if max_chars > 0 and len(topic) > max_chars:
            topic = topic[:max_chars] + '…'
        self._topic_sessions[umo] = {
            'topic': topic,
            'started_at': now,
            'last_active': now,
            'auto_rounds': 0,
            'idle_since': 0.0,
            'recent': list(recent),
            'lock': asyncio.Lock(),
        }
        logger.info(f"[Fiscok's][track] 开启话题跟踪：{topic[:60]}")

    def _maybe_pick_face_id(self) -> Optional[int]:
        """按概率决定本次是否给收到的消息贴一个 QQ 表情，返回表情 ID 或 None"""
        face_config = self.config.get('face_config', {})
        if not face_config.get('available', False):
            return None

        probability = float(face_config.get('probability', 0.08) or 0)
        if probability <= 0 or random.random() >= probability:
            return None

        raw = str(face_config.get('faces', '') or '')
        candidates = []
        for name in re.split(r'[,，\s]+', raw):
            name = name.strip()
            if not name:
                continue
            if name.isdigit():
                candidates.append(int(name))
            elif name in FACE_PRESETS:
                candidates.append(FACE_PRESETS[name])
        if not candidates:
            return None
        return random.choice(candidates)

    def _spawn_background(self, coro):
        """将协程放入后台执行，并持有引用避免被 GC 回收"""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _init_suzu_bridge(self, config: Dict):
        """按配置启动小铃桌面端 HTTP 桥接（未启用时完全不影响插件）"""
        bridge_cfg = config.get('suzu_bridge_config', {}) or {}
        if not bridge_cfg.get('available', True):
            return
        try:
            from .core.suzu_bridge import SuzuBridge
            self.suzu_bridge = SuzuBridge(self, bridge_cfg)
            self._spawn_background(self.suzu_bridge.start())
        except Exception as e:
            logger.warning(f"[Fiscok's][suzu] 桌面桥接初始化失败: {e}")

    def _extract_emoji_urls(self, event: AstrMessageEvent) -> List[str]:
        """
        从消息中提取表情包（sub_type == 1 的图片）地址（同步执行）
        """
        raw_message = event.message_obj.raw_message

        # 获取消息组件列表
        message_parts = None
        if raw_message and hasattr(raw_message, 'message'):
            message_parts = raw_message.message
        elif event.message_obj and hasattr(event.message_obj, 'message'):
            message_parts = event.message_obj.message
        elif isinstance(raw_message, list):
            message_parts = raw_message

        if not message_parts:
            return []

        urls: List[str] = []
        for message_part in message_parts:
            # 检测表情包类型
            if isinstance(message_part, dict):
                msg_type = message_part.get("type")
                msg_data = message_part.get("data", {})
                is_emoji = msg_type == "image" and msg_data.get("sub_type") == 1
                image_url = msg_data.get("url", "") if is_emoji else ""
            else:
                msg_type = getattr(message_part, 'type', None)
                msg_data = getattr(message_part, 'data', {})
                sub_type = None
                if isinstance(msg_data, dict):
                    sub_type = msg_data.get("sub_type")
                elif hasattr(msg_data, 'sub_type'):
                    sub_type = getattr(msg_data, 'sub_type', None)
                if sub_type is None:
                    sub_type = getattr(message_part, 'sub_type', None)

                is_emoji = msg_type == "image" and sub_type == 1
                image_url = ''
                if is_emoji:
                    if isinstance(msg_data, dict):
                        image_url = msg_data.get("url", "")
                    else:
                        image_url = getattr(msg_data, 'url', '') or getattr(message_part, 'url', '')

            if is_emoji and image_url:
                urls.append(image_url)

        return urls

    async def _learn_meme_from_message(self, image_urls: List[str], source: str, meme_config: Dict):
        """
        从消息中学习表情包：下载、调用 LLM 生成描述、入库（后台异步执行）
        """
        try:
            for image_url in image_urls:
                logger.info(f"[Fiscok's][meme] 检测到表情包: {image_url}")

                # 下载图片到临时目录
                temp_dir = self.data_manager.meme_library_root / 'temp'
                temp_dir.mkdir(parents=True, exist_ok=True)

                # 生成临时文件名
                import time
                temp_filename = f"temp_{int(time.time() * 1000)}.jpg"
                temp_path = temp_dir / temp_filename

                # 下载图片
                success = await self._download_image(image_url, temp_path)
                if not success:
                    logger.warning(f"[Fiscok's][meme] 下载表情包失败: {image_url}")
                    continue

                # 调用 LLM 生成描述
                provider_id = meme_config.get('multimodal_provider_id', '')
                description_result = await generate_meme_description(
                    str(temp_path),
                    self.context,
                    provider_id
                )

                if not description_result:
                    logger.warning("[Fiscok's][meme] LLM 生成描述失败，跳过入库")
                    # 清理临时文件
                    if temp_path.exists():
                        temp_path.unlink()
                    continue

                # 添加到表情库
                meme_id = self.data_manager.add_meme(
                    image_path=str(temp_path),
                    description=description_result.get('description', ''),
                    tags=description_result.get('tags', []),
                    emotion=description_result.get('emotion', 'funny'),
                    source=source
                )

                # 清理临时文件
                if temp_path.exists():
                    temp_path.unlink()

                if meme_id:
                    logger.info(f"[Fiscok's][meme] 成功入库表情包: {meme_id}")
                else:
                    logger.warning("[Fiscok's][meme] 表情包入库失败")

        except Exception as e:
            logger.error(f"[Fiscok's][meme] 学习表情包时出错: {e}", exc_info=True)

    async def _download_image(self, url: str, save_path: Path) -> bool:
        """
        下载图片到指定路径

        Args:
            url: 图片 URL
            save_path: 保存路径

        Returns:
            是否成功
        """
        try:
            async with aiohttp.ClientSession(trust_env=True) as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        logger.warning(f"[Fiscok's][meme] 下载图片失败，状态码: {response.status}")
                        return False

                    async with aiofiles.open(save_path, mode="wb") as f:
                        async for chunk in response.content.iter_chunked(1024):
                            await f.write(chunk)

                    return True
        except Exception as e:
            logger.error(f"[Fiscok's][meme] 下载图片异常: {e}", exc_info=True)
            return False

    @filter.on_llm_response()
    async def on_llm_response_topic_tracking_hook(self, event: AstrMessageEvent, resp):
        """
        机器人发言后开启/刷新话题会话：被 @/唤醒触发时以这次发言开启新话题，
        续聊时仅刷新活跃时间
        """
        track_config = self.config.get('topic_tracking_config', {})
        if not track_config.get('available', False):
            return

        if not event.get_group_id():
            return

        try:
            reply = (getattr(resp, 'completion_text', '') or '').strip()
            trigger = (event.message_str or '').strip()
            if not reply and not trigger:
                return

            umo = event.unified_msg_origin
            now = time.time()
            session = self._topic_sessions.get(umo)

            if session is None or event.is_at_or_wake_command:
                # 被 @/唤醒视为开启新话题：覆盖旧会话，与主动发言共用同一开启链路
                self._start_topic_session(
                    umo,
                    self._build_topic_seed(trigger, reply, track_config),
                    [],
                    track_config,
                )
                session = self._topic_sessions[umo]
                self._append_recent(session, event.get_sender_name() or '群友', trigger, track_config)
                self._append_recent(session, '我', reply, track_config)
            else:
                # 续聊回复：刷新活跃时间，并记录自己的发言
                session['last_active'] = now
                self._append_recent(session, '我', reply, track_config)
        except Exception as e:
            logger.warning(f"[Fiscok's][track] 更新话题会话失败，不影响主流程: {e}")

    @filter.on_llm_response()
    async def on_llm_response_proactive_hook(self, event: AstrMessageEvent, resp):
        """
        主动发起聊天：记录机器人发言，并把“机器人发过言”的群纳入主动聊天候选
        """
        proactive_config = self.config.get('proactive_chat_config', {})
        umo = event.unified_msg_origin
        is_private = not event.get_group_id()
        if is_private:
            if not proactive_config.get('private_available', False):
                return
            if not self._is_user_allowed(event.get_sender_id(), proactive_config):
                return
        elif not proactive_config.get('available', False):
            return

        try:
            reply = (getattr(resp, 'completion_text', '') or '').strip()
            now = time.time()
            self._group_last_activity[umo] = now

            if reply:
                bot_name = self._get_bot_display_name(umo)
                self._append_group_line(umo, f"你（{bot_name}）", reply, proactive_config)

            if not reply:
                return

            state = self._proactive_states.get(umo)
            if state is None:
                # 只有机器人真正发过言的会话才纳入主动聊天，避免在陌生群里突兀发言
                self._proactive_states[umo] = {
                    'is_private': is_private,
                    'sender_id': event.get_sender_id() if is_private else '',
                    'nickname': event.get_sender_name() if is_private else '',
                    'next_try': 0.0,
                    'last_spoke_at': 0.0,
                    'daily_date': '',
                    'daily_count': 0,
                    'last_messages': [],
                }
                logger.info(
                    f"[Fiscok's][proactive] {'私聊用户' if is_private else '群'}已纳入主动聊天候选：{umo}"
                )
            elif is_private:
                # 刷新私聊用户信息（昵称可能变化）
                state['sender_id'] = event.get_sender_id()
                state['nickname'] = event.get_sender_name()
        except Exception as e:
            logger.warning(f"[Fiscok's][proactive] 记录群活跃状态失败，不影响主流程: {e}")

    @filter.on_llm_response()
    async def on_llm_response_hook(self, event: AstrMessageEvent, resp):
        """
        LLM 响应后处理：解析表情包占位符，清理文本和消息链中的占位符，标记待发送的表情包
        """
        text = getattr(resp, 'completion_text', '') or ''
        if not text:
            return

        meme_config = self.config.get('meme_config', {})
        placeholder_tag = str(meme_config.get('placeholder_tag') or 'meme').strip() or 'meme'

        # 无论 meme_available 是否开启，只要文本中出现了表情包占位符或孤立空括号，一律彻底清理，防止泄露给用户
        clean_text, matches, patterns = self._extract_meme_tags(text, placeholder_tag)
        if not patterns:
            return

        # 第一时间无条件从 completion_text 和 result_chain 中剔除标签
        resp.completion_text = clean_text
        self._strip_patterns_from_chain(resp, patterns)

        if not meme_config.get('meme_available', False) or not matches:
            return

        try:
            logger.info(f"[Fiscok's][meme] 截获并剥离 {len(matches)} 个表情包占位符: {matches}")
            is_suzu = bool(event.get_extra('_suzu_pipeline'))

            memes_to_send = []
            for emotion in matches:
                meme = self.data_manager.find_meme_by_emotion(emotion.strip())
                if not meme:
                    logger.info(f"[Fiscok's][meme] 未找到匹配情绪 '{emotion}' 的表情包，已优雅剥离标签")
                    continue

                meme_path = self.data_manager.meme_library_root / meme.get('filename', '')
                if not meme_path.exists():
                    logger.warning(f"[Fiscok's][meme] 表情包文件不存在: {meme_path}")
                    continue

                memes_to_send.append(str(meme_path))
                logger.info(f"[Fiscok's][meme] 已标记表情包待发送: {meme_path}")

            # 保存待发送表情包路径到事件 extra，桌面端同步记录到 clipped 字典
            if memes_to_send:
                event.set_extra("_memes_to_attach", memes_to_send)
                if is_suzu:
                    self.remember_suzu_clipped(
                        event.unified_msg_origin,
                        memes=memes_to_send,
                    )

        except Exception as e:
            logger.error(f"[Fiscok's][meme] 处理表情包查找时出错: {e}", exc_info=True)

    @filter.on_llm_response()
    async def on_llm_response_image_hook(self, event: AstrMessageEvent, resp):
        """
        LLM 响应后处理：解析人设图与生图占位符，清理文本并登记待发送内容
        """
        # 桌面端不发图，但占位符仍要从可见文本里裁掉，意图交给动作规划器
        is_suzu = bool(event.get_extra('_suzu_pipeline'))

        text = getattr(resp, 'completion_text', '') or ''
        if not text:
            return

        images_to_attach = []
        draw_requests = []
        patterns = []

        try:
            image_config = self.config.get('persona_image_config', {})
            if image_config.get('available', False):
                tag = str(image_config.get('placeholder_tag') or 'pic').strip() or 'pic'
                text, keys, pat_list = self._extract_persona_image_tags(text, tag)
                patterns.extend(pat_list)
                if keys:
                    images = list_persona_images(Path(self.plugin_data_path), image_config)
                    for key in keys:
                        image = resolve_persona_image(images, key)
                        if not image:
                            logger.info(f"[Fiscok's][image] 未匹配到人设图: {key}")
                            continue
                        images_to_attach.append(image['path'])
                        logger.info(f"[Fiscok's][image] 已标记人设图待发送: {image['path']}")

            gen_config = self.config.get('image_gen_config', {})
            if gen_config.get('available', False) and str(gen_config.get('model') or '').strip():
                tag = str(gen_config.get('placeholder_tag') or 'draw').strip() or 'draw'
                limit = max(1, int(gen_config.get('max_per_turn', 1) or 1))
                text, prompts, pat_list = self._extract_draw_prompt_tags(text, tag, limit)
                patterns.extend(pat_list)
                if prompts:
                    draw_requests = prompts[:limit]
                    logger.info(f"[Fiscok's][image] 已成功截获并登记生图请求 {len(draw_requests)} 个: {draw_requests}")

            if not patterns:
                return

            resp.completion_text = re.sub(r'\n{3,}', '\n\n', text).strip()
            self._strip_patterns_from_chain(resp, patterns)
            if is_suzu:
                # 桌面端记录裁剪掉的意图与图片完整路径，供动作规划与聊天房多模态消息流使用
                self.remember_suzu_clipped(
                    event.unified_msg_origin,
                    persona_images=images_to_attach,
                    draw_prompts=draw_requests,
                )
            else:
                if images_to_attach:
                    event.set_extra('_images_to_attach', images_to_attach)
                if draw_requests:
                    event.set_extra('_draw_requests', draw_requests)
        except Exception as e:
            logger.error(f"[Fiscok's][image] 处理图片占位符时出错: {e}", exc_info=True)

    @staticmethod
    def _extract_meme_tags(text: str, tag: str = "meme") -> tuple[str, List[str], List[str]]:
        """
        鲁棒提取表情包占位符并从文本中彻底清理剥离。
        无论后续是否能在表情包库中匹配到图片，占位符标签都必须从文本中彻底剔除，
        绝不能让 [meme:情绪] 或 [] 等标签泄露给用户。

        支持以下变体格式：
        1. [meme:情绪], [meme：情绪], 【meme:情绪】, 【meme：情绪】
        2. [meme: 情绪] / [meme: 情绪 ]（冒号后带空格）
        3. [meme]情绪[/meme]（BBCode 格式）
        4. [meme]情绪（未闭合标签）
        5. [表情:情绪], [表情：情绪], [表情包:情绪], [表情包：情绪], 【表情:情绪】, 【表情包:情绪】
        6. [meme], 【meme】, [meme:], [meme：]（空标签或缺失情绪）
        7. 孤立的空方括号或空中文括号 [] / 【】
        """
        emotions = []
        patterns = []
        tags_to_match = [re.escape(tag), r'表情', r'表情包', r'emoji']
        tag_pattern = "|".join(dict.fromkeys(tags_to_match))

        # 1. 标准中英文方括号与冒号 [meme:情绪] / [meme：情绪] / 【meme:情绪】 / 【meme：情绪】
        p1 = rf'[\[【](?:{tag_pattern})\s*[:：]\s*(.+?)[\]】]'
        for m in re.finditer(p1, text):
            emo = m.group(1).strip()
            if emo:
                emotions.append(emo)
        text = re.sub(p1, '', text)
        patterns.append(p1)

        # 2. BBCode 成对标签 [meme]情绪[/meme]
        p2 = rf'\[(?:{tag_pattern})\]\s*(.+?)\s*\[/(?:{tag_pattern})\]'
        for m in re.finditer(p2, text):
            emo = m.group(1).strip()
            if emo:
                emotions.append(emo)
        text = re.sub(p2, '', text)
        patterns.append(p2)

        # 3. 容错单侧标签 [meme]情绪 或 [meme:情绪 直到换行或文本末尾
        p3 = rf'\[(?:{tag_pattern})\s*[:：]?\s*([A-Za-z0-9_\-\.\u4e00-\u9fa5]+)(?=(?:\n|$|[，。！？\s]))'
        for m in re.finditer(p3, text):
            emo = m.group(1).strip()
            if emo:
                emotions.append(emo)
        text = re.sub(p3, '', text)
        patterns.append(p3)

        # 4. 兜底清除残留的空标签或缺失内容的 [meme], 【meme】, [meme:], [meme：]
        p4 = rf'[\[【](?:{tag_pattern})\s*[:：]?\s*[\]】]'
        text = re.sub(p4, '', text)
        patterns.append(p4)

        # 5. 清除孤立的空方括号或中文括号（如 [] 或 【】）
        p5 = r'[\[【]\s*[\]】]'
        text = re.sub(p5, '', text)
        patterns.append(p5)

        # 6. 清理多余空行
        clean_text = re.sub(r'\n{3,}', '\n\n', text).strip()
        return clean_text, emotions, patterns

    @staticmethod
    def _extract_draw_prompt_tags(text: str, tag: str, limit: int = 1) -> tuple[str, List[str], List[str]]:
        """
        鲁棒提取生图提示词并从文本中彻底裁剪剥离，防止格式写歪（如缺少冒号/未闭合标签）导致泄露。
        支持：
        1. [draw:prompt] / [draw：prompt] / 【draw:prompt】 / 【draw：prompt】
        2. [draw]prompt[/draw]
        3. [draw]prompt（直到换行或文本末尾）
        """
        draw_prompts = []
        patterns = []

        # 1. 标准闭合标签（中英文方括号、中英文冒号）
        p1 = rf'[\[【]{re.escape(tag)}\s*[:：]\s*(.+?)[\]】]'
        for m in re.finditer(p1, text, flags=re.DOTALL):
            p = m.group(1).strip()
            if p and len(draw_prompts) < limit:
                draw_prompts.append(p)
        text = re.sub(p1, '', text)
        patterns.append(p1)

        # 2. 成对 BBCode 标签 [draw]...[/draw]
        p2 = rf'\[{re.escape(tag)}\](.+?)\[/{re.escape(tag)}\]'
        for m in re.finditer(p2, text, flags=re.DOTALL):
            p = m.group(1).strip()
            if p and len(draw_prompts) < limit:
                draw_prompts.append(p)
        text = re.sub(p2, '', text)
        patterns.append(p2)

        # 3. 容错前缀标签 [draw] 后面跟单行或未闭合描述（如 [draw]少女站立...）
        p3 = rf'\[{re.escape(tag)}\]\s*(.+?)(?=(?:\n|$))'
        for m in re.finditer(p3, text):
            p = m.group(1).strip()
            if p and len(draw_prompts) < limit:
                draw_prompts.append(p)
        text = re.sub(p3, '', text)
        patterns.append(p3)

        # 4. 兜底清除残留孤立标签
        p4 = rf'[\[【]{re.escape(tag)}[\]】]'
        text = re.sub(p4, '', text)
        patterns.append(p4)

        return text, draw_prompts, patterns

    @staticmethod
    def _extract_persona_image_tags(text: str, tag: str) -> tuple[str, List[str], List[str]]:
        """
        鲁棒提取人设图占位符。
        支持：[pic:id], [pic：id], 【pic:id】, [pic]id[/pic], [pic]id
        """
        keys = []
        patterns = []

        p1 = rf'[\[【]{re.escape(tag)}\s*[:：]\s*(.+?)[\]】]'
        for m in re.finditer(p1, text):
            k = m.group(1).strip()
            if k:
                keys.append(k)
        text = re.sub(p1, '', text)
        patterns.append(p1)

        p2 = rf'\[{re.escape(tag)}\]([A-Za-z0-9_\-\.\u4e00-\u9fa5]+)\[/{re.escape(tag)}\]'
        for m in re.finditer(p2, text):
            k = m.group(1).strip()
            if k:
                keys.append(k)
        text = re.sub(p2, '', text)
        patterns.append(p2)

        p3 = rf'\[{re.escape(tag)}\]\s*([A-Za-z0-9_\-\.\u4e00-\u9fa5]+)'
        for m in re.finditer(p3, text):
            k = m.group(1).strip()
            if k:
                keys.append(k)
        text = re.sub(p3, '', text)
        patterns.append(p3)

        p4 = rf'[\[【]{re.escape(tag)}[\]】]'
        text = re.sub(p4, '', text)
        patterns.append(p4)

        return text, keys, patterns

    @staticmethod
    def _strip_patterns_from_chain(resp, patterns: List[str]):
        """同步清理 result_chain 的 Plain 文本中的图片占位符"""
        if not patterns or not getattr(resp, 'result_chain', None):
            return
        chain = getattr(resp.result_chain, 'chain', []) or []
        for component in chain:
            if isinstance(component, Plain):
                for pattern in patterns:
                    component.text = re.sub(pattern, '', component.text)
                component.text = re.sub(r'\n{3,}', '\n\n', component.text).strip()

    def remember_suzu_clipped(self, umo: str, **tags) -> None:
        """记录桌面端被裁剪的图片/表情包意图，供动作规划器编排，不进入可见文本"""
        if not umo:
            return
        bucket = self._suzu_clipped_tags.setdefault(umo, {})
        for key, values in tags.items():
            items = [str(item).strip() for item in (values or []) if str(item).strip()]
            if items:
                bucket[key] = items[:5]
        while len(self._suzu_clipped_tags) > 200:
            self._suzu_clipped_tags.pop(next(iter(self._suzu_clipped_tags)))

    def take_suzu_clipped(self, umo: str) -> Dict[str, List[str]]:
        """取走并清空桌面端被裁剪的意图（由桥接在动作规划前调用）"""
        return self._suzu_clipped_tags.pop(umo, {}) or {}

    @filter.on_decorating_result()
    async def on_decorating_result_progression_hook(self, event: AstrMessageEvent):
        """
        话题自动行进：检测模型回复中的 [CONTINUE: ...] 或 [DONE]，
        将其从可见 Plain 消息组件中裁剪，并启动/推进持续执行任务
        """
        result = event.get_result()
        if result is None or not result.is_model_result() or not result.chain:
            return

        full_text = ""
        has_tag = False
        for component in result.chain:
            if isinstance(component, Plain):
                txt = component.text or ""
                full_text += txt
                if _PROGRESSION_TAG_RE.search(txt):
                    has_tag = True

        if not has_tag:
            return

        prog_cfg = self.config.get('topic_progression_config', {})
        umo = event.unified_msg_origin
        user_id = str(event.get_sender_id() or "")
        nickname = self.nickname_service.get_anchored_nickname(user_id, event.get_sender_name() or "")

        # 调用行进引擎启动或推进行进循环
        self.progression_service.on_model_reply(
            umo=umo,
            user_id=user_id,
            nickname=nickname,
            raw_text=full_text,
            config=prog_cfg,
        )

        # 裁剪 Plain 组件中的标签与元状态自语
        for component in result.chain:
            if isinstance(component, Plain):
                component.text = self.progression_service.check_and_strip_tags(component.text or '')[0]

    @filter.on_decorating_result()
    async def on_decorating_result_sanitize_hook(self, event: AstrMessageEvent):
        """
        发送前兜底清理：若模型把 <system_reminder>（用户 ID、昵称、时间等内部提示）
        原样复述出来，则在此删除对应内容，避免内部信息发给用户
        """
        result = event.get_result()
        if result is None or not result.is_model_result() or not result.chain:
            return

        try:
            cleaned = []
            for component in result.chain:
                if isinstance(component, Plain):
                    component.text = _strip_internal_leaks(component.text)
                    if not component.text:
                        continue
                cleaned.append(component)
            result.chain = cleaned
        except Exception as e:
            logger.error(f"[Fiscok's][sanitize] 清理回复中的内部提示失败: {e}")

    @filter.on_decorating_result()
    async def on_decorating_result_hook(self, event: AstrMessageEvent):
        """
        发送消息前装饰：清理消息链中的占位符残留，并延迟单独发送表情包图片
        """
        # Live2D 桌面端注入的事件由桥接回包，不能把表情包发到真实 QQ
        if event.get_extra("_suzu_pipeline"):
            return

        try:
            # 无论是否有待发送表情包，先无条件执行全量防御性清洗（清除占位符与孤立 []）
            result = event.get_result()
            if result and result.chain:
                for component in result.chain:
                    if isinstance(component, Plain):
                        component.text = _strip_internal_leaks(component.text)

            memes_paths = event.get_extra("_memes_to_attach", [])
            if not memes_paths:
                return

            # 若开启了分段拆分发送，计算所有文本段发送完毕的总耗时，将表情包延迟安排在文本全部到达之后
            seg_cfg = self.config.get('segmented_parser_config', {})
            delay = 0.5
            if seg_cfg.get('available', False) and result and result.chain:
                total_delay = 0.0
                base_interval = float(seg_cfg.get('send_interval', 0.5) or 0.5)
                dynamic_typing = seg_cfg.get('dynamic_typing', True)
                for comp in result.chain:
                    if isinstance(comp, Plain):
                        lines = [l.strip() for l in (comp.text or '').split('\n') if l.strip()]
                        for idx, l in enumerate(lines):
                            if idx > 0:
                                if dynamic_typing and hasattr(self, "typing_service"):
                                    total_delay += self.typing_service.calculate_delay(l, base=base_interval)
                                else:
                                    total_delay += base_interval
                if total_delay > 0:
                    delay = total_delay + 0.35  # 在最后一句文本发出后再发送表情包

            # 延迟单独发送表情包图片（确保文本消息全部先到达）
            umo = event.unified_msg_origin
            for meme_path in memes_paths:
                asyncio.create_task(self._send_meme_separately(umo, meme_path, delay=delay))

            # 清除 extra 避免重复发送
            event.set_extra("_memes_to_attach", [])

        except Exception as e:
            logger.error(f"[Fiscok's][meme] 装饰消息链时出错: {e}", exc_info=True)

    @filter.on_decorating_result()
    async def on_decorating_result_image_hook(self, event: AstrMessageEvent):
        """
        发送前：把已登记的人设图单独发出，并把生图请求交给后台生成后发送
        """
        if event.get_extra('_suzu_pipeline'):
            return

        images = event.get_extra('_images_to_attach', [])
        draws = event.get_extra('_draw_requests', [])
        if not images and not draws:
            return

        try:
            umo = event.unified_msg_origin
            base_delay = float(
                self.config.get('persona_image_config', {}).get('send_delay', 0.6) or 0
            )

            # 若开启分段发送，将人设立绘图片安排在文本全部发送完之后
            seg_cfg = self.config.get('segmented_parser_config', {})
            delay = base_delay
            result = event.get_result()
            if seg_cfg.get('available', False) and result and result.chain:
                total_delay = 0.0
                base_interval = float(seg_cfg.get('send_interval', 0.5) or 0.5)
                dynamic_typing = seg_cfg.get('dynamic_typing', True)
                for comp in result.chain:
                    if isinstance(comp, Plain):
                        lines = [l.strip() for l in (comp.text or '').split('\n') if l.strip()]
                        for idx, l in enumerate(lines):
                            if idx > 0:
                                if dynamic_typing and hasattr(self, "typing_service"):
                                    total_delay += self.typing_service.calculate_delay(l, base=base_interval)
                                else:
                                    total_delay += base_interval
                if total_delay > 0:
                    delay = total_delay + base_delay

            for image_path in images:
                asyncio.create_task(
                    self._send_image_separately(umo, image_path, '人设图', delay)
                )
            for prompt in draws:
                asyncio.create_task(self._draw_and_send(umo, prompt))

            event.set_extra('_images_to_attach', [])
            event.set_extra('_draw_requests', [])
        except Exception as e:
            logger.error(f"[Fiscok's][image] 发送图片时出错: {e}", exc_info=True)

    @filter.on_decorating_result()
    async def on_decorating_result_live2d_coyote_sync_hook(self, event: AstrMessageEvent):
        """
        QQ 消息实时同步至 Live2D 桌面端，联动触发 DG-Lab 郊狼脉冲发生器与动作响应
        """
        if event.get_extra("_suzu_pipeline"):
            return
        bridge = getattr(self, "suzu_bridge", None)
        if not bridge or getattr(bridge, "_runner", None) is None:
            return

        result = event.get_result()
        if result is None or not result.is_model_result() or not result.chain:
            return

        sender_id = str(event.get_sender_id() or "")
        # 如果桌面端在场（5分钟内有交互）或命中绑定的 QQ：
        is_desktop_active = self.presence_service.is_desktop_active(sender_id) if hasattr(self, "presence_service") else False
        is_bound_qq = bool(self.suzu_bridge.memory_qq and sender_id == self.suzu_bridge.memory_qq)
        if not is_desktop_active and not is_bound_qq:
            return

        bot_reply = ""
        for comp in result.chain:
            if isinstance(comp, Plain):
                bot_reply += (comp.text or "")
        bot_reply = bot_reply.strip()
        if not bot_reply:
            return

        user_msg = str(event.message_str or "").strip()
        nickname = self.nickname_service.get_anchored_nickname(sender_id, event.get_sender_name() or "对方")
        scope_key = self.emotion_service.get_scope_key(event) if hasattr(self, "emotion_service") else sender_id
        emotion = self.get_current_emotion(scope_key) if hasattr(self, "get_current_emotion") else ""
        affinity = self.data_manager.get_user_affinity(sender_id, nickname)
        bond_stage = ""
        if hasattr(self, "emotion_service") and self.emotion_service:
            bond_stage, _ = self.emotion_service.get_bond_stage(affinity)

        asyncio.create_task(
            self.suzu_bridge.on_qq_chat_event(
                user_id=sender_id,
                nickname=nickname,
                user_message=user_msg,
                bot_reply=bot_reply,
                emotion=emotion,
                affinity=affinity,
                bond_stage=bond_stage,
            )
        )

    @filter.on_decorating_result()
    async def on_decorating_result_split_hook(self, event: AstrMessageEvent):
        """
        发送前将 LLM 回复按换行符拆分为多条消息分别发送（跳过空白行）
        定义在表情包装饰钩子之后，确保先清理占位符再拆分
        """
        segmented_config = self.config.get('segmented_parser_config', {})
        if event.get_extra('_suzu_pipeline'):
            # 桌面端回复由桥接统一收取，不能拆成多条发到真实 QQ
            return
        if not segmented_config.get('available', False):
            return

        result = event.get_result()
        if result is None or not result.is_model_result():
            return

        # 收集文本段（按换行拆分、跳过空白行）与非文本组件
        plain_segments = []
        other_comps = []
        if result.chain:
            for component in result.chain:
                if isinstance(component, Plain):
                    # 拆分前统一执行终极防御性清洗，剥离任何残留占位符与孤立空括号
                    clean_text = _strip_internal_leaks(component.text or '')
                    for line in clean_text.split("\n"):
                        line = line.strip()
                        # 过滤空白行、孤立的空括号以及残留的标签符号
                        if line and line not in ("[]", "【】", "[ ]", "【 】"):
                            plain_segments.append(line)
                else:
                    other_comps.append(component)

        if len(plain_segments) + len(other_comps) <= 1:
            return

        try:
            umo = event.unified_msg_origin
            # 先发送非文本组件（如图片/表情包）
            if other_comps:
                await self.context.send_message(umo, MessageChain(chain=other_comps))

            # 再逐行发送文本（应用拟真动态打字延迟与正在输入中状态）
            base_interval = float(segmented_config.get('send_interval', 0.5) or 0.5)
            dynamic_typing = segmented_config.get('dynamic_typing', True)

            for i, line in enumerate(plain_segments):
                if dynamic_typing and hasattr(self, "typing_service"):
                    delay = self.typing_service.calculate_delay(line, base=base_interval)
                    await self.typing_service.try_set_input_status(event)
                else:
                    delay = base_interval

                if i > 0 and delay > 0:
                    await asyncio.sleep(delay)

                await self.context.send_message(umo, MessageChain(chain=[Plain(line)]))

            # 原消息链不再重复发送
            event.clear_result()
        except Exception as e:
            logger.error(f"[Fiscok's][segmented] 分段发送失败: {e}", exc_info=True)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def face_react_on_message(self, event: AstrMessageEvent):
        """
        收到消息后按概率给这条消息贴一个 QQ 表情回应
        （调用协议端 set_msg_emoji_like，不支持时静默跳过）
        """
        face_id = self._maybe_pick_face_id()
        if face_id is None:
            return

        sender_id = event.get_sender_id()
        if not sender_id or sender_id == event.get_self_id():
            return

        message = (event.message_str or '').strip()
        if not message or message.startswith(('/', '／')):
            return

        # 默认只在话题进行中贴表情：机器人没接话时也能刷存在感，更像在听
        face_config = self.config.get('face_config', {})
        if face_config.get('only_in_topic', True) and not self._topic_sessions.get(event.unified_msg_origin):
            return

        message_id = getattr(event.message_obj, 'message_id', None)
        api = getattr(getattr(event, 'bot', None), 'api', None)
        if not message_id or not hasattr(api, 'call_action'):
            return

        try:
            if str(message_id).isdigit():
                message_id = int(message_id)
            await api.call_action(
                'set_msg_emoji_like', message_id=message_id, emoji_id=str(face_id)
            )
            logger.info(f"[Fiscok's][face] 已给消息贴表情（{face_id}）：{message[:40]}")
        except Exception as e:
            logger.debug(f"[Fiscok's][face] 贴表情失败（可能协议端不支持）: {e}")

    async def _send_meme_separately(self, umo: str, meme_path: str, delay: float = 0.5):
        """
        延迟发送表情包图片（单独一条消息），确保文本消息先到达
        """
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            path = Path(meme_path)
            if path.exists():
                chain = MessageChain(chain=[Image.fromFileSystem(str(path))])
                await self.context.send_message(umo, chain)
                logger.info(f"[Fiscok's][meme] 已单独发送表情包: {meme_path} (延迟 {delay:.2f}s)")
            else:
                logger.warning(f"[Fiscok's][meme] 表情包文件不存在，跳过: {meme_path}")
        except Exception as e:
            logger.error(f"[Fiscok's][meme] 单独发送表情包失败: {e}", exc_info=True)

    async def _send_image_separately(
        self, umo: str, image_path: str, label: str = '图片', delay: float = 0.5
    ):
        """延迟单独发送一张本地图片，确保文本消息先到达"""
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            path = Path(image_path)
            if not path.exists():
                logger.warning(f"[Fiscok's][image] {label}文件不存在，跳过: {image_path}")
                return
            chain = MessageChain(chain=[Image.fromFileSystem(str(path))])
            await self.context.send_message(umo, chain)
            logger.info(f"[Fiscok's][image] 已发送{label}: {image_path}")
        except Exception as e:
            logger.error(f"[Fiscok's][image] 发送{label}失败: {e}", exc_info=True)

    async def _draw_and_send(self, umo: str, prompt: str):
        """后台调用 Wiro REST 生图，成功后再单独发送生成结果"""
        try:
            config = self.config.get('image_gen_config', {})
            reference = resolve_reference_image(
                Path(self.plugin_data_path),
                self.config.get('persona_image_config', {}),
                config,
            )
            path = await generate_image(
                config,
                prompt,
                Path(self.data_manager.generated_image_root),
                reference_image=reference,
            )
            if path is None:
                return
            await self._send_image_separately(umo, str(path), '生成图', 0.8)
        except Exception as e:
            logger.error(f"[Fiscok's][image] 生成并发送图片失败: {e}", exc_info=True)

    @filter.command('bot_life_status', alias={'生活状态', '日常'})
    async def bot_life_status(self, event: AstrMessageEvent, action: str = "", extra: str = ""):
        """
        查看或管理机器人今日自主虚拟生活日常
        - /日常：查看当前生活状态与心情
        - /日常 列表（或 /日常 日程）：查看今日 24 小时完整规划
        - /日常 刷新（或 /日常 重新生成）：让模型立即重新构想今日日程
        - /日常 设置 <内容>：手动设置此刻正在做的事情
        - /日常 恢复：清除手动设置，恢复模型日程
        """
        action = action.strip()
        sender_id = str(event.get_sender_id() or "")

        if action in ("列表", "日程", "安排"):
            schedule_data = self.proactive_service.get_today_schedule()
            theme = schedule_data.get("day_theme", "平凡而美好的一天")
            date_str = schedule_data.get("date", "")
            lines = [f"📅 机器人今日日程规划 ({date_str})：\n🌿 主题：{theme}\n"]
            for slot in schedule_data.get("schedule") or []:
                lines.append(f"⏰ {slot.get('start'):02d}:00-{slot.get('end'):02d}:00 [{slot.get('period')}]：\n   {slot.get('activity')}")
            yield event.plain_result("\n".join(lines))
            return

        if action in ("刷新", "重新生成", "重新规划"):
            yield event.plain_result("正在调用模型重新构思今日 24 小时生活日程，请稍候…")
            success = await self._generate_today_life_schedule()
            if success:
                schedule_data = self.proactive_service.get_today_schedule()
                yield event.plain_result(
                    f"✨ 规划完成！今日新主题：{schedule_data.get('day_theme')}\n"
                    f"当前正在做：{self.proactive_service.get_bot_current_activity()}"
                )
            else:
                yield event.plain_result("规划遇到异常，已平滑保留当前日程。")
            return

        if action in ("设置", "自定义"):
            custom_act = extra.strip()
            if not custom_act:
                yield event.plain_result("格式：/日常 设置 <正在做的事情内容>")
                return
            self.proactive_service.set_custom_activity(custom_act)
            yield event.plain_result(f"已手动将机器人此刻状态设定为：{custom_act}")
            return

        if action in ("恢复", "重置"):
            self.proactive_service.clear_custom_activity()
            yield event.plain_result(f"已清除手动设定，恢复模型自主日程：{self.proactive_service.get_bot_current_activity()}")
            return

        # 默认：查看当前生活状态
        circadian = self.proactive_service.get_circadian_hint(sender_id)
        scope_key = sender_id if not event.get_group_id() else event.unified_msg_origin
        current_emo = self.get_current_emotion(scope_key)
        activity = self.proactive_service.get_bot_current_activity()

        msg = (
            f"🌿 机器人的虚拟日常：\n"
            f"{circadian}\n"
            f"此刻心情：{current_emo}\n"
            f"当前正在做：{activity}\n\n"
            f"（提示：输入「/日常 日程」可查看全天规划，输入「/日常 刷新」可让模型重新构思）"
        )
        yield event.plain_result(msg)

    @filter.command('progression_status', alias={'行进状态', '任务状态'})
    async def progression_status(self, event: AstrMessageEvent):
        """查看当前会话的自动行进任务状态"""
        umo = event.unified_msg_origin
        session = self.progression_service.get_session(umo)
        if not session or not session.is_active:
            yield event.plain_result("当前会话没有正在运行的持续任务。")
            return
        status = "等待中" if session.is_waiting else "正在生成"
        yield event.plain_result(
            f"🔄 自动行进任务状态：\n"
            f"目标：{session.task_goal}\n"
            f"当前阶段：第 {session.round}/{session.max_rounds} 轮（{status}）\n"
            f"下一步规划：{session.next_step}\n"
            f"待合并插话数：{len(session.pending_user_messages)} 条"
        )

    @filter.command('progression_stop', alias={'停止任务', '结束任务'})
    async def progression_stop(self, event: AstrMessageEvent):
        """强制终止当前会话的自动行进任务"""
        umo = event.unified_msg_origin
        success = self.progression_service.stop_session(umo, "用户手动终止指令")
        if success:
            yield event.plain_result("已成功终止当前持续进行任务。")
        else:
            yield event.plain_result("当前会话没有正在运行的持续任务。")

    # 临时测试用指令
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command('pull_cache_test', alias={'拉取测试'})
    async def test_command_1(self, event: AstrMessageEvent):
        """
        这是一个测试指令，用于验证推特缓存功能
        """
        await fetch_twitter_data('aimi_sound', self.data_manager, self.rssHub_full_url)
        yield event.plain_result("已执行测试指令，检查日志以验证推特")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command('push_cache_test', alias={'推送测试'})
    async def test_command_2(self, event: AstrMessageEvent):
        """
        这是一个测试指令，用于验证推特定时推送功能
        """
        await self.twitter_scheduled_push()
        yield event.plain_result("已执行测试指令，检查对应群聊以验证推送内容")

    # --- Bilibili视频发布统计（火星救援） ---
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def bili_video_count(self, event: AstrMessageEvent):
        """
        解析 Bilibili 链接并判断是否在该群聊被发送过
        仅处理主动发送的消息，忽略引用和转发消息
        """
        # 检查消息是否包含引用或转发组件
        if event.message_obj and event.message_obj.message:
            for component in event.message_obj.message:
                if isinstance(component, (Reply, Forward)):
                    return  # 忽略引用和转发消息

        bvid = await get_bvid(event)
        group_id = event.get_group_id()
        sender_id = event.get_sender_id()
        sender_nickname = event.get_sender_name()

        if bvid and group_id and sender_id:
            video_storage = self.data_manager.get_bili_video_storage(group_id, bvid)
            if video_storage:
                first_sharer = video_storage['first_sharer']
                timestamp = video_storage['timestamp']
                count = video_storage['count']

                response_message = (f'本视频已经被{first_sharer}于{timestamp}发布过啦！'
                                    f'目前已经被群友发布了{count}次，又要重复吗，这绝望的轮回...')
                yield event.plain_result(response_message)
            else:
                self.data_manager.update_bili_video_storage(group_id, sender_nickname, sender_id, bvid)
                response_message = (f'还是第一次在这里看到这个视频呢，'
                                    f'为什么要和我说这个...')
                yield event.plain_result(response_message)
        else:
            # 默认通行
            return

    # --- 推特缓存更新 ---
    async def twitter_cache_update(self):
        """
        定期从 RSSHub 获取订阅的推特账号的最新动态，并更新缓存
        """
        while self.running:
            twitter_config = self.config.get('twitter_subscription_config', {})
            interval = twitter_config.get("twitter_push_cache_time", 1)
            await asyncio.sleep(3600 * interval)  # 每小时更新一次
            if not twitter_config.get("twitter_subscription_available"):
                continue
            subscriptions = self.data_manager.get_twitter_subscriptions()
            if not subscriptions:
                continue
            await self._refresh_twitter_cache(subscriptions, twitter_config)

    async def _refresh_twitter_cache(self, subscriptions: List[str], twitter_config: Dict):
        """
        串行拉取各订阅账号的最新动态：账号之间按配置间隔等待，并复用同一个 HTTP 会话
        """
        fetch_interval = twitter_config.get("twitter_fetch_interval", 60)
        logger.info(f"[Fiscok's][twitter_push]正在更新推特缓存，共 {len(subscriptions)} 个订阅")
        async with aiohttp.ClientSession() as session:
            for idx, twitter_id in enumerate(subscriptions):
                if idx > 0 and fetch_interval > 0:
                    await asyncio.sleep(fetch_interval)
                logger.info(f"[Fiscok's][twitter_push]正在拉取推特账号 @{twitter_id} 的最新动态")
                await fetch_twitter_data(twitter_id, self.data_manager, self.rssHub_full_url, session=session)

    # --- 推特定时推送 ---
    async def twitter_scheduled_push(self):
        """
        将未推送的推特缓存推送到对应的群聊
        """
        logger.info(f"[Fiscok's][twitter_push]正在执行定时推送任务")
        subscriptions = self.data_manager.get_all_twitter_subscriptions()
        unified_msg_origins = self.data_manager.get_umo()
        push_interval = self.config.get('twitter_subscription_config', {}).get("twitter_push_interval", 5)
        logger.info(f"[Fiscok's][twitter_push]当前订阅列表: {subscriptions}")
        first_send = True

        for subscription in subscriptions:
            logger.info(f"[Fiscok's][twitter_push]正在处理订阅 @{subscription['twitter_id']} 的推送")
            alias = subscription['alias'] if subscription['alias'] else subscription['twitter_id']
            twitter_id = subscription['twitter_id']
            group_ids = subscription['group_ids']

            forward_node = self._quote_info_create(
                alias=alias,
                account_id=twitter_id,
                # 只读取用于转发的少量缓存内容，避免把该账号全部未推送缓存都载入内存
                cache_getter=lambda account_id: self.data_manager.get_twitter_cache(account_id, limit=10),
                platform_name="动态"
            )
            if forward_node is None:
                logger.info(f"[Fiscok's][twitter_push]未找到 @{twitter_id} 的有效缓存，跳过推送")
                continue
            message_chain = MessageChain(chain=[forward_node])

            for group_id in group_ids:
                umo = unified_msg_origins.get(group_id)
                # 仅在两次发送之间节流，避免无谓地等待首条消息
                if not first_send and push_interval > 0:
                    await asyncio.sleep(push_interval)
                first_send = False
                logger.info(f"[Fiscok's][twitter_push]正在向群 {group_id} 推送 @{twitter_id} 的最新动态")
                res = await self.context.send_message(umo, message_chain)
                logger.info(f"[Fiscok's][twitter_push]向群 {group_id} 推送 @{twitter_id} 的结果: {res}")

    # --- 推特订阅推送指令组 ---
    @filter.command_group('twitter_manager', alias={'推特管理'})
    def twitter_manager(self):
        pass

    @twitter_manager.command('subscribe', alias={'订阅'})
    async def twitter_subscribe(self, event: AstrMessageEvent, twitter_id: str, alias: str = None):
        if not re.match(r'^[A-Za-z0-9_]{1,15}$', twitter_id):
            yield event.plain_result("无效的 Twitter ID...也许你应该再看看")
            return

        flag = self.data_manager.add_twitter_subscription(
           event.get_group_id(),
           twitter_id,
           alias,
           event.unified_msg_origin
        )
        if not flag:
            yield event.plain_result(f"订阅失败，可能是因为已经订阅了 @{twitter_id}，或者数据存储出现问题")
            return
        yield event.plain_result(f"已订阅推特账号 @{twitter_id}({alias if alias else '无'})，请等待更新推送")

    @twitter_manager.command('unsubscribe', alias={'取消订阅'})
    async def twitter_unsubscribe(self, event: AstrMessageEvent, twitter_id: str):
        self.data_manager.remove_twitter_subscription(event.get_group_id(), twitter_id)
        yield event.plain_result(f"已取消推特订阅 @{twitter_id}，不再接收更新推送")

    @twitter_manager.command('list', alias={'订阅列表'})
    async def twitter_list(self, event: AstrMessageEvent):
        group_id = event.get_group_id()
        subscriptions = self.data_manager.get_group_twitter_subscriptions(group_id)
        if not subscriptions:
            yield event.plain_result("当前没有订阅任何推特账号")
            return
        response_message = "当前订阅的推特账号列表：\n"
        for sub in subscriptions:
            response_message += f"- @{sub['twitter_id']} ({sub['alias'] if sub['alias'] else '无'})\n"
        yield event.plain_result(response_message)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @twitter_manager.command('update_cookie', alias={'更新Cookie'})
    async def twitter_update_cookie(self, event: AstrMessageEvent, auth_token: str, ct0: str):
        env_path = "/rsshub/.env"  # 容器内的挂载路径

        with open(env_path, "w") as f:
            f.write(f"TWITTER_AUTH_TOKEN={auth_token}\n")
            f.write(f"TWITTER_CT0={ct0}\n")

        # 同步更新统一 cookie 文件
        self.cookies['twitter'] = {"auth_token": auth_token, "ct0": ct0}
        self._save_cookies()

        subprocess.run(["docker", "restart", "rsshub"])
        logger.info("已更新 Twitter Cookie 并重启 RSSHub，新的订阅推送将在几分钟内生效")
        yield event.plain_result("已更新 Twitter Cookie 并重启 RSSHub，新的订阅推送将在几分钟内生效")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @twitter_manager.command('check_available', alias={'检查连接状态'})
    async def twitter_check_available(self, event: AstrMessageEvent):
        status = await check_availability(self.rssHub_full_url)
        if status:
            yield event.plain_result("RSSHub 服务连接正常，可以正常获取推特更新")
        else:
            yield event.plain_result("RSSHub 服务连接异常，可能需要更新cookies")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @twitter_manager.command('trigger_cache_update', alias={'手动缓存更新'})
    async def twitter_trigger_cache_update(self, event: AstrMessageEvent):
        twitter_config = self.config.get('twitter_subscription_config', {})
        if twitter_config.get("twitter_subscription_available"):
            subscriptions = self.data_manager.get_twitter_subscriptions()
            if subscriptions:
                await self._refresh_twitter_cache(subscriptions, twitter_config)
        yield event.plain_result("已手动触发推特缓存更新，请检查日志以验证更新过程")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @twitter_manager.command('trigger_scheduled_push', alias={'手动推送'})
    async def twitter_trigger_scheduled_push(self, event: AstrMessageEvent):
        await self.twitter_scheduled_push()
        yield event.plain_result("已手动触发推特定时推送，请检查对应群聊以验证推送内容")

    # --- 图库管理指令组 ---
    @filter.command_group('gallery_manager', alias={'图库管理'})
    def gallery_manager(self):
        pass

    # --- 话题记忆管理指令组 ---
    @filter.command_group('topic_memory_manager', alias={'话题记忆管理'})
    def topic_memory_manager(self):
        pass

    @topic_memory_manager.command('list', alias={'列表'})
    async def topic_memory_list(self, event: AstrMessageEvent, limit: int = 20):
        topics = self.data_manager.get_topics(event.unified_msg_origin)
        if not topics:
            yield event.plain_result("当前会话的话题记忆库为空")
            return
        recent = topics[-max(1, limit):]
        is_group = bool(event.get_group_id())
        lines = [f"当前会话话题记忆共 {len(topics)} 条，最近 {len(recent)} 条："]
        for topic in recent:
            owner_id = str(topic.get('owner_id', '') or '')
            prefix = f"[QQ{owner_id}] " if is_group and owner_id else ''
            lines.append(f"- {prefix}{topic.get('text', '')}（id={topic.get('id', '')}）")
        lines.append("如需删除某条，发送：话题记忆管理 删除 <id 或关键词>")
        yield event.plain_result("\n".join(lines))

    @topic_memory_manager.command('delete', alias={'删除'})
    async def topic_memory_delete(self, event: AstrMessageEvent, keyword: str):
        raw = (keyword or '').strip().strip('"\'“”')
        topics = self.data_manager.get_topics(event.unified_msg_origin)
        matches = []
        for topic in topics:
            text = str(topic.get('text', ''))
            topic_id = str(topic.get('id', ''))
            if topic_id == raw or topic_id.startswith(raw):
                matches.append(topic)
            elif raw and raw in text:
                matches.append(topic)
        if not matches:
            yield event.plain_result(f"当前会话没有与「{raw}」匹配的话题记忆")
            return
        if len(matches) > 1:
            yield event.plain_result(f"匹配到 {len(matches)} 条，请提供更精确的关键词或 id")
            return
        self.data_manager.delete_topic(matches[0]['id'])
        yield event.plain_result(f"已删除话题记忆：{matches[0].get('text', '')}")

    @topic_memory_manager.command('count', alias={'数量'})
    async def topic_memory_count(self, event: AstrMessageEvent):
        config = self.config.get('topic_memory_config', {})
        yield event.plain_result(
            f"当前会话话题记忆 {self.data_manager.get_topic_count(event.unified_msg_origin)} 条，"
            f"全会话合计 {self.data_manager.get_topic_count()} 条（全局上限 {config.get('max_topics', 300)}）"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @topic_memory_manager.command('clear', alias={'清空'})
    async def topic_memory_clear(self, event: AstrMessageEvent):
        self.data_manager.clear_topics(event.unified_msg_origin)
        yield event.plain_result("已清空当前会话的话题记忆")

    # --- 个人长期记忆管理指令组 ---
    @filter.command_group('personal_memory_manager', alias={'个人记忆'})
    def personal_memory_manager(self):
        pass

    @personal_memory_manager.command('list', alias={'查看'})
    async def personal_memory_list(self, event: AstrMessageEvent, limit: int = 20):
        memories = self.data_manager.get_personal_memories(event.get_sender_id())
        if not memories:
            yield event.plain_result("还没有记录你的个人记忆（仅私聊会自动积累）")
            return
        recent = memories[-max(1, limit):]
        lines = [f"你的个人记忆共 {len(memories)} 条，最近 {len(recent)} 条："]
        for memory in recent:
            label = PERSONAL_MEMORY_CATEGORY_LABELS.get(memory.get('category', ''), '记录')
            lines.append(f"- [{label}] {memory.get('text', '')}（id={memory.get('id', '')}）")
        lines.append("如需删除某条，发送：个人记忆 删除 <id 或关键词>")
        yield event.plain_result("\n".join(lines))

    @personal_memory_manager.command('delete', alias={'删除'})
    async def personal_memory_delete(self, event: AstrMessageEvent, memory_id: str):
        raw = (memory_id or '').strip().strip('"\'“”')
        for prefix in ('id=', 'id：', 'id:'):
            if raw.lower().startswith(prefix):
                raw = raw[len(prefix):].strip()

        memories = self.data_manager.get_personal_memories(event.get_sender_id())
        matches = []
        for memory in memories:
            memory_id_value = str(memory.get('id', ''))
            text = str(memory.get('text', ''))
            if memory_id_value == raw or memory_id_value.startswith(raw):
                matches.append(memory)
            elif raw.isdigit() and memory_id_value.endswith(f'_{raw}'):
                matches.append(memory)
            elif raw and raw in text:
                matches.append(memory)

        if not matches:
            known_ids = '、'.join(str(m.get('id', '')) for m in memories[-3:]) or '（暂无记忆）'
            logger.warning(f"[Fiscok's][memory] 删除未命中: input={raw}, 当前共 {len(memories)} 条")
            yield event.plain_result(f"没有找到与「{raw}」匹配的记忆；最近几条的 id：{known_ids}")
            return
        if len(matches) > 1:
            yield event.plain_result(f"匹配到 {len(matches)} 条记忆，请提供更完整的 id 或更精确的关键词")
            return
        self.data_manager.delete_personal_memory(event.get_sender_id(), matches[0]['id'])
        yield event.plain_result(f"已删除记忆：{matches[0].get('text', '')}")

    @personal_memory_manager.command('count', alias={'数量'})
    async def personal_memory_count(self, event: AstrMessageEvent):
        memories = self.data_manager.get_personal_memories(event.get_sender_id())
        max_items = self.config.get('personal_memory_config', {}).get('max_items_per_user', 200)
        yield event.plain_result(f"当前你的个人记忆 {len(memories)} 条，上限 {max_items} 条")

    @personal_memory_manager.command('clear', alias={'清空'})
    async def personal_memory_clear(self, event: AstrMessageEvent):
        self.data_manager.clear_personal_memories(event.get_sender_id())
        yield event.plain_result("已清空你的个人记忆")

    # --- 人设演化管理指令组 ---
    @filter.command_group('persona_manager', alias={'人设管理'})
    def persona_manager(self):
        pass

    @persona_manager.command('show', alias={'查看'})
    async def persona_show(self, event: AstrMessageEvent):
        record = self.data_manager.get_evolved_persona()
        persona = (record.get('persona', '') or '').strip()
        if not persona:
            yield event.plain_result("当前还没有演化出自我设定（开启人设演化并聊天一段时间后会自动形成）")
            return
        lines = ["当前自我设定：", persona]
        if record.get('updated_at'):
            lines.append(f"更新时间：{record['updated_at']}")
        if record.get('reason'):
            lines.append(f"最近调整原因：{record['reason']}")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @persona_manager.command('evolve', alias={'演化一次'})
    async def persona_evolve(self, event: AstrMessageEvent):
        persona_config = self.config.get('persona_evolution_config', {})
        dialogue = '\n'.join(self._persona_recent.get(event.unified_msg_origin, []))
        if not dialogue:
            yield event.plain_result("当前会话的参考素材为空，先聊几句再试")
            return
        result = await evolve_persona(
            self.context,
            provider_id=persona_config.get('llm_provider_id', ''),
            current_persona=self._persona_overlay,
            dialogue=dialogue,
            max_chars=int(persona_config.get('max_chars', 200) or 200),
            compress_prompt=self.prompt_library.get('persona_compress'),
        )
        if not result:
            yield event.plain_result("演化失败（模型不可用或返回内容无法解析），请查看日志")
            return
        if not result.get('changed'):
            yield event.plain_result("模型认为当前设定无需调整")
            return
        persona = (result.get('persona', '') or '').strip()
        if not persona:
            yield event.plain_result("模型没有返回有效的自我设定")
            return
        if self.data_manager.save_evolved_persona(persona, result.get('reason', '')):
            self._persona_overlay = persona
            yield event.plain_result(f"人设已更新：\n{persona}")
        else:
            yield event.plain_result("保存人设失败，请查看日志")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @persona_manager.command('reset', alias={'重置'})
    async def persona_reset(self, event: AstrMessageEvent):
        self.data_manager.reset_evolved_persona()
        self._persona_overlay = ''
        self._persona_recent.clear()
        self._persona_reply_count = 0
        yield event.plain_result("已重置自我设定，回到只使用原生人设的状态")

    # --- 用户固定昵称锚定管理指令组 ---
    @filter.command_group('user_nickname_manager', alias={'用户昵称'})
    def user_nickname_manager(self):
        pass

    @user_nickname_manager.command('show', alias={'查看'})
    async def user_nickname_show(self, event: AstrMessageEvent, target_id: str = ""):
        target_id = target_id.strip() or str(event.get_sender_id())
        identities = self.nickname_service.get_all_identities()
        record = identities.get(target_id)
        if not record:
            yield event.plain_result(f"未找到用户 {target_id} 的固定昵称记录")
            return
        first_name = record.get("first_nickname", "")
        last_name = record.get("last_seen_nickname", "")
        reg_at = record.get("registered_at", "")
        affinity = self.data_manager.get_user_affinity(target_id, first_name)
        bond_stage, _ = self.emotion_service.get_bond_stage(affinity)
        habit_hint = self.proactive_service.get_user_habit_hint(target_id) or "（常规作息）"

        yield event.plain_result(
            f"用户 {target_id} 身份与羁绊记录：\n"
            f"固定锚定昵称：{first_name}\n"
            f"最近上报昵称：{last_name}\n"
            f"好感度与羁绊：{affinity}/100 {bond_stage}\n"
            f"作息习惯画像：{habit_hint}\n"
            f"首次登记时间：{reg_at}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @user_nickname_manager.command('set', alias={'修改'})
    async def user_nickname_set(self, event: AstrMessageEvent, target_id: str, new_nickname: str):
        target_id = target_id.strip()
        new_nickname = new_nickname.strip()
        if not target_id or not new_nickname:
            yield event.plain_result("格式：/用户昵称 修改 <QQ号> <新固定昵称>")
            return
        success = self.nickname_service.set_anchored_nickname(target_id, new_nickname)
        if success:
            yield event.plain_result(f"已成功将用户 {target_id} 的固定昵称修改为：{new_nickname}")
        else:
            yield event.plain_result("修改失败，请检查参数")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @user_nickname_manager.command('reset', alias={'重置'})
    async def user_nickname_reset(self, event: AstrMessageEvent, target_id: str):
        target_id = target_id.strip()
        if not target_id:
            yield event.plain_result("格式：/用户昵称 重置 <QQ号>")
            return
        success = self.nickname_service.reset_anchored_nickname(target_id)
        if success:
            yield event.plain_result(f"已重置用户 {target_id} 的固定昵称记录，下次发言将重新登记")
        else:
            yield event.plain_result(f"未找到用户 {target_id} 的绑定记录")

    # --- 待办约定与情感关怀管理指令组 ---
    @filter.command_group('commitment_manager', alias={'关怀'})
    def commitment_manager(self):
        pass

    @commitment_manager.command('show', alias={'查看'})
    async def commitment_show(self, event: AstrMessageEvent, target_id: str = ""):
        target_id = target_id.strip() or str(event.get_sender_id())
        items = self.commitment_service.get_all_commitments(target_id)
        if not items:
            yield event.plain_result(f"用户 {target_id} 当前没有任何关怀与约定备忘")
            return
        lines = [f"用户 {target_id} 的关怀备忘记录（共 {len(items)} 条）："]
        for item in items:
            t_str = datetime.fromtimestamp(item.get("target_time", 0)).strftime("%m-%d %H:%M")
            status_desc = "待关怀" if item.get("status") == "pending" else ("已回响" if item.get("status") == "fulfilled" else "已过期")
            lines.append(f"[{item.get('id')}] [{status_desc}] ({t_str}) {item.get('topic')}")
        yield event.plain_result("\n".join(lines))

    @commitment_manager.command('add', alias={'添加'})
    async def commitment_add(self, event: AstrMessageEvent, topic: str):
        topic = topic.strip()
        if not topic:
            yield event.plain_result("格式：/关怀 添加 <事项内容，例如：明天下午有答辩/今天重感冒>")
            return
        sender_id = str(event.get_sender_id())
        item_id = self.commitment_service.add_commitment(sender_id, topic)
        if item_id:
            yield event.plain_result(f"已记下该关怀事项 [{item_id}]，将在适宜时机主动问候！")
        else:
            yield event.plain_result("添加失败，请检查参数")

    @commitment_manager.command('delete', alias={'删除'})
    async def commitment_delete(self, event: AstrMessageEvent, item_id: str):
        item_id = item_id.strip()
        if not item_id:
            yield event.plain_result("格式：/关怀 删除 <事项ID>")
            return
        sender_id = str(event.get_sender_id())
        success = self.commitment_service.delete_commitment(sender_id, item_id)
        if success:
            yield event.plain_result(f"已成功删除关怀事项 [{item_id}]")
        else:
            yield event.plain_result(f"未找到事项 [{item_id}]")

    @commitment_manager.command('clear', alias={'清空'})
    async def commitment_clear(self, event: AstrMessageEvent):
        sender_id = str(event.get_sender_id())
        self.commitment_service.clear_commitments(sender_id)
        yield event.plain_result("已清空你的全部关怀与约定记录")

    # --- CLM 自主上下文工作记忆管理指令组 ---
    @filter.command_group('context_manager', alias={'上下文'})
    def context_manager(self):
        pass

    @context_manager.command('show', alias={'查看'})
    async def context_show(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        cf = self.clm_context_service.get_context_file(umo)
        anchors_str = "\n".join([f"- {a}" for a in cf.pinned_anchors]) if cf.pinned_anchors else "（暂无）"
        facts_str = "\n".join([f"- {f}" for f in cf.distilled_facts]) if cf.distilled_facts else "（暂无）"
        summary_str = cf.milestone_summary or "（暂无）"
        yield event.plain_result(
            f"📑 上下文工作记忆账本 (Context File)：\n"
            f"会话：{umo}\n"
            f"轮数进度：{cf.turn_count} 轮（上次整理时间：{cf.last_compacted_at[:19]}）\n\n"
            f"【核心目标与顶层约束】：\n{anchors_str}\n\n"
            f"【关键事实与已确认要点】：\n{facts_str}\n\n"
            f"【历史历程概要】：\n{summary_str}\n\n"
            f"最新对话缓冲：{len(cf.recent_buffer)} 条"
        )

    @context_manager.command('compact', alias={'整理', '压缩'})
    async def context_compact(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        yield event.plain_result("正在为当前会话执行 CLM 自主上下文工作记忆整理与剪枝，请稍候…")
        cfg = self.config.get('context_optimize_config', {})
        success = await self.clm_context_service.compact_context_file(umo, cfg)
        if success:
            cf = self.clm_context_service.get_context_file(umo)
            yield event.plain_result(
                f"整理完成！当前工作记忆账本：{len(cf.pinned_anchors)} 项顶层约束，"
                f"{len(cf.distilled_facts)} 条关键事实。"
            )
        else:
            yield event.plain_result("整理未产生变动或遇到异常，请检查日志。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @context_manager.command('reset', alias={'重置', '清空'})
    async def context_reset(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        success = self.clm_context_service.reset_context_file(umo)
        if success:
            yield event.plain_result("已清空重置当前会话的上下文工作记忆账本。")
        else:
            yield event.plain_result("重置失败或文件不存在。")

    # --- Instagram 缓存更新 ---
    async def instagram_cache_update(self):
        """
        定期拉取订阅的 Instagram 账号的最新内容并更新缓存
        """
        while self.running:
            ins_config = self.config.get('instagram_subscription_config', {})
            interval = ins_config.get('instagram_fetch_interval', 1)
            await asyncio.sleep(interval * 3600)
            if not ins_config.get('instagram_subscription_available', False):
                continue

            # 检查 cookies 有效性
            if not await check_instagram_access(self.ins_loader):
                logger.warning("[Fiscok's][instagram] Instagram cookies 已失效，请更新 cookies.json")
                # 尝试重新加载 cookies
                self.cookies = self._load_cookies()
                ins_cookies = self.cookies.get('instagram', {})
                self.ins_loader = create_loader(ins_cookies)
                if not self.ins_loader or not await check_instagram_access(self.ins_loader):
                    logger.error("[Fiscok's][instagram] Instagram cookies 仍然无效，跳过本次更新")
                    continue
                logger.info("[Fiscok's][instagram] Instagram cookies 已重新加载")

            subscriptions = self.data_manager.get_instagram_subscriptions()
            logger.info(f"[Fiscok's][instagram] 正在更新 Instagram 缓存，共 {len(subscriptions)} 个订阅")

            for username in subscriptions:
                logger.info(f"[Fiscok's][instagram] 正在拉取 @{username} 的最新内容")
                await asyncio.sleep(180)  # 请求间隔
                await fetch_instagram_posts(self.ins_loader, username, self.data_manager)
                if ins_config.get('instagram_fetch_stories', True):
                    await asyncio.sleep(180)
                    await fetch_instagram_stories(self.ins_loader, username, self.data_manager)

    # --- Instagram 定时推送 ---
    async def instagram_scheduled_push(self):
        """
        将未推送的 Instagram 缓存推送到对应的群聊
        """
        logger.info("[Fiscok's][instagram] 正在执行 Instagram 定时推送任务")
        subscriptions = self.data_manager.get_all_instagram_subscriptions()
        unified_msg_origins = self.data_manager.get_instagram_umo()

        for subscription in subscriptions:
            username = subscription['username']
            alias = subscription['alias'] if subscription['alias'] else username
            group_ids = subscription['group_ids']

            forward_node = self._instagram_quote_info_create(alias, username)
            if forward_node is None:
                logger.info(f"[Fiscok's][instagram] 未找到 @{username} 的有效缓存，跳过推送")
                continue
            message_chain = MessageChain(chain=[forward_node])

            for group_id in group_ids:
                umo = unified_msg_origins.get(group_id)
                logger.info(f"[Fiscok's][instagram] 正在向群 {group_id} 推送 @{username} 的最新内容")
                await asyncio.sleep(20)
                res = await self.context.send_message(umo, message_chain)
                logger.info(f"[Fiscok's][instagram] 向群 {group_id} 推送 @{username} 的结果: {res}")

    def _instagram_quote_info_create(self, alias: str, username: str) -> Nodes | None:
        """
        构建 Instagram 推送的转发消息
        """
        return self._quote_info_create(
            alias=alias,
            account_id=username,
            cache_getter=self.data_manager.get_instagram_cache,
            platform_name="Instagram 内容",
            text_fallback=True
        )

    # --- Instagram 订阅指令组 ---
    @filter.command_group('instagram_manager', alias={'ins管理'})
    def instagram_manager(self):
        pass

    @instagram_manager.command('subscribe', alias={'订阅'})
    async def instagram_subscribe(self, event: AstrMessageEvent, username: str, alias: str = None):
        flag = self.data_manager.add_instagram_subscription(
            event.get_group_id(),
            username,
            alias,
            event.unified_msg_origin
        )
        if not flag:
            yield event.plain_result(f"订阅失败，可能是因为已经订阅了 @{username}，或者数据存储出现问题")
            return
        yield event.plain_result(f"已订阅 Instagram 账号 @{username}({alias if alias else '无'})，请等待更新推送")

    @instagram_manager.command('unsubscribe', alias={'取消订阅'})
    async def instagram_unsubscribe(self, event: AstrMessageEvent, username: str):
        self.data_manager.remove_instagram_subscription(event.get_group_id(), username)
        yield event.plain_result(f"已取消 Instagram 订阅 @{username}，不再接收更新推送")

    @instagram_manager.command('list', alias={'订阅列表'})
    async def instagram_list(self, event: AstrMessageEvent):
        group_id = event.get_group_id()
        subscriptions = self.data_manager.get_group_instagram_subscriptions(group_id)
        if not subscriptions:
            yield event.plain_result("当前没有订阅任何 Instagram 账号")
            return
        response_message = "当前订阅的 Instagram 账号列表：\n"
        for sub in subscriptions:
            response_message += f"- @{sub['username']} ({sub['alias'] if sub['alias'] else '无'})\n"
        yield event.plain_result(response_message)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @instagram_manager.command('check_cookies', alias={'检查cookies'})
    async def instagram_check_cookies(self, event: AstrMessageEvent):
        if not self.ins_loader:
            yield event.plain_result("Instagram 功能未启用，请先配置 cookies.json 中的 instagram cookies")
            return
        status = await check_instagram_access(self.ins_loader)
        if status:
            yield event.plain_result("Instagram cookies 有效")
        else:
            yield event.plain_result("Instagram cookies 已失效，请更新 cookies.json 中的 instagram cookies")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @instagram_manager.command('reload_cookies', alias={'重载cookies'})
    async def instagram_reload_cookies(self, event: AstrMessageEvent):
        self.cookies = self._load_cookies()
        ins_cookies = self.cookies.get('instagram', {})
        self.ins_loader = create_loader(ins_cookies)
        if self.ins_loader:
            yield event.plain_result("Instagram cookies 已重新加载")
        else:
            yield event.plain_result("Instagram cookies 加载失败，请检查 cookies.json")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @instagram_manager.command('update_cookies', alias={'更新cookies'})
    async def instagram_update_cookies(self, event: AstrMessageEvent, sessionid: str, ds_user_id: str, csrftoken: str):
        """更新 Instagram cookies"""
        self.cookies['instagram'] = {
            "sessionid": sessionid,
            "ds_user_id": ds_user_id,
            "csrftoken": csrftoken
        }
        self._save_cookies()
        self.ins_loader = create_loader(self.cookies['instagram'])
        if self.ins_loader:
            yield event.plain_result("Instagram cookies 已更新")
        else:
            yield event.plain_result("Instagram cookies 更新失败")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @instagram_manager.command('trigger_cache_update', alias={'手动缓存更新'})
    async def instagram_trigger_cache_update(self, event: AstrMessageEvent):
        if not self.ins_loader:
            yield event.plain_result("Instagram 功能未启用或登录失败")
            return
        ins_config = self.config.get('instagram_subscription_config', {})
        subscriptions = self.data_manager.get_instagram_subscriptions()
        logger.info("[Fiscok's][instagram] 手动触发 Instagram 缓存更新")
        for username in subscriptions:
            await asyncio.sleep(5)
            await fetch_instagram_posts(self.ins_loader, username, self.data_manager)
            if ins_config.get('instagram_fetch_stories', True):
                await asyncio.sleep(5)
                await fetch_instagram_stories(self.ins_loader, username, self.data_manager)
        yield event.plain_result("已手动触发 Instagram 缓存更新，请检查日志以验证更新过程")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @instagram_manager.command('trigger_push', alias={'手动推送'})
    async def instagram_trigger_push(self, event: AstrMessageEvent):
        await self.instagram_scheduled_push()
        yield event.plain_result("已手动触发 Instagram 推送，请检查对应群聊以验证推送内容")

    # --- Cookie 管理辅助方法 ---
    def _load_cookies(self) -> Dict:
        """加载统一 cookie 文件"""
        if not self.cookies_path.exists():
            # 创建默认模板
            default = {"twitter": {"auth_token": "", "ct0": ""}, "instagram": {}}
            self._save_cookies(default)
            return default
        try:
            with open(self.cookies_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"[Fiscok's] 加载 cookies.json 失败: {e}")
            return {"twitter": {}, "instagram": {}}

    def _save_cookies(self, cookies: Dict = None):
        """保存统一 cookie 文件"""
        if cookies is None:
            cookies = self.cookies
        try:
            with open(self.cookies_path, 'w', encoding='utf-8') as f:
                json.dump(cookies, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"[Fiscok's] 保存 cookies.json 失败: {e}")

    # --- 插件销毁方法 ---
    async def terminate(self):
        """可选择实现异步的插件销毁方法，当插件被卸载/停用时会调用。"""
        self.running = False
        self.timer.shutdown()

        # 取消所有后台任务并释放辅助 Provider
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        self._topic_sessions.clear()
        self._group_recent.clear()
        self._proactive_states.clear()
        self._merge_pending.clear()
        self._mention_waiting.clear()
        self._suzu_clipped_tags.clear()
        self._personal_memory_counters.clear()
        self._persona_recent.clear()

        if getattr(self, 'suzu_bridge', None):
            try:
                await self.suzu_bridge.stop()
            except Exception as e:
                logger.warning(f"[Fiscok's][suzu] 停止桌面桥接失败: {e}")
            self.suzu_bridge = None

        await close_aux_providers()

        self.data_manager = None

        logger.info(f"{self.name} 插件已被卸载/停用，相关资源已清理")

    # --- 辅助方法 ---
    def _quote_info_create(self, alias: str, account_id: str,
                           cache_getter, platform_name: str = "动态",
                           text_fallback: bool = False) -> Nodes | None:
        """
        通用的转发消息构建方法（推特和 Instagram 共用）

        Args:
            alias: 显示别名
            account_id: 账号 ID（twitter_id 或 username）
            cache_getter: 获取缓存的方法（如 data_manager.get_twitter_cache）
            platform_name: 平台名称（用于标题文案）
            text_fallback: 文本为空时是否使用 content_type 作为兜底
        """
        def _create_node(_text: str, _image_urls: List[str]) -> Node:
            content_list: List[Any] = [Plain(_text)]
            for _url in _image_urls:
                if _url:
                    content_list.append(Image.fromFileSystem(_url))
            return Node(
                uin=640439951,
                name="鱼豆腐转发版",
                content=content_list
            )

        caches = cache_getter(account_id)[:10]
        if not caches:
            return None

        nodes = [
            Node(
                uin=640439951,
                name="鱼豆腐转发版",
                content=[Plain(f"{alias} @{account_id} 的最新{platform_name}，共 {len(caches)} 条")]
            )
        ]

        for cache in caches:
            text = cache.get('text', '')
            if not text and text_fallback:
                content_type = cache.get('content_type', 'post')
                text = f"[{content_type}]"
            nodes.append(_create_node(text, cache.get('images', [])))

        return Nodes(nodes=nodes)
