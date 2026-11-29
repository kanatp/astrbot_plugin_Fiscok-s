'''
Wiro AI 生图（通过 AstrBot 已连接的 Wiro MCP 服务）。

调用链：
1. 从 LLM 工具管理器中找到 MCP 工具 run_model / wait_for_task
2. 若启用了参考图：先用 Wiro REST 的 /File/Upload 上传本地人设图拿到公网 URL
3. run_model(wait=true) 提交生成，未完成则用 wait_for_task 续等（不会重复计费）
4. 从结果的 outputs 中取出图片 URL，下载后落盘到本地缓存

参考图参数名因模型而异（如 inputImage / inputImageUrl），用 reference_param 配置。
'''
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import aiohttp

from astrbot.api import logger

_CACHE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}

_CONTENT_TYPE_SUFFIX = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/webp': '.webp',
    'image/gif': '.gif',
}

_SUFFIX_MIME = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
}

# 单次 MCP 工具调用的等待窗口（秒）
_WAIT_WINDOW = 45

# 已上传参考图缓存：绝对路径 -> (mtime, wiro url)
_UPLOAD_CACHE: Dict[str, tuple] = {}


def _find_mcp_tool(context: Any, name: str, server: str = "") -> Any:
    """在已注册工具里找指定 MCP 工具，可按 MCP 服务名过滤。"""
    try:
        tool_mgr = context.get_llm_tool_manager()
    except Exception:
        return None
    server = str(server or '').strip()
    for tool in reversed(getattr(tool_mgr, 'func_list', []) or []):
        if getattr(tool, 'name', '') != name:
            continue
        mcp_server = getattr(tool, 'mcp_server_name', None)
        if not mcp_server:
            continue
        if server and mcp_server != server:
            continue
        return tool
    return None


async def _call_tool(tool: Any, timeout: float, **kwargs: Any) -> Any:
    """调用 MCP 工具；MCPTool 只读取 context.tool_call_timeout。"""
    ctx = SimpleNamespace(tool_call_timeout=int(max(1, timeout)))
    return await tool.call(ctx, **kwargs)


def _structured(result: Any) -> Dict[str, Any]:
    """从 CallToolResult 里取出结构化结果，必要时解析文本内容。"""
    data = getattr(result, 'structuredContent', None)
    if not isinstance(data, dict):
        data = getattr(result, 'structured_content', None)
    if isinstance(data, dict):
        return data
    text = _text_of(result)
    if not text:
        return {}
    # 文本里可能是直接 JSON，也可能是 ```json ... ``` 代码块
    candidates = [text.strip()]
    candidates.extend(
        match.group(1).strip()
        for match in re.finditer(r'```(?:json)?\s*(.*?)```', text, re.S)
    )
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except Exception:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _text_of(result: Any) -> str:
    parts: List[str] = []
    for item in getattr(result, 'content', []) or []:
        text = getattr(item, 'text', None)
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def _urls_from_text(text: str) -> List[str]:
    urls: List[str] = []
    for match in re.finditer(r'https?://[^\s"\'<>\\)]+', text or ''):
        url = match.group(0).rstrip('.,;)')
        suffix = Path(url.split('?')[0]).suffix.lower()
        if suffix in _CACHE_SUFFIXES:
            urls.append(url)
    return urls


def _task_state(data: Dict[str, Any]) -> str:
    state = str(data.get('state') or '').strip().lower()
    if state:
        return state
    task = data.get('task') if isinstance(data.get('task'), dict) else {}
    return str(task.get('status') or data.get('status') or '').strip().lower()


def _task_id(data: Dict[str, Any]) -> tuple[str, str]:
    """返回 (tasktoken, taskid)。"""
    task = data.get('task') if isinstance(data.get('task'), dict) else {}
    token = str(
        data.get('tasktoken') or task.get('token') or task.get('tasktoken') or ''
    ).strip()
    task_id = str(
        data.get('taskid') or task.get('id') or task.get('taskid') or ''
    ).strip()
    return token, task_id


def _task_id_from_text(text: str) -> tuple[str, str]:
    """兼容没有 structuredContent 的旧版 mcp SDK：从文本里抠 tasktoken/taskid。"""
    def _grab(key: str) -> str:
        match = re.search(
            rf'{key}\s*["\']?\s*[:：=]\s*["\']?([A-Za-z0-9_\-\.]+)', text or '', re.I
        )
        return match.group(1) if match else ''

    return _grab('tasktoken'), _grab('taskid')


