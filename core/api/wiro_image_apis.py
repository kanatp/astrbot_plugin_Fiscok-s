'''
Wiro AI 生图（直连 Wiro REST）。

调用链：
1. POST /Run/{owner}/{model}；有参考图时改用 multipart，本地图片文件直接随请求发送
   （fileinput 需同时带空的 {param}Url，combinefileinput 直接把文件放在 {param} 字段），
   无需先上传拿 URL
2. 每 2 秒轮询 POST /Task/Detail（taskid）直到任务结束
3. 从 tasklist[0].outputs 中取图片 URL，下载后落盘到本地缓存

参考图参数名因模型而异（如 inputImage / inputImageUrl），
用 reference_param + reference_param_type 配置。
'''
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from datetime import datetime
from pathlib import Path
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

# Wiro 任务终态（task_error 不是终态，需继续等待）
_TERMINAL_STATES = {'task_postprocess_end', 'task_cancel', 'task_canceled'}

# 部分生图模型对「少女」等词敏感，容易在结果里被夹掉，发送前统一换成中性表述
_PROMPT_REPLACEMENTS = (
    ('少女', '年轻女性'),
)


def _sanitize_prompt(prompt: str) -> str:
    for source, target in _PROMPT_REPLACEMENTS:
        prompt = prompt.replace(source, target)
    return prompt



def _task_state(task: Dict[str, Any]) -> str:
    return str(task.get('status') or '').strip().lower()


def _is_finished(task: Dict[str, Any]) -> bool:
    return _task_state(task) in _TERMINAL_STATES


def _is_success(task: Dict[str, Any]) -> bool:
    return str(task.get('pexit') or '').strip() == '0'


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
                "[Fiscok's][image] 鉴权方式为 signature 但未配置 wiro_api_secret，请求可能失败"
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


