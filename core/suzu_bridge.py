"""
小铃（Suzu）桌面端桥接。

在 AstrBot 插件内起一个独立的、Bearer Token 保护的 HTTP 服务，给桌面端提供：
- 人设基线 / 演化自我设定 / 情绪 / 好感度 / 个人记忆的读取
- 以 AstrBot 事件管线完成桌面端聊天（默认），也可选插件直连 Provider
- 桌面端笔记写入个人长期记忆
- 手动触发一次人设演化
- 按 v2 桌面协议返回结构化动作与动作回执

只依赖 aiohttp（AstrBot 自带），不改动 QQ 侧任何行为。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import re
import time
from collections import OrderedDict
from datetime import datetime
from ipaddress import ip_address, ip_network
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web

from astrbot.api import logger
from astrbot.api.message_components import Image

from .api.pipeline_chat_apis import chat_via_astrbot
from .api.persona_evolution_apis import evolve_persona
from .api.personal_memory_apis import retrieve_memories
from .api.provider_utils import resolve_provider
from .api.topic_memory_apis import get_text_embedding, resolve_embedding_provider
from .behavior_sequence import (
    fresh_environment,
    sequence_actions,
    uses_action_catalog,
    validate_execution,
)
from .companion_router import (
    CompanionRouter,
    normalize_capabilities,
    plan_sequence,
)
from .prompt_library import PromptLibrary
from .suzu_settings import Live2DSettings
from .prompts import (
    format_emotion_state_injection,
    format_persona_overlay_injection,
    format_personal_memory_injection,
)

PROTOCOL_VERSION = 2
BRIDGE_VERSION = 2
BRIDGE_PLUGIN = "astrbot_plugin_Fiscok"
MAX_HISTORY = 12
MAX_TEXT = 8000
MAX_IMAGE_BASE64 = 7_000_000
RECEIPT_TTL = 300.0
RECEIPT_MAX = 64
CHAT_TIMEOUT = 60.0
PIPELINE_FIRST_TIMEOUT = 65.0

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_/-]{1,100}$")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=_dumps)


def _error(message: str, status: int = 400, code: str = "") -> web.Response:
    body: Dict[str, Any] = {"ok": False, "error": message}
    if code:
        body["code"] = code
    return _json(body, status=status)


def _iso_now() -> str:
    return datetime.now().isoformat()


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text[:limit] if limit > 0 else text


async def _read_json(request: web.Request) -> Dict[str, Any]:
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _normalize_ip(raw: Any) -> str:
    """把 IPv4-mapped IPv6（::ffff:1.2.3.4）和带 zone 的链路本地地址归一化。"""
    text = str(raw or "").strip()
    if text.startswith("::ffff:"):
        text = text[7:]
    return text.split("%", 1)[0]


def _parse_networks(values: Any) -> List[Any]:
    networks: List[Any] = []
    if not isinstance(values, list):
        return networks
    for raw in values:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            networks.append(ip_network(text, strict=False))
        except ValueError:
            logger.warning(f"[Fiscok's][suzu] 忽略无效的 IP/网段配置: {text}")
    return networks


class SuzuBridge:
    """桌面端桥接服务；由插件实例持有，插件卸载时停止。"""

    def __init__(self, plugin: Any, config: Dict[str, Any]):
        self.plugin = plugin
        self.config = config or {}
        # 监听地址与端口是启动前必须确定的引导配置，其余 Live2D 设置在 WebUI 里维护。
        self.host = str(self.config.get("host") or "127.0.0.1").strip()
        self.port = int(self.config.get("port") or 6199)
        self.settings = Live2DSettings(plugin)
        self.apply_settings(self.settings.data)
        # 提示词库由插件持有；单独实例化时也能直接读数据目录
        self.prompts = getattr(plugin, "prompt_library", None) or PromptLibrary(plugin)
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._started = False
        self._evolve_lock = asyncio.Lock()
        # 供插件 WebUI 展示桌面端最近一次连接与同步行为。
        self.last_client: Dict[str, Any] = {}
        self.last_bootstrap_at: str = ""
        self.last_chat_at: str = ""
        self.request_count = 0
        self.reject_count = 0
        # v2 协议：同会话串行、requestId 去重、动作回执（均为内存驻留）
        self._session_locks: Dict[str, asyncio.Lock] = {}
        self._recent_requests: "OrderedDict[str, float]" = OrderedDict()
        self._action_records: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        # 主动陪伴：事件去重、指令队列、预算与主动话语幂等记录（内存驻留）
        self.companion_router = CompanionRouter(log=logger.info)
        self.last_companion_instance: Dict[str, str] = {}
        self._saved_proactive: "OrderedDict[str, float]" = OrderedDict()
        self._proactive_prompt_cache: tuple = ("", 0.0)
        # 最近同步的动作目录（按会话隔离，模型切换时覆盖），供插件 WebUI 展示
        self._action_catalogs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        # 聊天房多模态消息流历史（供 Live2D 桌面端以聊天气泡流呈现图文混排）
        self._room_message_history: List[Dict[str, Any]] = []
        # SSE 长连接客户端队列（供桌面端实时无延迟接收 QQ 对话与郊狼脉冲事件）
        self._sse_clients: List[asyncio.Queue] = []
        # 插件 WebUI（密码会话）；初始化失败时降级为纯桥接，不影响桌面端使用。
        self.webui = None
        try:
            from .suzu_webui import SuzuWebUI

            self.webui = SuzuWebUI(self)
        except Exception as exc:
            logger.error(f"[Fiscok's][suzu] 插件 WebUI 初始化失败，仅启用桥接: {exc}")

    # ---------------- 运行期设置 ----------------

    def apply_settings(self, data: Dict[str, Any]) -> None:
        """把 WebUI 保存的设置应用到运行中的桥接（令牌/白名单立即生效）"""
        self.token = str(data.get("token") or "").strip()
        self.default_user_id = str(data.get("default_user_id") or "desktop_suzu").strip()
        self.memory_qq = str(data.get("memory_qq") or "").strip()
        self.persona_id = str(data.get("persona_id") or "").strip()
        self.default_nickname = str(data.get("default_nickname") or "小主人").strip()
        self.llm_provider_id = str(data.get("llm_provider_id") or "").strip()
        # astrbot：把消息注入 AstrBot 事件队列，复用主 Agent 管线；direct：插件直连 Provider。
        self.chat_mode = "direct" if data.get("chat_mode") == "direct" else "astrbot"
        self.vision_input = bool(data.get("vision_input", True))
        self.allowed_networks = _parse_networks(data.get("allowed_ips") or [])
        self.trusted_networks = _parse_networks(
            data.get("trusted_proxies") or ["127.0.0.1", "::1"]
        )

    @property
    def local_only(self) -> bool:
        """没有令牌也没有白名单时，/suzu 接口只接受本机请求"""
        return not self.token and not self.allowed_networks

    def save_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """校验并保存 WebUI 提交的设置，返回生效后的设置"""
        data = self.settings.save(payload)
        self.apply_settings(data)
        whitelist = f"{len(self.allowed_networks)} 条" if self.allowed_networks else "未限制"
        logger.info(
            f"[Fiscok's][suzu] Live2D 设置已更新 "
            f"(token={'已配置' if self.token else '未配置'}, 白名单={whitelist})"
        )
        return data

    def settings_view(self) -> Dict[str, Any]:
        """供 WebUI 展示的 Live2D 设置与服务状态"""
        data = dict(self.settings.data)
        try:
            data["personas"] = [
                str(item.get("name") or "")
                for item in self.plugin.context.persona_manager.personas_v3
                if item.get("name")
            ]
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 读取人格列表失败: {exc}")
            data["personas"] = []
        data.update(
            {
                "host": self.host,
                "port": self.port,
                "started": self._started,
                "localOnly": self.local_only,
            }
        )
        return data

    async def restart(self) -> Dict[str, Any]:
        """按当前插件配置重新加载监听地址与端口"""
        old_host, old_port = self.host, self.port
        await self.stop()
        section = self.plugin.config.get("suzu_bridge_config", {}) or {}
        self.host = str(section.get("host") or "127.0.0.1").strip()
        try:
            self.port = int(section.get("port") or 6199)
        except (TypeError, ValueError):
            self.port = 6199
        await self.start()
        if not self._started and (self.host, self.port) != (old_host, old_port):
            # 新地址启动失败时回退到原地址，避免 WebUI 直接失联。
            logger.warning(
                f"[Fiscok's][suzu] 新地址 {self.host}:{self.port} 启动失败，"
                f"回退到 {old_host}:{old_port}"
            )
            self.host, self.port = old_host, old_port
            await self.start()
        return {"ok": self._started, "host": self.host, "port": self.port}

    # ---------------- 生命周期 ----------------

    async def start(self) -> None:
        if self._started:
            return
        if not self.token and not self.allowed_networks:
            # WebUI 有独立的密码会话，可远程访问；但 /suzu 接口只接受本机请求，
            # 由鉴权中间件拦截，避免默认暴露聊天接口。
            logger.warning(
                "[Fiscok's][suzu] 未配置访问令牌与 IP 白名单，"
                "桌面桥接 /suzu 接口只接受本机请求；WebUI 仍可正常访问"
            )
        elif not self.token:
            logger.warning("[Fiscok's][suzu] 未配置访问令牌，仅靠 IP 白名单防护")

        app = web.Application(
            middlewares=[self._auth_middleware],
            # 桌面端截图以 base64 上传，默认 1MiB 不够
            client_max_size=9 * 1024 * 1024,
        )
        app.router.add_get("/suzu/health", self._health)
        app.router.add_get("/suzu/bootstrap", self._bootstrap)
        app.router.add_post("/suzu/chat", self._chat)
        app.router.add_post("/suzu/action-result", self._action_result)
        app.router.add_post("/suzu/companion/sync", self._companion_sync)
        app.router.add_get("/suzu/memory", self._memory)
        app.router.add_post("/suzu/memory/note", self._memory_note)
        app.router.add_post("/suzu/persona/evolve", self._persona_evolve)
        app.router.add_get("/suzu/asset/{kind}/{filename}", self._serve_asset)
        app.router.add_get("/suzu/room/messages", self._room_messages)
        app.router.add_get("/suzu/room/stream", self._room_stream)
        app.router.add_post("/suzu/coyote/trigger", self._coyote_trigger_api)
        app.router.add_post("/suzu/coyote/wave", self._coyote_wave_api)
        if self.webui is not None:
            self.webui.register(app)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port, shutdown_timeout=1)
        logger.info(f"[Fiscok's][suzu] 正在监听 {self.host}:{self.port} ...")
        try:
            await self._site.start()
        except PermissionError as exc:
            logger.error(
                f"[Fiscok's][suzu] 端口 {self.port} 绑定失败（无权限）：{exc}。"
                "Linux/Unix 下低于 1024 的端口需要 root 或 CAP_NET_BIND_SERVICE，"
                "建议改用 1024 以上的端口；Docker 部署还需要在容器映射该端口。"
            )
            await self._runner.cleanup()
            self._runner = None
            self._site = None
            return
        except OSError as exc:
            errno = getattr(exc, "errno", None)
            if errno in (48, 98, 10048):
                reason = "端口已被其他程序占用"
            elif errno in (99, 10049):
                reason = "监听地址不可用（该地址不属于本机网卡）"
            else:
                reason = "端口无法绑定"
            logger.error(
                f"[Fiscok's][suzu] 端口 {self.port} 启动失败（{reason}）：{exc}。"
                "请修改 suzu_bridge_config.port 或关闭占用该端口的程序；"
                "若使用 Docker，请确认宿主机端口已映射到容器内同一端口。"
            )
            await self._runner.cleanup()
            self._runner = None
            self._site = None
            return
        self._started = True
        whitelist = f"{len(self.allowed_networks)} 条" if self.allowed_networks else "未限制"
        logger.info(
            f"[Fiscok's][suzu] 桌面桥接已启动: http://{self.host}:{self.port}/suzu "
            f"(token={'已配置' if self.token else '未配置'}, 白名单={whitelist})"
        )
        logger.info(f"[Fiscok's][suzu] WebUI 地址: http://{self.host}:{self.port}/ "
                    f"(密码见本机日志或插件数据目录 suzu_webui.json)")
        if self.host == "0.0.0.0":
            logger.info(
                "[Fiscok's][suzu] 已监听所有网卡；公网能否访问还取决于云安全组、"
                "Docker 端口映射与前置反向代理（502 通常是代理连不上该端口）"
            )

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None
        logger.info("[Fiscok's][suzu] 桌面桥接已停止")

    # ---------------- 鉴权 ----------------

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        # 白名单校验的是「谁直连到 Bridge」：反代部署时这里应是代理自身地址。
        peer = self._peer_ip(request)
        if self.allowed_networks and not self._in_networks(peer, self.allowed_networks):
            self.reject_count += 1
            client = self._client_ip(request)
            logger.warning(
                f"[Fiscok's][suzu] 拒绝 {client or '未知地址'}（直连 {peer or '未知'}）"
                f" 访问 {request.path}：代理地址不在白名单"
            )
            return _error("来源地址不在白名单", 403)
        if request.method == "OPTIONS":
            return web.Response(status=204)
        # 未配置令牌与白名单时，桌面桥接接口只接受本机请求；WebUI 有自己的密码会话，不受影响。
        # 这里用 _client_ip：经可信反代访问时会取 X-Forwarded-For，避免把代理的 127.0.0.1 当成客户端。
        if (
            self.local_only
            and request.path.startswith("/suzu/")
            and request.path != "/suzu/health"
            and not self._is_loopback(self._client_ip(request))
        ):
            self.reject_count += 1
            logger.warning(
                f"[Fiscok's][suzu] 拒绝 {self._client_ip(request) or '未知地址'} 访问 "
                f"{request.path}：未配置访问令牌，仅允许本机调用"
            )
            return _error("未配置访问令牌，桌面桥接仅允许本机访问", 403)
        # 插件 WebUI 使用独立的密码会话，不走桌面端令牌。
        if request.path == "/" or request.path.startswith("/ui/"):
            return await handler(request)
        if request.path == "/suzu/health":
            return await handler(request)
        if not self.token:
            # 无令牌模式已由上面的本机请求限制保护。
            return await handler(request)
        header = request.headers.get("Authorization", "")
        supplied = header[7:] if header.lower().startswith("bearer ") else ""
        if not supplied:
            supplied = request.headers.get("X-Suzu-Token", "")
        if not hmac.compare_digest(supplied, self.token):
            self.reject_count += 1
            return _error("访问令牌不正确", 401)
        self.request_count += 1
        if request.path.startswith("/suzu/"):
            self.last_client = {
                "at": _iso_now(),
                "ip": self._client_ip(request),
                "peer": peer,
                "path": request.path,
                "method": request.method,
                "userAgent": _clip(request.headers.get("User-Agent"), 120),
            }
        return await handler(request)

    # ---------------- 来源地址 ----------------

    def _peer_ip(self, request: web.Request) -> str:
        peer = ""
        transport = request.transport
        if transport is not None:
            info = transport.get_extra_info("peername")
            if info:
                peer = info[0]
        return _normalize_ip(peer or request.remote or "")

    def _client_ip(self, request: web.Request) -> str:
        """只有可信代理传来的 X-Forwarded-For 才采信，避免客户端伪造来源。"""
        peer = self._peer_ip(request)
        if not self._in_networks(peer, self.trusted_networks):
            return peer
        forwarded = request.headers.get("X-Forwarded-For", "")
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return _normalize_ip(first)
        real = request.headers.get("X-Real-IP", "")
        return _normalize_ip(real) if real.strip() else peer

    @staticmethod
    def _in_networks(ip_text: str, networks: List[Any]) -> bool:
        if not networks or not ip_text:
            return False
        try:
            address = ip_address(ip_text)
        except ValueError:
            return False
        return any(address in network for network in networks)

    @staticmethod
    def _is_loopback(ip_text: str) -> bool:
        if not ip_text:
            return False
        if ip_text in ("localhost", "::1"):
            return True
        try:
            return ip_address(ip_text).is_loopback
        except ValueError:
            return False

    # ---------------- 数据辅助 ----------------

    def _user_id(self, supplied: Any = "") -> str:
        if self.memory_qq:
            return self.memory_qq
        return _clip(supplied, 80) or self.default_user_id

    @property
    def memory_user_id(self) -> str:
        """个人记忆与好感度归属：绑定 QQ 时直接复用该账号，否则用桌面身份。"""
        return self.memory_qq or self.default_user_id

    def _nickname(self, supplied: Any = "") -> str:
        return _clip(supplied, 40) or self.default_nickname

    def _umo(self, user_id: str) -> str:
        return f"desktop:{user_id}"

    def _qq_platform(self):
        """找到 QQ（OneBot/aiocqhttp）平台实例，找不到返回 None"""
        try:
            for inst in self.plugin.context.platform_manager.get_insts():
                meta = inst.meta()
                pid = str(getattr(meta, "id", "") or "")
                name = str(getattr(meta, "name", "") or "")
                if not pid:
                    continue
                if (
                    name == "aiocqhttp"
                    or "qq" in name.lower()
                    or "qq" in pid.lower()
                    or "napcat" in pid.lower()
                ):
                    return inst
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 解析 QQ 平台失败: {exc}")
        return None

    def _qq_private_umo(self) -> str:
        """绑定 QQ 后复用该账号真实私聊会话的 umo，使演化对话与 QQ 共用一份。"""
        if not self.memory_qq:
            return ""
        inst = self._qq_platform()
        if inst is None:
            return ""
        return f"{inst.meta().id}:FriendMessage:{self.memory_qq}"

    @staticmethod
    def _bot_self_id(inst: Any) -> str:
        """尽量取到平台实例的机器人账号，取不到时用 "0"（仅用于过滤自己发的消息）"""
        for holder in (inst, getattr(inst, "bot", None), getattr(inst, "client", None)):
            if holder is None:
                continue
            value = getattr(holder, "self_id", None)
            if value:
                return str(value)
        return "0"

    def _pipeline_target(self) -> tuple:
        """返回注入事件用的 (平台实例 id, 平台显示名, 机器人账号)。

        绑定 QQ 时用真实 QQ 平台实例 id，使 umo 与 QQ 私聊完全一致；
        平台显示名固定为 suzu_desktop，避免被当作 QQ 消息做合并转发等额外装饰。
        """
        if not self.memory_qq:
            return "suzu_desktop", "suzu_desktop", "0"
        inst = self._qq_platform()
        if inst is None:
            logger.warning(
                "[Fiscok's][suzu] 未找到 QQ 平台实例，桌面聊天回退到 AstrBot 默认配置"
            )
            return "suzu_desktop", "suzu_desktop", "0"
        return str(inst.meta().id), "suzu_desktop", self._bot_self_id(inst)

    def _evolution_umo(self, user_id: str, umo: str) -> str:
        return self._qq_private_umo() or umo

    def _persona_umos(self, user_id: str) -> List[tuple]:
        """基线只用 AstrBot 默认/指定人格；绑定 QQ 时复用该账号私聊会话的 umo。"""
        return [("", self._qq_private_umo() or self._umo(user_id))]

    def _shared_umo(self) -> str:
        """桌面端与指定 QQ 用户共用的会话 umo（绑定后就是该账号真实私聊会话）。"""
        platform_id, _, _ = self._pipeline_target()
        return f"{platform_id}:FriendMessage:{self.memory_user_id}"

    @staticmethod
    def _persona_fields(persona: Any) -> Dict[str, str]:
        if isinstance(persona, dict):
            name = persona.get("name") or ""
            prompt = persona.get("prompt") or persona.get("system_prompt") or ""
        else:
            name = getattr(persona, "name", "") or ""
            prompt = getattr(persona, "prompt", "") or getattr(persona, "system_prompt", "") or ""
        return {"name": _clip(name, 40), "prompt": _clip(prompt, 4000)}

    async def _baseline_persona(self, user_id: str, umo: str) -> Dict[str, str]:
        if self.persona_id:
            try:
                persona = self.plugin.context.persona_manager.get_persona_v3_by_id(self.persona_id)
                fields = self._persona_fields(persona)
                if fields["prompt"]:
                    return fields
            except Exception as exc:
                logger.warning(f"[Fiscok's][suzu] 读取指定人格 {self.persona_id} 失败: {exc}")
        for platform_id, candidate in self._persona_umos(user_id):
            try:
                if platform_id:
                    _, persona, _, _ = await self.plugin.context.persona_manager.resolve_selected_persona(
                        umo=candidate,
                        conversation_persona_id=None,
                        platform_name=platform_id,
                        provider_settings=self.plugin.config.get("provider_settings"),
                    )
                else:
                    persona = await self.plugin.context.persona_manager.get_default_persona_v3(candidate)
                fields = self._persona_fields(persona)
                if fields["prompt"]:
                    return fields
            except Exception as exc:
                logger.warning(f"[Fiscok's][suzu] 读取 persona 失败（{candidate}）: {exc}")
        return {"name": "", "prompt": ""}

    def _personal_memories(self, user_id: str) -> List[Dict[str, Any]]:
        try:
            return list(self.plugin.data_manager.get_personal_memories(user_id) or [])
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 读取个人记忆失败: {exc}")
            return []

    def _memory_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(item.get("id", "")),
            "category": str(item.get("category", "")),
            "text": _clip(item.get("text"), 500),
            "importance": int(item.get("importance", 3) or 3),
            "createdAt": str(item.get("created_at", "")),
            "updatedAt": str(item.get("updated_at", "")),
        }

    async def _match_memories(
        self, user_id: str, query: str, limit: int = 4
    ) -> List[Dict[str, Any]]:
        """优先向量检索，Embedding 不可用时退回按重要度/时间取最近几条。"""
        memories = self._personal_memories(user_id)
        if not memories:
            return []
        cfg = self.plugin.config.get("personal_memory_config", {}) or {}
        if cfg.get("available", False) and query:
            provider_id = str(cfg.get("embedding_provider_id", "") or "")
            if resolve_embedding_provider(self.plugin.context, provider_id) is not None:
                vector = await get_text_embedding(self.plugin.context, provider_id, query)
                if vector:
                    matched = retrieve_memories(
                        memories,
                        vector,
                        top_k=limit,
                        min_similarity=float(cfg.get("min_similarity", 0.45) or 0.45),
                    )
                    if matched:
                        return matched
        memories.sort(
            key=lambda item: (
                int(item.get("importance", 3) or 3),
                str(item.get("updated_at") or item.get("created_at") or ""),
            ),
            reverse=True,
        )
        return memories[:limit]

    # ---------------- v2 协议辅助 ----------------

    def _scope_key(self, session_id: str) -> str:
        """认证身份 + 会话；没有 sessionId 的旧客户端按身份整体串行"""
        return f"{self.memory_user_id}/{session_id or 'default'}"

    def _session_lock(self, scope: str) -> asyncio.Lock:
        lock = self._session_locks.get(scope)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[scope] = lock
        return lock

    def _prune_requests(self, now: float) -> None:
        expired = [
            key
            for key, at in self._recent_requests.items()
            if now - float(at) > RECEIPT_TTL
        ]
        for key in expired:
            self._recent_requests.pop(key, None)

    def _seen_request(self, scope: str, request_id: str) -> bool:
        """首次出现返回 False 并记录；五分钟内重复出现返回 True"""
        now = time.monotonic()
        self._prune_requests(now)
        key = f"{scope}|{request_id}"
        if key in self._recent_requests:
            return True
        self._recent_requests[key] = now
        while len(self._recent_requests) > RECEIPT_MAX:
            self._recent_requests.popitem(last=False)
        return False

    def _remember_catalog(
        self, scope: str, capabilities: Dict[str, Any], session_id: str
    ) -> None:
        """按会话保存桌面端最近同步的动作目录与选择策略，供插件端展示。"""
        catalog = capabilities.get("actionCatalog")
        policy = capabilities.get("actionPolicy")
        if not (isinstance(catalog, dict) and catalog) and not (
            isinstance(policy, dict) and policy
        ):
            return
        entry: Dict[str, Any] = {
            "scope": scope,
            "sessionId": session_id,
            "at": _iso_now(),
            "policy": policy if isinstance(policy, dict) else {},
            "version": catalog.get("version") if isinstance(catalog, dict) else 0,
            "motions": catalog.get("motions", []) if isinstance(catalog, dict) else [],
            "expressions": catalog.get("expressions", [])
            if isinstance(catalog, dict)
            else [],
            "intents": catalog.get("intents", []) if isinstance(catalog, dict) else [],
            "whitelist": {
                "motions": capabilities.get("motions", []),
                "intents": capabilities.get("intents", []),
                "expressions": capabilities.get("expressions", []),
            },
        }
        self._action_catalogs[scope] = entry
        self._action_catalogs.move_to_end(scope)
        while len(self._action_catalogs) > 32:
            self._action_catalogs.popitem(last=False)

    def catalogs_view(self) -> List[Dict[str, Any]]:
        """插件 WebUI 展示用：最近同步的动作目录，最新在前。"""
        return list(reversed(self._action_catalogs.values()))

    def _prune_action_records(self, now: float) -> None:
        expired = [
            key
            for key, record in self._action_records.items()
            if now - float(record.get("at", 0)) > RECEIPT_TTL
        ]
        for key in expired:
            self._action_records.pop(key, None)

    def _remember_actions(
        self,
        scope: str,
        request_id: str,
        actions: List[Dict[str, Any]],
        sequence: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """保存本轮下发的动作/序列，供 /suzu/action-result 校验回执"""
        now = time.monotonic()
        self._prune_action_records(now)
        record: Dict[str, Any] = {
            "at": now,
            "actions": [dict(item) for item in actions],
            "reported": False,
        }
        if sequence:
            record["sequence"] = [dict(item) for item in sequence]
        self._action_records[f"{scope}|{request_id}"] = record
        while len(self._action_records) > RECEIPT_MAX:
            self._action_records.popitem(last=False)

    def _action_record(self, scope: str, request_id: str) -> Optional[Dict[str, Any]]:
        key = f"{scope}|{request_id}"
        record = self._action_records.get(key)
        if record is None:
            return None
        if time.monotonic() - float(record.get("at", 0)) > RECEIPT_TTL:
            self._action_records.pop(key, None)
            return None
        return record

    def _environment_summary(self, environment: Any) -> str:
        """把桌面环境整理成一段可注入系统提示词的简要描述"""
        if not isinstance(environment, dict):
            return ""
        parts: List[str] = []
        summary = _clip(environment.get("summary"), 300)
        if summary:
            parts.append(summary)
        window = environment.get("window")
        if isinstance(window, dict):
            app = _clip(window.get("app"), 80)
            title = _clip(window.get("title"), 120)
            if app or title:
                parts.append(f"当前窗口：{app}{(' · ' + title) if title else ''}")
        text = _clip(environment.get("text"), 400)
        if text:
            parts.append(f"窗口文字：{text}")
        return "\n".join(parts)

    def _parse_image(self, environment: Any) -> tuple:
        """返回 (base64 字符串, 警告列表)；未开启图片输入或图片不合法时返回空串"""
        warnings: List[str] = []
        if not isinstance(environment, dict):
            return "", warnings
        image = environment.get("image")
        if not isinstance(image, dict):
            return "", warnings
        if not self.vision_input:
            warnings.append("桥接已关闭图片输入，本轮忽略桌面截图")
            return "", warnings
        mime = str(image.get("mimeType") or "image/jpeg").strip().lower()
        if mime not in ("image/jpeg", "image/png"):
            warnings.append(f"不支持的图片类型 {mime}，已忽略")
            return "", warnings
        data = image.get("dataBase64")
        if not isinstance(data, str) or not data.strip():
            warnings.append("图片缺少 dataBase64，已忽略")
            return "", warnings
        data = data.strip()
        if len(data) > MAX_IMAGE_BASE64:
            warnings.append("图片超过 7MB 上限，已忽略")
            return "", warnings
        try:
            base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            warnings.append("图片 base64 不合法，已忽略")
            return "", warnings
        return data, warnings

    @staticmethod
    def _provider_supports_image(provider: Any) -> bool:
        try:
            modalities = provider.provider_config.get("modalities", None)
        except Exception:
            return False
        if modalities == []:
            # 迁移遗留的空列表按“未配置”处理，视为支持
            return True
        return isinstance(modalities, list) and "image" in modalities

    def _vision_provider_available(self) -> bool:
        """是否真的接通了支持图片的 Provider（用于 health.features.visionInput）"""
        if not self.vision_input:
            return False
        try:
            providers = list(self.plugin.context.get_all_providers() or [])
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 读取 Provider 列表失败: {exc}")
            return False
        return any(self._provider_supports_image(item) for item in providers)

    def _proactive_vision_available(self) -> bool:
        """主动路由真的会把截图交给选定的 Provider 时才声明 proactiveVisionInput"""
        if not self.vision_input:
            return False
        provider = self._proactive_provider()
        return provider is not None and self._provider_supports_image(provider)

    async def _success_response(
        self,
        *,
        request_id: str,
        scope: str,
        reply: str,
        user_id: str,
        nickname: str,
        vision_used: bool,
        warnings: List[str],
        capabilities: Dict[str, Any],
        user_text: str = "",
        clipped: Optional[Dict[str, Any]] = None,
    ) -> web.Response:
        """统一构造聊天响应：动作由规划器选择，消息支持聊天房模式（图文混排、表情包、生图）"""
        reply = _clip(reply, 12000)
        emotion = str(self.plugin.current_emotion or "")
        affinity = self.plugin.data_manager.get_user_affinity(user_id, nickname)

        # 规划器动作编排
        planner_clipped = dict(clipped or {})
        if planner_clipped.get("persona_images"):
            planner_clipped["persona_images"] = [
                Path(p).stem for p in planner_clipped["persona_images"]
            ]
        sequence: List[Dict[str, Any]] = []
        if uses_action_catalog(capabilities):
            sequence = await self._plan_chat_actions(capabilities, reply, user_text, planner_clipped)
        actions = sequence_actions(sequence) if sequence else []

        # 智能计算 DG-Lab 郊狼脉冲动作与参数
        coyote_payload = self._calculate_coyote_payload(
            user_text=user_text,
            bot_reply=reply,
            emotion=emotion,
            affinity=affinity,
        )
        coyote_action = {
            "type": "coyote",
            "channel": coyote_payload["channel"],
            "strength": coyote_payload["strength"],
            "pattern": coyote_payload["pattern"],
            "durationMs": coyote_payload["durationMs"],
        }
        if capabilities.get("coyote", {}).get("enabled"):
            actions.append(coyote_action)
            if sequence:
                sequence.insert(0, {
                    "type": "action",
                    "action": coyote_action,
                    "waitForCompletion": False,
                })

        if request_id:
            self._remember_actions(scope, request_id, actions, sequence)

        # 统一构造聊天房模式（Chat Room）的消息流 (messages) 与图片列表 (images)
        clipped = clipped or {}
        messages: List[Dict[str, Any]] = []
        images: List[Dict[str, Any]] = []
        host_ip = "127.0.0.1" if self.host in ("0.0.0.0", "127.0.0.1", "") else self.host
        base_url = f"http://{host_ip}:{self.port}"

        # 1. 文本消息气泡
        clean_reply = reply.strip()
        if clean_reply:
            messages.append({
                "type": "text",
                "text": clean_reply,
            })

        # 2. 表情包图片 (meme)
        for meme_path in (clipped.get("memes") or []):
            try:
                p = Path(meme_path)
                if p.exists():
                    url = f"/suzu/asset/meme/{p.name}"
                    img_item = {
                        "type": "image",
                        "imageType": "meme",
                        "filename": p.name,
                        "url": url,
                        "fullUrl": f"{base_url}{url}",
                        "localPath": str(p),
                        "alt": "表情包",
                    }
                    messages.append(img_item)
                    images.append(img_item)
            except Exception:
                pass

        # 3. 人设生活随拍图片 (persona)
        for img_path in (clipped.get("persona_images") or []):
            try:
                p = Path(img_path)
                if p.exists():
                    url = f"/suzu/asset/persona/{p.name}"
                    img_item = {
                        "type": "image",
                        "imageType": "persona",
                        "filename": p.name,
                        "url": url,
                        "fullUrl": f"{base_url}{url}",
                        "localPath": str(p),
                        "alt": p.stem,
                    }
                    messages.append(img_item)
                    images.append(img_item)
            except Exception:
                pass

        # 4. 实时生图 (draw)
        draw_prompts = clipped.get("draw_prompts") or []
        if draw_prompts:
            gen_cfg = self.plugin.config.get("image_gen_config", {})
            if gen_cfg.get("available", False) and str(gen_cfg.get("model") or "").strip():
                for prompt in draw_prompts[:1]:
                    try:
                        from ..api.persona_image_apis import resolve_reference_image
                        from ..api.wiro_image_apis import generate_image
                        reference = resolve_reference_image(
                            Path(self.plugin.plugin_data_path),
                            self.plugin.config.get("persona_image_config", {}),
                            gen_cfg,
                        )
                        gen_path = await generate_image(
                            gen_cfg,
                            prompt,
                            Path(self.plugin.data_manager.generated_image_root),
                            reference_image=reference,
                        )
                        if gen_path and Path(gen_path).exists():
                            p = Path(gen_path)
                            url = f"/suzu/asset/generated/{p.name}"
                            img_item = {
                                "type": "image",
                                "imageType": "generated",
                                "filename": p.name,
                                "url": url,
                                "fullUrl": f"{base_url}{url}",
                                "localPath": str(p),
                                "alt": prompt,
                            }
                            messages.append(img_item)
                            images.append(img_item)
                            logger.info(f"[Fiscok's][suzu] 桌面端实时生图成功并注入消息流: {p.name}")
                    except Exception as exc:
                        logger.warning(f"[Fiscok's][suzu] 桌面端实时生图失败: {exc}")

        # 记录机器人回复到聊天房历史
        for idx, m in enumerate(messages):
            self._record_room_message({
                "id": f"{request_id}_{idx}",
                "sender": "bot",
                "timestamp": time.time(),
                **m,
            })

        bond_stage = ""
        if hasattr(self.plugin, "emotion_service") and self.plugin.emotion_service:
            bond_stage, _ = self.plugin.emotion_service.get_bond_stage(affinity)

        body: Dict[str, Any] = {
            "ok": True,
            "protocolVersion": PROTOCOL_VERSION,
            "requestId": request_id,
            "reply": reply,             # 纯文本回复（100% 向下兼容）
            "messages": messages,       # 聊天房模式：气泡消息流（图文混排、表情包、生图）
            "images": images,           # 本轮附带图片列表
            "emotion": emotion,
            "affinity": affinity,
            "bondStage": bond_stage,
            "coyote": coyote_payload,
            "visionUsed": bool(vision_used),
            "actions": actions,
            "warnings": list(warnings),
        }
        # 存在 sequence 时它是唯一执行计划，reply/actions 仅作兼容。
        if sequence:
            body.update(sequenceVersion=1, sequence=sequence)
        return _json(body)

    async def _plan_chat_actions(
        self,
        capabilities: Dict[str, Any],
        reply: str,
        user_text: str,
        clipped: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """聊天第二阶段：只决定动作与顺序，发言固定使用主 Agent 的完整回复。"""
        if capabilities.get("features", {}).get("behaviorSequence") is not True:
            return []
        planner, prompt = self._companion_planner()
        if planner is None:
            planner = self._proactive_provider()
        if planner is None:
            logger.warning("[Fiscok's][suzu] 没有可用的行为规划 Provider，本次只返回文字")
            return []
        try:
            planned = await plan_sequence(
                planner,
                capabilities=capabilities,
                draft=reply,
                user_text=user_text,
                planner_prompt=prompt,
                proactive=False,
                hints=clipped,
            )
        except ValueError as exc:
            logger.warning(f"[Fiscok's][suzu] 聊天动作规划不可用: {exc}")
            return [{"type": "say", "text": reply}]
        except Exception as exc:
            logger.warning(
                f"[Fiscok's][suzu] 聊天动作规划失败: {type(exc).__name__}: {exc}"
            )
            return [{"type": "say", "text": reply}]
        # 草稿就是最终回复，规划器只负责动作部分，发言由服务端固定补上。
        actions = [step for step in planned if step["type"] == "action"]
        return actions + [{"type": "say", "text": reply}]

    # ---------------- 聊天房消息流与资产服务 ----------------

    def _record_room_message(self, msg: Dict[str, Any]) -> None:
        """记录一条消息到滚动历史"""
        self._room_message_history.append(msg)
        if len(self._room_message_history) > 200:
            del self._room_message_history[: len(self._room_message_history) - 200]

    async def _serve_asset(self, request: web.Request) -> web.Response:
        """为 Live2D 桌面端提供图片资产 HTTP 访问（表情包、人设图、AI 生图）"""
        kind = str(request.match_info.get("kind") or "").strip().lower()
        filename = str(request.match_info.get("filename") or "").strip()
        if ".." in filename or "/" in filename or "\\" in filename:
            raise web.HTTPForbidden()

        target_path: Optional[Path] = None
        if kind == "meme":
            target_path = Path(self.plugin.data_manager.meme_library_root) / filename
        elif kind == "persona":
            target_path = Path(self.plugin.plugin_data_path) / "persona_images" / filename
            if not target_path.exists():
                target_path = Path(self.plugin.plugin_data_path) / filename
        elif kind == "generated":
            target_path = Path(self.plugin.data_manager.generated_image_root) / filename

        if target_path and target_path.exists() and target_path.is_file():
            return web.FileResponse(target_path, headers={"Cache-Control": "public, max-age=86400"})
        raise web.HTTPNotFound()

    async def _room_messages(self, request: web.Request) -> web.Response:
        """供 Live2D 桌面端以聊天房模式获取/轮询近期消息流"""
        since = float(request.query.get("since", 0) or 0)
        limit = min(50, max(1, int(request.query.get("limit", 20) or 20)))
        items = [
            m for m in self._room_message_history
            if m.get("timestamp", 0) > since
        ][-limit:]
        return _json({"ok": True, "messages": items})

    def _calculate_coyote_payload(
        self,
        user_text: str,
        bot_reply: str,
        emotion: str = "",
        affinity: int = 0,
    ) -> Dict[str, Any]:
        """根据 QQ 消息内容、模型回复、情绪与好感度，智能计算 DG-Lab 郊狼（Coyote）脉冲参数与 customWave 自定义时间轴"""
        # 基础强度：根据好感度平滑微调（15% ~ 30%）
        base_strength = 15 + int((max(0, min(100, affinity)) / 100.0) * 15)
        pattern = "breathe"
        duration_ms = 1200
        reason = "normal_chat"

        lower_u = (user_text or "").lower()
        lower_r = (bot_reply or "").lower()

        from .coyote_waveforms import generate_preset_wave, extract_coyote_tag
        _, explicit_preset = extract_coyote_tag(bot_reply)
        custom_wave = None

        if explicit_preset:
            custom_wave = generate_preset_wave(explicit_preset, base_strength)
            reason = f"tag_{explicit_preset}"
            pattern = "wave"
        elif any(w in lower_u or w in lower_r for w in ("心跳", "心动", "心跳漏拍")):
            custom_wave = generate_preset_wave("heartbeat", base_strength)
            reason = "heartbeat_effect"
            pattern = "wave"
        elif any(w in lower_u or w in lower_r for w in ("挑逗", "试探", "调戏", "撩拨", "撩")):
            custom_wave = generate_preset_wave("tease", base_strength)
            reason = "tease_effect"
            pattern = "wave"
        elif any(w in lower_u or w in lower_r for w in ("惩罚", "电我", "电一下", "不听话", "错了", "求饶", "受罚", "警告", "咬")):
            base_strength = min(45, base_strength + 20)
            custom_wave = generate_preset_wave("punish_burst", base_strength)
            pattern = "pulse"
            duration_ms = 2000
            reason = "penalty_command"
        elif any(w in lower_u or w in lower_r for w in ("潮汐", "浪涌", "海浪", "波浪")):
            custom_wave = generate_preset_wave("tide", base_strength)
            reason = "tide_effect"
            pattern = "wave"
        elif emotion in ("生氣", "愤怒", "生气", "发怒"):
            pattern = "continuous"
            base_strength = min(40, base_strength + 15)
            duration_ms = 1800
            reason = "bot_angry"
        elif emotion in ("开心", "兴奋", "喜悦"):
            pattern = "pulse"
            duration_ms = 1000
            reason = "bot_happy"
        elif emotion in ("害羞", "脸红", "娇羞"):
            custom_wave = generate_preset_wave("tremble", base_strength)
            pattern = "wave"
            duration_ms = 1600
            reason = "bot_shy"
        elif any(w in lower_u for w in ("喜欢你", "爱你", "亲亲", "抱抱", "摸摸", "乖", "贴贴")):
            pattern = "breathe"
            base_strength = max(10, base_strength - 5)
            duration_ms = 1500
            reason = "affection"

        payload = {
            "enabled": True,
            "channel": "both",
            "strength": base_strength,      # erdi_pet 核心字段
            "intensity": base_strength,     # 兼容别名
            "pattern": pattern,             # 'breathe' | 'pulse' | 'wave' | 'continuous'
            "durationMs": duration_ms,
            "reason": reason,
        }
        if custom_wave:
            payload["customWave"] = custom_wave
            payload["durationMs"] = sum(s.get("durationMs", 100) for s in custom_wave)
        return payload

    async def _room_stream(self, request: web.Request) -> web.StreamResponse:
        """为 Live2D 桌面端提供超低延迟的 Server-Sent Events (SSE) 事件流（毫秒级同步 QQ 聊天与郊狼触发）"""
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "Access-Control-Allow-Origin": "*",
            },
        )
        await response.prepare(request)
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._sse_clients.append(queue)
        logger.info(f"[Fiscok's][suzu] 桌面端已建立 SSE 实时长连接（当前客户端数: {len(self._sse_clients)}）")
        try:
            await response.write(b"data: {\"type\": \"connected\", \"message\": \"SSE stream active\"}\n\n")
            while True:
                data = await queue.get()
                payload = f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
                await response.write(payload)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            if queue in self._sse_clients:
                self._sse_clients.remove(queue)
            logger.info(f"[Fiscok's][suzu] 桌面端 SSE 连接已关闭（剩余客户端数: {len(self._sse_clients)}）")
        return response

    def broadcast_event(self, data: Dict[str, Any]) -> None:
        """向所有连接的 SSE 客户端广播实时事件"""
        for q in list(self._sse_clients):
            try:
                q.put_nowait(data)
            except Exception:
                pass

    async def on_qq_chat_event(
        self,
        *,
        user_id: str,
        nickname: str,
        user_message: str,
        bot_reply: str,
        emotion: str = "",
        affinity: int = 0,
        bond_stage: str = "",
        memes: Optional[List[str]] = None,
        images: Optional[List[str]] = None,
    ) -> None:
        """当在真实 QQ 端完成一次对话时调用此方法：同步至桌面端事件流与郊狼脉冲"""
        now = time.time()
        coyote_info = self._calculate_coyote_payload(
            user_text=user_message,
            bot_reply=bot_reply,
            emotion=emotion,
            affinity=affinity,
        )

        event_payload = {
            "event": "qq_chat",
            "source": "qq",
            "timestamp": now,
            "userId": user_id,
            "nickname": nickname,
            "userMessage": user_message,
            "botReply": bot_reply,
            "emotion": emotion,
            "affinity": affinity,
            "bondStage": bond_stage,
            "coyote": coyote_info,
            "actions": [
                {
                    "type": "coyote",
                    "channel": coyote_info["channel"],
                    "intensity": coyote_info["intensity"],
                    "pattern": coyote_info["pattern"],
                    "durationMs": coyote_info["durationMs"],
                }
            ],
        }

        # 记录到滚动消息流
        self._record_room_message({
            "id": f"qq_u_{int(now * 1000)}",
            "source": "qq",
            "sender": "user",
            "type": "text",
            "text": user_message,
            "timestamp": now,
        })
        self._record_room_message({
            "id": f"qq_b_{int(now * 1000)}",
            "source": "qq",
            "sender": "bot",
            "type": "text",
            "text": bot_reply,
            "emotion": emotion,
            "affinity": affinity,
            "coyote": coyote_info,
            "timestamp": now,
        })

        # 广播给 SSE 客户端（桌面端 Live2D 即可在此毫秒级捕获并执行郊狼触发）
        self.broadcast_event(event_payload)
        logger.info(
            f"[Fiscok's][coyote] QQ消息已同步至桌面端事件流: "
            f"强度={coyote_info['intensity']}%, 模式={coyote_info['pattern']}, 原因={coyote_info['reason']}"
        )

    async def _coyote_trigger_api(self, request: web.Request) -> web.Response:
        """手动或外部触发郊狼脉冲事件广播"""
        payload = await _read_json(request)
        intensity = int(payload.get("intensity", 20) or 20)
        pattern = str(payload.get("pattern", "pulse") or "pulse")
        channel = str(payload.get("channel", "both") or "both")
        duration = int(payload.get("durationMs", 1000) or 1000)
        reason = str(payload.get("reason", "api_trigger") or "api_trigger")

        data = {
            "event": "coyote_trigger",
            "timestamp": time.time(),
            "coyote": {
                "enabled": True,
                "channel": channel,
                "strength": intensity,
                "intensity": intensity,
                "pattern": pattern,
                "durationMs": duration,
                "reason": reason,
            },
        }
        self.broadcast_event(data)
        return _json({"ok": True, "broadcasted": True, "coyote": data["coyote"]})

    async def _coyote_wave_api(self, request: web.Request) -> web.Response:
        """根据预设或自定义 steps 实时触发自定义波形广播"""
        payload = await _read_json(request)
        preset = str(payload.get("preset") or "").strip()
        strength = int(payload.get("strength") or payload.get("intensity") or 25)
        channel = str(payload.get("channel") or "both")
        steps = payload.get("steps")

        from .coyote_waveforms import generate_preset_wave
        if isinstance(steps, list) and steps:
            custom_wave = steps
        else:
            custom_wave = generate_preset_wave(preset or "heartbeat", strength)

        duration_ms = sum(s.get("durationMs", 100) for s in custom_wave) if custom_wave else 1500
        data = {
            "event": "coyote_trigger",
            "timestamp": time.time(),
            "coyote": {
                "enabled": True,
                "channel": channel,
                "strength": strength,
                "intensity": strength,
                "pattern": "wave",
                "durationMs": duration_ms,
                "customWave": custom_wave,
                "reason": f"wave_api_{preset or 'custom'}",
            },
        }
        self.broadcast_event(data)
        return _json({"ok": True, "broadcasted": True, "coyote": data["coyote"]})

    # ---------------- 路由 ----------------

    async def _health(self, request: web.Request) -> web.Response:
        return _json(
            {
                "ok": True,
                "bridge": "suzu",
                "plugin": BRIDGE_PLUGIN,
                "version": BRIDGE_VERSION,
                "protocolVersion": PROTOCOL_VERSION,
                "features": {
                    "visionInput": self._vision_provider_available(),
                    "proactiveVisionInput": self._proactive_vision_available(),
                    "structuredActions": True,
                    "actionReceipts": True,
                    "actionCatalog": True,
                    "proactiveEvents": True,
                    "chatRoomMessages": True,
                    "assetServer": True,
                    "sseStream": True,
                    "coyoteLinkage": True,
                },
                "time": _iso_now(),
            }
        )

    async def _bootstrap(self, request: web.Request) -> web.Response:
        self.last_bootstrap_at = _iso_now()
        user_id = self._user_id(request.query.get("user_id"))
        nickname = self._nickname(request.query.get("nickname"))
        umo = self._umo(user_id)
        baseline = await self._baseline_persona(user_id, umo)
        evolved = self.plugin.data_manager.get_evolved_persona() or {}
        affinity = self.plugin.data_manager.get_user_affinity(user_id, nickname)
        memories = self._personal_memories(user_id)
        memories.sort(
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
            reverse=True,
        )
        features = {
            "personaEvolution": bool(
                (self.plugin.config.get("persona_evolution_config", {}) or {}).get(
                    "available", False
                )
            ),
            "emotion": bool(
                (self.plugin.config.get("emotion_config", {}) or {}).get("available", False)
            ),
            "personalMemory": bool(
                (self.plugin.config.get("personal_memory_config", {}) or {}).get(
                    "available", False
                )
            ),
        }
        return _json(
            {
                "ok": True,
                "now": _iso_now(),
                "user": {
                    "id": user_id,
                    "boundQQ": self.memory_qq,
                    "nickname": nickname,
                    "affinity": affinity,
                },
                "emotion": str(self.plugin.current_emotion or ""),
                "persona": {
                    "baselineName": baseline["name"],
                    "baseline": baseline["prompt"],
                    "evolved": str(evolved.get("persona", "") or ""),
                    "evolvedAt": evolved.get("updated_at"),
                    "evolvedReason": str(evolved.get("reason", "") or ""),
                },
                "memory": {
                    "count": len(memories),
                    "items": [self._memory_item(item) for item in memories[:20]],
                },
                "features": features,
            }
        )

    async def _memory(self, request: web.Request) -> web.Response:
        user_id = self._user_id(request.query.get("user_id"))
        memories = self._personal_memories(user_id)
        memories.sort(
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
            reverse=True,
        )
        return _json(
            {
                "ok": True,
                "user": user_id,
                "count": len(memories),
                "items": [self._memory_item(item) for item in memories[:50]],
            }
        )

    async def _chat(self, request: web.Request) -> web.Response:
        payload = await _read_json(request)

        protocol = payload.get("protocolVersion")
        if protocol is not None and protocol != PROTOCOL_VERSION:
            return _error(
                f"不支持的 protocolVersion: {protocol}", 400, "PROTOCOL_ERROR"
            )

        text = _clip(payload.get("text"), MAX_TEXT)
        if not text:
            return _error("缺少 text", 400, "INVALID_INPUT")

        request_id = str(payload.get("requestId") or "").strip()
        if request_id and not _REQUEST_ID_RE.match(request_id):
            return _error(
                "requestId 必须为 8-80 位字母、数字、下划线或连字符",
                400,
                "INVALID_INPUT",
            )
        session_id = str(payload.get("sessionId") or "").strip()
        if session_id and not _SESSION_ID_RE.match(session_id):
            return _error("sessionId 格式不合法", 400, "INVALID_INPUT")

        user_id = self._user_id(payload.get("user_id"))
        nickname = self._nickname(payload.get("nickname"))
        if hasattr(self.plugin, "presence_service") and self.plugin.presence_service:
            self.plugin.presence_service.record_desktop_active(user_id)
        if hasattr(self.plugin, "nickname_service") and self.plugin.nickname_service:
            nickname = self.plugin.nickname_service.get_anchored_nickname(user_id, nickname)
        capabilities = (
            payload.get("capabilities")
            if isinstance(payload.get("capabilities"), dict)
            else {}
        )
        environment = payload.get("environment")
        environment_summary = self._environment_summary(environment)
        image_base64, warnings = self._parse_image(environment)
        # 动作目录按会话隔离保存，模型切换时同一会话被覆盖，供插件端展示。
        self._remember_catalog(
            self._scope_key(session_id),
            capabilities,
            session_id,
        )

        # 同一身份 + 会话串行；requestId 五分钟内只处理一次，重复请求直接拒绝。
        scope = self._scope_key(session_id)
        if request_id and self._seen_request(scope, request_id):
            return _error(
                "重复的 requestId，已忽略本次请求", 409, "DUPLICATE_REQUEST"
            )

        # 用户聊天优先：丢弃该会话尚未下发的主动指令
        if session_id:
            self.companion_router.drop_pending(self.memory_user_id, session_id)

        # 记录用户发出的消息到聊天房历史
        self._record_room_message({
            "id": request_id or f"u_{int(time.time() * 1000)}",
            "sender": "user",
            "type": "text",
            "text": text,
            "timestamp": time.time(),
        })

        async with self._session_lock(scope):
            if self.chat_mode == "astrbot":
                return await self._chat_via_pipeline(
                    payload,
                    text,
                    user_id,
                    nickname,
                    environment_summary,
                    image_base64,
                    warnings,
                    capabilities,
                    request_id,
                    scope,
                )
            return await self._chat_direct(
                payload,
                text,
                user_id,
                nickname,
                environment_summary,
                image_base64,
                warnings,
                capabilities,
                request_id,
                scope,
            )

    async def _chat_via_pipeline(
        self,
        payload: Dict[str, Any],
        text: str,
        user_id: str,
        nickname: str,
        environment_summary: str,
        image_base64: str,
        warnings: List[str],
        capabilities: Dict[str, Any],
        request_id: str,
        scope: str,
    ) -> web.Response:
        """把桌面消息注入 AstrBot 事件队列，由主 Agent 管线完成后收回文本。"""
        platform_id, platform_name, self_id = self._pipeline_target()
        # 清掉上一次异常中断可能残留的裁剪意图，避免污染本次动作编排
        self.plugin.take_suzu_clipped(self._shared_umo())

        try:
            reply, image_sent = await chat_via_astrbot(
                self.plugin.context,
                text=text,
                user_id=user_id,
                nickname=nickname,
                platform_id=platform_id,
                platform_name=platform_name,
                self_id=self_id,
                environment=environment_summary,
                image_base64=image_base64,
                first_timeout=PIPELINE_FIRST_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return _error("模型响应超时", 504, "TIMEOUT")
        except RuntimeError as exc:
            return _error(str(exc), 504, "TIMEOUT")
        except Exception as exc:
            logger.error(f"[Fiscok's][suzu] 桌面端管线聊天失败: {exc}", exc_info=True)
            return _error(f"聊天失败: {exc}", 502, "UPSTREAM_UNAVAILABLE")

        vision_used = image_sent and self._vision_provider_available()
        if image_sent and not vision_used:
            warnings.append("没有声明图片能力的 Provider，截图仅作为文字描述参考")

        self.last_chat_at = _iso_now()
        # 管线里的插件钩子已经记录演化对话、调度情绪分析并累计计数，这里不再重复记录。
        # 被裁掉的表情包/人设图/生图意图仍交给动作规划器编排。
        clipped = self.plugin.take_suzu_clipped(self._shared_umo())
        return await self._success_response(
            request_id=request_id,
            scope=scope,
            reply=reply,
            user_id=user_id,
            nickname=nickname,
            vision_used=vision_used,
            warnings=warnings,
            capabilities=capabilities,
            user_text=text,
            clipped=clipped,
        )

    async def _chat_direct(
        self,
        payload: Dict[str, Any],
        text: str,
        user_id: str,
        nickname: str,
        environment_summary: str,
        image_base64: str,
        warnings: List[str],
        capabilities: Dict[str, Any],
        request_id: str,
        scope: str,
    ) -> web.Response:
        """插件直连 Provider 的旧链路，仅在使用本页配置的链路时启用。"""
        # 与 QQ/桌面其它链路共用同一个会话 umo
        umo = self._shared_umo()
        vision_used = False

        try:
            baseline = await self._baseline_persona(user_id, umo)
            affinity = self.plugin.data_manager.get_user_affinity(user_id, nickname)
            system_parts: List[str] = []
            if baseline["prompt"]:
                system_parts.append(baseline["prompt"])

            emotion_cfg = self.plugin.config.get("emotion_config", {}) or {}
            if emotion_cfg.get("available", False) and self.plugin.current_emotion:
                system_parts.append(
                    format_emotion_state_injection(
                        nickname, str(self.plugin.current_emotion), affinity
                    )
                )

            persona_cfg = self.plugin.config.get("persona_evolution_config", {}) or {}
            overlay = str(self.plugin._persona_overlay or "")
            if persona_cfg.get("available", False) and overlay:
                injection = format_persona_overlay_injection(overlay)
                if injection:
                    system_parts.append(injection)

            matched = await self._match_memories(user_id, text)
            if matched:
                injection = format_personal_memory_injection(
                    nickname,
                    [
                        {
                            "category": str(item.get("category", "")),
                            "text": _clip(item.get("text"), 80),
                        }
                        for item in matched
                    ],
                )
                if injection:
                    system_parts.append(injection)

            if environment_summary:
                system_parts.append(f"<桌面环境>\n{environment_summary}\n</桌面环境>")

            # 与正常对话共用话题记忆（个人记忆已由上方 _match_memories 注入）
            knowledge = await self.plugin.knowledge_injection(
                umo,
                text,
                nickname=nickname,
                is_group=False,
                owner_id=user_id,
                include_personal=False,
            )
            if knowledge:
                system_parts.append(knowledge)

            contexts = await self.plugin.conversation_contexts(umo, limit=20)
            if not contexts:
                contexts = self._history_contexts(payload.get("history"))
            provider = resolve_provider(self.plugin.context, self.llm_provider_id)
            if provider is None:
                return _error("AstrBot 没有可用的文本 Provider", 503, "NOT_CONFIGURED")

            image_urls: List[str] = []
            if image_base64:
                if not self._provider_supports_image(provider):
                    warnings.append("当前 Provider 未声明图片能力，已忽略截图")
                else:
                    try:
                        path = await Image.fromBase64(
                            image_base64
                        ).convert_to_file_path()
                    except Exception as exc:
                        path = ""
                        warnings.append(f"图片转存失败：{exc}")
                    if path:
                        image_urls = [path]
                        vision_used = True

            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=text,
                    contexts=contexts,
                    system_prompt="\n\n".join(system_parts),
                    image_urls=image_urls or None,
                ),
                timeout=CHAT_TIMEOUT,
            )
            reply = _clip(getattr(response, "completion_text", ""), 4000)
            if not reply:
                return _error("模型没有返回内容", 502, "UPSTREAM_UNAVAILABLE")
        except asyncio.TimeoutError:
            return _error("模型响应超时", 504, "TIMEOUT")
        except Exception as exc:
            logger.error(f"[Fiscok's][suzu] 桌面端聊天失败: {exc}", exc_info=True)
            return _error(f"聊天失败: {exc}", 502, "UPSTREAM_UNAVAILABLE")

        self.last_chat_at = _iso_now()
        try:
            self._record_dialogue(umo, user_id, nickname, text, reply)
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 记录桌面对话/情绪失败: {exc}")

        # 直连链路不经过 AstrBot 管线，这里手动写回，保证与 QQ/后续对话共享上下文
        try:
            await self.plugin.append_history(umo, "user", text)
            await self.plugin.append_history(umo, "assistant", reply)
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 写回直连对话失败: {exc}")

        return await self._success_response(
            request_id=request_id,
            scope=scope,
            reply=reply,
            user_id=user_id,
            nickname=nickname,
            vision_used=vision_used,
            warnings=warnings,
            capabilities=capabilities,
            user_text=text,
        )

    async def _action_result(self, request: web.Request) -> web.Response:
        """接收桌面端的动作执行回执；只更新状态，不重新推理"""
        payload = await _read_json(request)
        if payload.get("protocolVersion") != PROTOCOL_VERSION:
            return _error(
                "动作回执仅支持 protocolVersion=2", 400, "INVALID_INPUT"
            )

        request_id = str(payload.get("requestId") or "").strip()
        if not _REQUEST_ID_RE.match(request_id):
            return _error("requestId 格式不合法", 400, "INVALID_INPUT")
        session_id = str(payload.get("sessionId") or "").strip()
        if not _SESSION_ID_RE.match(session_id):
            return _error("sessionId 格式不合法", 400, "INVALID_INPUT")
        executed_at = payload.get("executedAt")
        if (
            not isinstance(executed_at, (int, float))
            or isinstance(executed_at, bool)
        ):
            return _error("executedAt 必须为数字（Unix 毫秒）", 400, "INVALID_INPUT")
        results = payload.get("results")
        if not isinstance(results, list) or len(results) > 8:
            return _error("results 必须为最多 8 项的数组", 400, "INVALID_INPUT")

        record = self._action_record(self._scope_key(session_id), request_id)
        if record is None:
            return _error(
                "找不到对应的聊天回复（可能已过期或不属于该会话）",
                404,
                "NOT_FOUND",
            )
        actions = list(record.get("actions") or [])
        sequence = list(record.get("sequence") or [])
        # 序列模式下 index 是原始步骤下标；只允许回报 action 步骤。
        expected = (
            [step.get("type") for step in sequence]
            if sequence
            else [action.get("type") for action in actions]
        )
        normalized: List[Dict[str, Any]] = []
        for item in results:
            if not isinstance(item, dict):
                return _error("回执项必须为对象", 400, "INVALID_RECEIPT")
            index = item.get("index")
            if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                return _error("回执 index 必须为非负整数", 400, "INVALID_RECEIPT")
            action_type = str(item.get("type") or "")
            if action_type not in ("motion", "intent", "expression", "pose", "attention"):
                return _error(f"未知的动作类型 {action_type}", 400, "INVALID_RECEIPT")
            status = str(item.get("status") or "")
            if status not in ("accepted", "rejected"):
                return _error(
                    "回执 status 必须为 accepted/rejected", 400, "INVALID_RECEIPT"
                )
            if sequence:
                step = sequence[index] if index < len(sequence) else None
                if step is None or step.get("type") != "action":
                    return _error("回执 index 与序列步骤不匹配", 400, "INVALID_RECEIPT")
                if str(step.get("action", {}).get("type")) != action_type:
                    return _error("回执 type 与序列动作不匹配", 400, "INVALID_RECEIPT")
            elif index >= len(expected) or expected[index] != action_type:
                return _error(
                    "回执 index/type 与已下发的动作不匹配", 400, "INVALID_RECEIPT"
                )
            normalized.append(
                {
                    "index": index,
                    "type": action_type,
                    "status": status,
                    "reason": _clip(item.get("reason"), 200),
                }
            )

        # 序列允许"先 accepted 再带 execution 的同 ID 上报"，不能按 ID 丢弃后一次。
        execution = payload.get("execution")
        if execution is not None and sequence:
            try:
                record["execution"] = validate_execution(execution, sequence)
            except ValueError as exc:
                return _error(str(exc), 400, "INVALID_RECEIPT")

        record["reported"] = True
        record["executedAt"] = executed_at
        record["results"] = normalized
        logger.info(
            f"[Fiscok's][suzu] 收到动作回执 "
            f"(requestId={request_id}, 条数={len(normalized)}, "
            f"execution={'有' if record.get('execution') else '无'})"
        )
        return _json({"ok": True})

    # ---------------- 主动陪伴 ----------------

    async def _companion_sync(self, request: web.Request) -> web.Response:
        """桌面端定时上行事件/回执，本端按策略下发主动指令。"""
        payload = await _read_json(request)
        if not payload:
            return _error("请求体必须为 JSON 对象", 400, "INVALID_INPUT")
        identity = self.memory_user_id
        if hasattr(self.plugin, "presence_service") and self.plugin.presence_service:
            is_busy = bool((payload.get("state") or {}).get("busy", False))
            self.plugin.presence_service.record_desktop_active(identity, is_busy=is_busy)
        provider = self._proactive_provider()
        planner_provider, _ = self._companion_planner()
        nickname = self.default_nickname
        contexts = await self._conversation_contexts()
        query = next(
            (item["content"] for item in reversed(contexts) if item["role"] == "user"),
            "",
        )
        system_prompt = await self._proactive_system_prompt()
        # 与正常对话共用同一份知识库（话题记忆/个人记忆）
        knowledge = await self.plugin.knowledge_injection(
            self._shared_umo(),
            query,
            nickname=nickname,
            is_group=False,
            owner_id=identity,
        )
        if knowledge:
            system_prompt = f"{system_prompt}\n\n{knowledge}".strip()
        try:
            response = await self.companion_router.sync(
                payload,
                authenticated_identity=identity,
                provider=provider,
                system_prompt=system_prompt,
                contexts=contexts,
                image_urls=await self._companion_images(
                    payload.get("environment"), provider
                ),
                save_proactive=self._save_proactive,
                planner_provider=planner_provider,
                prompts={
                    "proactive_speech": self.prompts.get("proactive_speech"),
                    "touch_reply": self.prompts.get("touch_reply"),
                    "behavior_planner": self.prompts.get("behavior_planner"),
                },
                affinity=self.plugin.data_manager.get_user_affinity(identity, nickname),
                emotion=str(self.plugin.get_current_emotion(identity) if hasattr(self.plugin, "get_current_emotion") else (self.plugin.current_emotion or "")),
                nickname=nickname,
            )
        except ValueError as exc:
            return _error(str(exc), 400, "INVALID_INPUT")
        except Exception as exc:
            logger.error(f"[Fiscok's][suzu] 主动陪伴同步失败: {exc}", exc_info=True)
            return _error("主动陪伴同步失败", 502, "UPSTREAM_UNAVAILABLE")

        session_id = payload.get("sessionId")
        instance_id = payload.get("instanceId")
        if isinstance(session_id, str) and isinstance(instance_id, str):
            self.last_client.update(
                {"sessionId": session_id, "instanceId": instance_id}
            )
            self.last_companion_instance = {
                "sessionId": session_id,
                "instanceId": instance_id,
            }
        if isinstance(payload.get("capabilities"), dict):
            self._remember_catalog(
                f"companion/{identity}/{session_id or 'default'}"
                f"@{instance_id or '-'}",
                normalize_capabilities(payload.get("capabilities")),
                str(session_id or ""),
            )

        # 若主动陪伴下发了发言指令，记录到聊天房消息流历史
        command = response.get("command") if isinstance(response, dict) else None
        if isinstance(command, dict) and command.get("text"):
            self._record_room_message({
                "id": str(command.get("commandId") or f"pro_{int(time.time() * 1000)}"),
                "sender": "bot",
                "type": "text",
                "text": str(command["text"]),
                "timestamp": time.time(),
            })

        return _json(response)

    def _companion_planner(self) -> Tuple[Any, str]:
        """主动行为规划用的 Provider（插件配置）与提示词（插件 WebUI 提示词库）。"""
        section = self.plugin.config.get("companion_config", {}) or {}
        prompt = self.prompts.get("behavior_planner")
        provider = None
        provider_id = str(section.get("planner_provider_id") or "").strip()
        if provider_id:
            try:
                provider = resolve_provider(self.plugin.context, provider_id)
            except Exception as exc:
                logger.warning(f"[Fiscok's][suzu] 规划 Provider 解析失败: {exc}")
            if provider is None:
                logger.warning(
                    f"[Fiscok's][suzu] 规划 Provider {provider_id} 不可用，回退到主动陪伴 Provider"
                )
        return provider, prompt

    def _proactive_provider(self) -> Any:
        """主动决策复用桌面聊天 Provider；没有就不调用模型，只做轻动作。"""
        try:
            provider = resolve_provider(self.plugin.context, self.llm_provider_id)
            if provider is not None:
                return provider
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 主动陪伴 Provider 解析失败: {exc}")
        try:
            return self.plugin.context.get_using_provider(self._umo(self.memory_user_id))
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 获取默认 Provider 失败: {exc}")
            return None

    async def _companion_images(
        self, environment: Any, provider: Any
    ) -> List[str]:
        """主动模式只把通过时效/JPEG/base64 校验的截图交给支持图片的 Provider。"""
        if not self.vision_input or provider is None:
            return []
        if not self._provider_supports_image(provider):
            return []
        now_ms = int(time.time() * 1000)
        if fresh_environment(environment, now_ms) is None:
            return []
        image = environment.get("image") if isinstance(environment, dict) else None
        if not isinstance(image, dict) or str(image.get("mimeType") or "") != "image/jpeg":
            return []
        data = image.get("dataBase64")
        if not isinstance(data, str) or len(data) > MAX_IMAGE_BASE64:
            return []
        captured_at = image.get("capturedAt")
        if (
            not isinstance(captured_at, (int, float))
            or isinstance(captured_at, bool)
            or not -5000 <= now_ms - captured_at <= 60000
        ):
            return []
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return []
        if (
            len(raw) > 5 * 1024 * 1024
            or not raw.startswith(b"\xff\xd8")
            or not raw.endswith(b"\xff\xd9")
        ):
            return []
        try:
            path = await Image.fromBase64(data).convert_to_file_path()
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 主动模式截图转存失败: {exc}")
            return []
        return [path] if path else []

    async def _proactive_system_prompt(self) -> str:
        """主动话语使用与人设一致的基线与当前情绪，缓存一分钟。"""
        now = time.monotonic()
        cached_text, cached_at = self._proactive_prompt_cache
        if cached_text and now - cached_at < 60.0:
            return cached_text
        umo = self._shared_umo()
        try:
            baseline = await self._baseline_persona(self.memory_user_id, umo)
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 读取主动陪伴人设失败: {exc}")
            baseline = {"name": "", "prompt": ""}
        parts: List[str] = []
        if baseline["prompt"]:
            parts.append(baseline["prompt"])
        emotion_cfg = self.plugin.config.get("emotion_config", {}) or {}
        if emotion_cfg.get("available", False) and self.plugin.current_emotion:
            affinity = self.plugin.data_manager.get_user_affinity(
                self.memory_user_id, self.default_nickname
            )
            parts.append(
                format_emotion_state_injection(
                    self.default_nickname, str(self.plugin.current_emotion), affinity
                )
            )
        prompt = "\n\n".join(parts)
        self._proactive_prompt_cache = (prompt, now)
        return prompt

    async def _conversation_contexts(self, limit: int = 16) -> List[Dict[str, str]]:
        """读取与桌面正常聊天同一份 AstrBot 会话历史（仅文字），供主动发言参考。"""
        try:
            return await self.plugin.conversation_contexts(self._shared_umo(), limit=limit)
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 读取会话上下文失败: {exc}")
            return []

    async def _save_proactive(self, scope: str, command_id: str, text: str) -> None:
        """把已接受的主动话语写回 AstrBot 同一会话历史，按 command_id 幂等。"""
        text = _clip(text, 400)
        if not text or command_id in self._saved_proactive:
            return
        self._saved_proactive[command_id] = time.monotonic()
        while len(self._saved_proactive) > RECEIPT_MAX:
            self._saved_proactive.popitem(last=False)

        umo = self._shared_umo()
        try:
            manager = self.plugin.context.conversation_manager
            conversation_id = await manager.get_curr_conversation_id(umo)
            if not conversation_id:
                # 还没有会话时不凭空创建，避免污染一条空对话。
                return
            conversation = await manager.get_conversation(umo, conversation_id)
            if conversation is None:
                return
            history = json.loads(conversation.history) if conversation.history else []
            if not isinstance(history, list):
                history = []
            history.append(
                {"role": "assistant", "content": text, "timestamp": int(time.time())}
            )
            await manager.update_conversation(umo, conversation_id, history=history)
        except Exception as exc:
            logger.warning(f"[Fiscok's][suzu] 保存主动话语失败: {exc}")

    async def _memory_note(self, request: web.Request) -> web.Response:
        payload = await _read_json(request)
        text = _clip(payload.get("text"), 500)
        if not text:
            return _error("缺少 text")
        user_id = self._user_id(payload.get("user_id"))
        category = _clip(payload.get("category"), 40) or "profile"
        importance = max(1, min(5, int(payload.get("importance") or 3)))

        result = await self.write_note(user_id, text, category, importance)
        status = int(result.pop("status", 200))
        return _json(result, status=status)

    async def write_note(
        self, user_id: str, text: str, category: str, importance: int
    ) -> Dict[str, Any]:
        """写入个人长期记忆，桌面端与插件 WebUI 共用。"""
        cfg = self.plugin.config.get("personal_memory_config", {}) or {}
        provider_id = str(cfg.get("embedding_provider_id", "") or "")
        if resolve_embedding_provider(self.plugin.context, provider_id) is None:
            return {
                "ok": False,
                "status": 409,
                "error": "AstrBot 未配置可用的 Embedding Provider，暂时无法写入个人记忆",
            }

        try:
            vector = await get_text_embedding(self.plugin.context, provider_id, text)
            if not vector:
                return {"ok": False, "status": 502, "error": "生成词向量失败，记忆未写入"}
            memory_id = self.plugin.data_manager.add_personal_memory(
                user_id, category, text, vector, importance
            )
            if not memory_id:
                return {"ok": False, "status": 500, "error": "写入个人记忆失败"}
        except Exception as exc:
            logger.error(f"[Fiscok's][suzu] 写入个人记忆失败: {exc}", exc_info=True)
            return {"ok": False, "status": 502, "error": f"写入失败: {exc}"}

        return {"ok": True, "id": memory_id, "user": user_id}

    async def _persona_evolve(self, request: web.Request) -> web.Response:
        payload = await _read_json(request)
        user_id = self._user_id(payload.get("user_id"))
        result = await self.evolve_now(user_id, _clip(payload.get("dialogue"), 2000))
        status = int(result.pop("status", 200))
        return _json(result, status=status)

    async def evolve_now(
        self, user_id: str, dialogue: str = ""
    ) -> Dict[str, Any]:
        """手动触发一次人设演化，桌面端与插件 WebUI 共用。"""
        umo = self._evolution_umo(user_id, self._umo(user_id))
        cfg = self.plugin.config.get("persona_evolution_config", {}) or {}
        if not cfg.get("available", False):
            return {
                "ok": False,
                "status": 409,
                "error": "人设演化未开启（persona_evolution_config.available）",
            }

        if not dialogue:
            dialogue = "\n".join(self.plugin._persona_recent.get(umo, []))
        if not dialogue:
            return {"ok": False, "status": 409, "error": "还没有可用于演化的对话"}

        if self._evolve_lock.locked():
            return {"ok": False, "status": 409, "error": "正在演化中，请稍候"}
        async with self._evolve_lock:
            current = str(self.plugin._persona_overlay or "")
            try:
                result = await evolve_persona(
                    self.plugin.context,
                    provider_id=str(cfg.get("llm_provider_id", "") or ""),
                    current_persona=current,
                    dialogue=dialogue,
                    max_chars=int(cfg.get("max_chars", 200) or 200),
                    timeout=30.0,
                    compress_prompt=self.prompts.get("persona_compress"),
                )
            except Exception as exc:
                logger.error(f"[Fiscok's][suzu] 手动人设演化失败: {exc}", exc_info=True)
                return {"ok": False, "status": 502, "error": f"演化失败: {exc}"}
            if not result:
                return {"ok": False, "status": 502, "error": "演化模型没有返回有效结果"}

            persona = str(result.get("persona", "") or "").strip()
            reason = str(result.get("reason", "") or "").strip()
            changed = bool(result.get("changed", False)) and persona != current
            if changed and persona:
                if not self.plugin.data_manager.save_evolved_persona(persona, reason):
                    return {"ok": False, "status": 500, "error": "保存演化人设失败"}
                self.plugin._persona_overlay = persona

        saved = self.plugin.data_manager.get_evolved_persona() or {}
        return {
            "ok": True,
            "changed": changed,
            "persona": str(saved.get("persona", "") or current),
            "reason": str(saved.get("reason", "") or ""),
            "updatedAt": saved.get("updated_at"),
        }

    # ---------------- 对话辅助 ----------------

    def _history_contexts(self, history: Any) -> List[Dict[str, str]]:
        contexts: List[Dict[str, str]] = []
        if not isinstance(history, list):
            return contexts
        for item in history[-MAX_HISTORY:]:
            if not isinstance(item, dict):
                continue
            text = _clip(item.get("text"), 800)
            if not text:
                continue
            role = "assistant" if item.get("role") in ("pet", "assistant", "bot") else "user"
            contexts.append({"role": role, "content": text})
        return contexts

    def _record_dialogue(
        self, umo: str, user_id: str, nickname: str, user_text: str, reply: str
    ) -> None:
        """桌面端复用插件演化方案：绑定 QQ 时与该账号共用同一份演化对话与结果。"""
        persona_cfg = self.plugin.config.get("persona_evolution_config", {}) or {}
        if persona_cfg.get("available", False):
            evo_umo = self._evolution_umo(user_id, umo)
            self.plugin._append_persona_line(evo_umo, nickname, user_text, persona_cfg)
            self.plugin._append_persona_line(evo_umo, "我", reply, persona_cfg)
            every = int(persona_cfg.get("evolve_every_messages", 10) or 0)
            if every > 0:
                self.plugin._persona_reply_count += 1
                if (
                    self.plugin._persona_reply_count >= every
                    and not self.plugin._persona_evolve_pending
                ):
                    self.plugin._persona_reply_count = 0
                    self.plugin._persona_evolve_pending = True
                    dialogue = "\n".join(self.plugin._persona_recent.get(evo_umo, []))
                    if dialogue:
                        self.plugin._spawn_background(
                            self.plugin._run_persona_evolution(dialogue, persona_cfg)
                        )

        emotion_cfg = self.plugin.config.get("emotion_config", {}) or {}
        if emotion_cfg.get("available", False):
            self.plugin._schedule_emotion_analysis(
                user_id, nickname, user_text, emotion_cfg
            )