def _is_finished(data: Dict[str, Any]) -> bool:
    if _task_state(data) in {'completed', 'failed', 'cancelled', 'canceled'}:
        return True
    task = data.get('task') if isinstance(data.get('task'), dict) else {}
    pexit = data.get('pexit')
    if pexit is None:
        pexit = task.get('pexit')
    return pexit is not None and str(pexit).strip() != ''


def _is_success(data: Dict[str, Any]) -> bool:
    if _task_state(data) in {'failed', 'cancelled', 'canceled'}:
        return False
    task = data.get('task') if isinstance(data.get('task'), dict) else {}
    pexit = data.get('pexit')
    if pexit is None:
        pexit = task.get('pexit')
    if pexit is None or str(pexit).strip() == '':
        return True
    return str(pexit).strip() == '0'


def _collect_image_urls(node: Any, found: List[str]) -> None:
    """递归收集结果里的图片 URL。"""
    if isinstance(node, str):
        if node.startswith('http'):
            suffix = Path(node.split('?')[0]).suffix.lower()
            if suffix in _CACHE_SUFFIXES:
                found.append(node)
        return
    if isinstance(node, dict):
        content_type = str(
            node.get('contenttype') or node.get('contentType') or node.get('mime') or ''
        ).lower()
        declared_image = content_type.startswith('image')
        for key, value in node.items():
            if isinstance(value, str) and value.startswith('http'):
                suffix = Path(value.split('?')[0]).suffix.lower()
                if (
                    declared_image
                    or suffix in _CACHE_SUFFIXES
                    or key in {'url', 'outputUrl', 'imageUrl', 'thumbnailUrl'}
                ):
                    found.append(value)
            else:
                _collect_image_urls(value, found)
    elif isinstance(node, list):
        for item in node:
            _collect_image_urls(item, found)


def _suffix_from_content_type(value: Any) -> str:
    return _CONTENT_TYPE_SUFFIX.get(str(value or '').split(';')[0].strip().lower(), '')


def _suffix_from_url(url: str) -> str:
    suffix = Path(str(url).split('?')[0]).suffix.lower()
    return suffix if suffix in _CACHE_SUFFIXES else ''


def _cleanup_cache(save_dir: Path, keep: int) -> None:
    if keep <= 0:
        return
    try:
        files = sorted(
            (
                path for path in save_dir.iterdir()
                if path.is_file() and path.suffix.lower() in _CACHE_SUFFIXES
            ),
            key=lambda path: path.stat().st_mtime,
        )
    except OSError:
        return
    for path in files[:-keep]:
        try:
            path.unlink()
        except OSError:
            pass


def _save_image_bytes(save_dir: Path, raw: bytes, suffix: str, keep: int) -> Optional[Path]:
    if not raw:
        logger.warning("[Fiscok's][image] 生成结果为空，跳过保存")
        return None
    save_dir.mkdir(parents=True, exist_ok=True)
    path = save_dir / (
        f"gen_{datetime.now():%Y%m%d_%H%M%S}_{int(time.time() * 1000) % 1000:03d}"
        f"{suffix or '.png'}"
    )
    path.write_bytes(raw)
    _cleanup_cache(save_dir, keep)
    logger.info(f"[Fiscok's][image] 生图完成: {path}")
    return path


def _build_params(config: Dict[str, Any], prompt: str) -> Dict[str, Any]:
    """prompt 作为基础参数，params 里配置的额外参数（JSON）覆盖其上。"""
    params: Dict[str, Any] = {'prompt': prompt}
    raw = str(config.get('params') or '').strip()
    if not raw:
        return params
    try:
        extra = json.loads(raw)
    except Exception as e:
        logger.warning(f"[Fiscok's][image] 生图 params 不是合法 JSON，已忽略: {e}")
        return params
    if not isinstance(extra, dict):
        logger.warning("[Fiscok's][image] 生图 params 必须是 JSON 对象，已忽略")
        return params
    for key, value in extra.items():
        if isinstance(value, str):
            params[key] = value.replace('{prompt}', prompt)
        else:
            params[key] = value
    return params