def _form_value(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


async def _generate_via_rest(
    config: Dict[str, Any],
    model: str,
    params: Dict[str, Any],
    save_dir: Path,
    reference_image: Optional[Path],
    deadline: float,
    total_timeout: float,
) -> Optional[Path]:
    """
    直连 Wiro REST：POST /Run/{owner}/{model}，参考图以 multipart 文件直接随请求发送
    （fileinput 需同时带空的 {param}Url；combinefileinput 直接放 {param}）。
    之后轮询 POST /Task/Detail 取 outputs。
    """
    base = str(config.get('api_base') or 'https://api.wiro.ai/v1').strip().rstrip('/')
    headers = _auth_headers(config)
    if not headers:
        logger.warning("[Fiscok's][image] 未配置 wiro_api_key，跳过生图")
        return None

    data: Dict[str, Any] = dict(params)
    param_name = str(config.get('reference_param') or 'inputImage').strip() or 'inputImage'
    param_type = str(config.get('reference_param_type') or 'combinefileinput').strip().lower()

    raw_image: Optional[bytes] = None
    if (
        reference_image is not None
        and config.get('reference_enabled', True)
        and param_name not in data
    ):
        try:
            raw_image = reference_image.read_bytes()
        except OSError as e:
            logger.warning(f"[Fiscok's][image] 读取人设参考图失败，改为纯文生图: {e}")
    logger.info(
        f"[Fiscok's][image] Wiro 生图: model={model}，"
        f"参考图={'有' if raw_image else '无'}"
    )

    timeout = aiohttp.ClientTimeout(total=90)
    try:
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            if raw_image is not None and reference_image is not None:
                form = aiohttp.FormData()
                for key, value in data.items():
                    form.add_field(key, _form_value(value))
                form.add_field(
                    param_name,
                    raw_image,
                    filename=reference_image.name,
                    content_type=_SUFFIX_MIME.get(reference_image.suffix.lower(), 'image/png'),
                )
                if param_type == 'fileinput':
                    form.add_field(f"{param_name}Url", '')
                async with session.post(
                    f"{base}/Run/{model}", data=form, headers=headers
                ) as response:
                    body = await response.text()
                    if response.status != 200:
                        logger.warning(
                            f"[Fiscok's][image] Wiro Run 返回 {response.status} "
                            f"({base}/Run/{model}): {body[:300]}"
                        )
                        return None
            else:
                async with session.post(
                    f"{base}/Run/{model}", json=data, headers=headers
                ) as response:
                    body = await response.text()
                    if response.status != 200:
                        logger.warning(
                            f"[Fiscok's][image] Wiro Run 返回 {response.status} "
                            f"({base}/Run/{model}): {body[:300]}"
                        )
                        return None

            payload = json.loads(body)
            if not payload.get('result'):
                logger.warning(
                    f"[Fiscok's][image] Wiro Run 失败: {json.dumps(payload, ensure_ascii=False)[:300]}"
                )
                return None

            task_token = str(payload.get('tasktoken') or '').strip()
            task_id = str(payload.get('taskid') or '').strip()
            tasklist = payload.get('tasklist') or []
            if not task_id and tasklist and isinstance(tasklist[0], dict):
                task_id = str(tasklist[0].get('id') or '').strip()
            if not task_token and not task_id:
                logger.warning(
                    f"[Fiscok's][image] Wiro Run 未返回任务标识: {json.dumps(payload, ensure_ascii=False)[:200]}"
                )
                return None
            logger.info(f"[Fiscok's][image] Wiro 任务已提交: {task_id or task_token}")

            query = {'tasktoken': task_token} if task_token else {'taskid': task_id}
            task: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                async with session.post(
                    f"{base}/Task/Detail", json=query, headers=headers
                ) as response:
                    detail_body = await response.text()
                    if response.status != 200:
                        logger.warning(
                            f"[Fiscok's][image] Wiro Task/Detail 返回 {response.status}: {detail_body[:200]}"
                        )
                        return None
                detail = json.loads(detail_body)
                tasks = detail.get('tasklist') or []
                if tasks and isinstance(tasks[0], dict):
                    task = tasks[0]
                if _is_finished(task):
                    break
                await asyncio.sleep(2)

            if not _is_finished(task):
                logger.warning(
                    f"[Fiscok's][image] 生图在 {total_timeout:.0f}s 内未完成，已放弃本轮（任务仍在 Wiro 继续）"
                )
                return None
            if not _is_success(task):
                logger.warning(
                    f"[Fiscok's][image] Wiro 生图失败: {json.dumps(task, ensure_ascii=False)[:300]}"
                )
                return None

            urls: List[str] = []
            # 只从 outputs 取结果；parameters 会回显输入图片（参考图）的 URL，不能扫
            _collect_image_urls(task.get('outputs') or [], urls)
            if not urls:
                logger.warning(
                    f"[Fiscok's][image] Wiro 未返回图片: {json.dumps(task, ensure_ascii=False)[:300]}"
                )
                return None
            for url in dict.fromkeys(urls):
                downloaded = await _download_image(session, url)
                if not downloaded:
                    continue
                raw, suffix = downloaded
                return _save_image_bytes(
                    save_dir, raw, suffix, int(config.get('keep_images', 50) or 0)
                )
    except Exception as e:
        logger.error(f"[Fiscok's][image] Wiro 生图失败: {e}", exc_info=True)
        return None
    logger.warning("[Fiscok's][image] 所有生成图片均下载失败")
    return None


async def generate_image(
    config: Dict[str, Any],
    prompt: str,
    save_dir: Path,
    reference_image: Optional[Path] = None,
) -> Optional[Path]:
    """
    直连 Wiro REST 生成图片并保存到本地，成功返回图片路径。

    参考图作为 multipart 文件直接随 /Run 请求发送，无需先上传。

    配置项：model / params / prompt_prefix / wait_timeout / keep_images /
            reference_enabled / reference_image / reference_param /
            reference_param_type / api_base / wiro_api_key / wiro_api_secret /
            wiro_auth_mode
    """
    model = str(config.get('model') or '').strip().strip('/')
    prompt = str(prompt or '').strip()
    if not model or not prompt:
        logger.warning("[Fiscok's][image] 生图配置不完整（model/画面描述为空），跳过")
        return None

    if '/' not in model:
        logger.warning(
            f"[Fiscok's][image] model 需为 owner/model 格式（如 "
            f"bytedance/seedream-5-5-uncensored-advanced），当前为 {model!r}，已跳过"
        )
        return None

    if not str(config.get('wiro_api_key') or '').strip():
        logger.warning("[Fiscok's][image] 未配置 wiro_api_key，无法生图")
        return None

    prefix = str(config.get('prompt_prefix') or '').strip()
    if prefix:
        prompt = f"{prefix}，{prompt}"
    prompt = _sanitize_prompt(prompt)

    total_timeout = float(config.get('wait_timeout', 120) or 120)
    total_timeout = max(10.0, min(3600.0, total_timeout))
    deadline = time.monotonic() + total_timeout

    params = _build_params(config, prompt)
    return await _generate_via_rest(
        config, model, params, save_dir, reference_image, deadline, total_timeout
    )