async def _download_image(session: aiohttp.ClientSession, url: str) -> Optional[tuple]:
    try:
        async with session.get(url) as response:
            if response.status != 200:
                logger.warning(
                    f"[Fiscok's][image] 下载生成图片失败 {response.status}: {url}"
                )
                return None
            raw = await response.read()
            suffix = (
                _suffix_from_content_type(response.headers.get('Content-Type'))
                or _suffix_from_url(url)
                or '.png'
            )
            return raw, suffix
    except Exception as e:
        logger.warning(f"[Fiscok's][image] 下载生成图片出错: {e}")
        return None


def _auth_headers(config: Dict[str, Any]) -> Dict[str, str]:
    """Wiro REST 鉴权：API Key Only 用 x-api-key，签名项目额外带 nonce/signature。"""
    key = str(config.get('wiro_api_key') or '').strip()
    if not key:
        return {}
    secret = str(config.get('wiro_api_secret') or '').strip()
    mode = str(config.get('wiro_auth_mode') or 'key').strip().lower()
    headers = {'x-api-key': key}
    if mode == 'signature':
        if not secret:
            logger.warning(
                "[Fiscok's][image] 鉴权方式为 signature 但未配置 wiro_api_secret，上传可能失败"
            )
            return headers
        nonce = str(int(time.time()))
        signature = hmac.new(
            key.encode('utf-8'),
            f"{secret}{nonce}".encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()
        headers['x-nonce'] = nonce
        headers['x-signature'] = signature
    return headers


async def _upload_reference(config: Dict[str, Any], path: Path) -> str:
    """把人设图上传到 Wiro 文件系统，返回公网 URL；失败返回空字符串。"""
    headers = _auth_headers(config)
    if not headers:
        logger.warning(
            "[Fiscok's][image] 未配置 wiro_api_key，无法上传人设参考图，本轮按纯文生图处理"
        )
        return ""
    try:
        stat = path.stat()
        raw = path.read_bytes()
    except OSError as e:
        logger.warning(f"[Fiscok's][image] 读取人设参考图失败: {e}")
        return ""

    cache_key = str(path.resolve())
    cached = _UPLOAD_CACHE.get(cache_key)
    if cached and cached[0] == stat.st_mtime:
        return cached[1]

    api_base = str(config.get('api_base') or 'https://api.wiro.ai/v1').strip().rstrip('/')
    mime = _SUFFIX_MIME.get(path.suffix.lower(), 'image/png')
    form = aiohttp.FormData()
    form.add_field('file', raw, filename=path.name, content_type=mime)
    try:
        timeout = aiohttp.ClientTimeout(total=120)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.post(
                f"{api_base}/File/Upload", data=form, headers=headers
            ) as response:
                body = await response.text()
                if response.status != 200:
                    logger.warning(
                        f"[Fiscok's][image] 上传人设参考图失败 {response.status}: {body[:200]}"
                    )
                    return ""
        data = json.loads(body)
    except Exception as e:
        logger.warning(f"[Fiscok's][image] 上传人设参考图出错: {e}")
        return ""

    if not data.get('result'):
        logger.warning(
            f"[Fiscok's][image] 上传人设参考图被拒绝: {json.dumps(data, ensure_ascii=False)[:200]}"
        )
        return ""
    items = data.get('list') or []
    url = ""
    if items and isinstance(items[0], dict):
        url = str(items[0].get('url') or '').strip()
    if not url:
        logger.warning("[Fiscok's][image] 上传结果里没有文件 URL")
        return ""

    _UPLOAD_CACHE[cache_key] = (stat.st_mtime, url)
    logger.info(f"[Fiscok's][image] 人设参考图已上传: {path.name} -> {url}")
    return url


async def generate_image(
    context: Any,
    config: Dict[str, Any],
    prompt: str,
    save_dir: Path,
    reference_image: Optional[Path] = None,
) -> Optional[Path]:
    """
    通过 Wiro MCP 生图并保存到本地，成功返回图片路径。

    配置项：model / mcp_server_name / params / prompt_prefix /
            wait_timeout / keep_images / reference_enabled /
            reference_param / api_base / wiro_api_key / wiro_api_secret /
            wiro_auth_mode
    """
    model = str(config.get('model') or '').strip()
    prompt = str(prompt or '').strip()
    if not model or not prompt:
        logger.warning("[Fiscok's][image] 生图配置不完整（model/画面描述为空），跳过")
        return None

    prefix = str(config.get('prompt_prefix') or '').strip()
    if prefix:
        prompt = f"{prefix}，{prompt}"

    server = str(config.get('mcp_server_name') or '').strip()
    run_tool = _find_mcp_tool(context, 'run_model', server)
    if run_tool is None:
        logger.warning(
            "[Fiscok's][image] 未找到 Wiro MCP 工具 run_model，"
            "请确认已在 AstrBot 中连接 Wiro MCP 并启用"
        )
        return None

    total_timeout = float(config.get('wait_timeout', 120) or 120)
    total_timeout = max(10.0, min(3600.0, total_timeout))
    deadline = time.monotonic() + total_timeout

    params = _build_params(config, prompt)
    if reference_image is not None and config.get('reference_enabled', True):
        param_name = str(config.get('reference_param') or 'inputImage').strip() or 'inputImage'
        if param_name in params:
            logger.info(
                f"[Fiscok's][image] params 已包含 {param_name}，跳过人设参考图上传"
            )
        else:
            ref_url = await _upload_reference(config, reference_image)
            if ref_url:
                params[param_name] = ref_url
    logger.info(f"[Fiscok's][image] 通过 Wiro MCP 生图: model={model}")
    try:
        result = await _call_tool(
            run_tool,
            _WAIT_WINDOW + 30,
            model=model,
            params=params,
            wait=True,
            timeout_seconds=_WAIT_WINDOW,
        )
    except Exception as e:
        logger.error(f"[Fiscok's][image] Wiro run_model 调用失败: {e}", exc_info=True)
        return None

    if getattr(result, 'isError', False):
        logger.warning(f"[Fiscok's][image] Wiro 返回错误: {_structured(result)}")
        return None

    data = _structured(result)
    wait_tool = _find_mcp_tool(context, 'wait_for_task', server)

    while not _is_finished(data) and time.monotonic() < deadline and wait_tool is not None:
        token, task_id = _task_id(data)
        if not token and not task_id:
            # 旧版 mcp SDK 没有 structuredContent，从文本里取任务标识
            token, task_id = _task_id_from_text(_text_of(result))
        if not token and not task_id:
            break
        remaining = max(1, int(deadline - time.monotonic()))
        kwargs: Dict[str, Any] = {'timeout_seconds': min(_WAIT_WINDOW, remaining)}
        if token:
            kwargs['tasktoken'] = token
        else:
            kwargs['taskid'] = task_id
        logger.info(f"[Fiscok's][image] 生成中，继续等待: {token or task_id}")
        try:
            result = await _call_tool(wait_tool, _WAIT_WINDOW + 30, **kwargs)
        except Exception as e:
            logger.warning(f"[Fiscok's][image] Wiro wait_for_task 调用失败: {e}")
            return None
        if getattr(result, 'isError', False):
            logger.warning(f"[Fiscok's][image] Wiro 返回错误: {_structured(result)}")
            return None
        data = _structured(result)

    urls: List[str] = []
    _collect_image_urls(data, urls)
    if not urls:
        # 兼容只返回文本、没有 structuredContent 的客户端
        urls = _urls_from_text(_text_of(result))
    if not urls:
        if not _is_finished(data):
            logger.warning(
                f"[Fiscok's][image] 生图在 {total_timeout:.0f}s 内未完成，已放弃本轮（任务仍在 Wiro 继续）"
            )
        else:
            logger.warning(
                f"[Fiscok's][image] Wiro 未返回图片: {json.dumps(data, ensure_ascii=False)[:300]}"
            )
        return None
    if _is_finished(data) and not _is_success(data):
        logger.warning(f"[Fiscok's][image] Wiro 生图失败: {json.dumps(data, ensure_ascii=False)[:300]}")
        return None

    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        for url in dict.fromkeys(urls):
            downloaded = await _download_image(session, url)
            if not downloaded:
                continue
            raw, suffix = downloaded
            return _save_image_bytes(
                save_dir, raw, suffix, int(config.get('keep_images', 50) or 0)
            )
    logger.warning("[Fiscok's][image] 所有生成图片均下载失败")
    return None
