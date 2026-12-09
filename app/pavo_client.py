"""
Pavo 上游异步 HTTP/SSE 客户端模块。
核心职责：
1. 构造与 Pavo Web 一致的动态请求头（X-Client-Time-Ms、随机 64 字节 base64 X-Device-Id 等）；
2. 封装会话创建（/chat/conversation）、三步媒体上传（presigned-url → PUT → inspect）与媒体列表解析（dict/外部 URL 下载上传/data:base64 解码上传）；
3. 封装生图与视频载荷构建及 SSE 流式生成执行（支持进度回调、超时与异步取消），以及账号/代理连通性测试。
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

import httpx

from app import config, db
from app.auth import parse_jwt_meta, strip_bearer

DEFAULT_TIMEOUT = httpx.Timeout(connect=30.0, read=180.0, write=60.0, pool=30.0)
CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


class PavoUpstreamError(RuntimeError):
    """Pavo 上游接口或网络异常。"""

    def __init__(
        self,
        message: str,
        status_code: int = 502,
        retryable: bool = True,
        code: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.code = code
        self.details = details


_QUEUE_FULL_KEYWORDS: tuple[str, ...] = (
    "队列已达上限",
    "等待队列",
    "队列已满",
    "当前请求较多",
    "暂时无法生成",
    "queue full",
    "queue limit",
    "rate limit",
    "too many requests",
)
_UPSTREAM_FAILURE_KEYWORDS: tuple[str, ...] = (
    *_QUEUE_FULL_KEYWORDS,
    "升级会员",
    "购买积分",
    "余额不足",
    "额度不足",
    "insufficient",
    "quota exceeded",
    "rejected",
)
_TEXT_FIELD_KEYS: tuple[str, ...] = (
    "content",
    "delta",
    "text",
    "message",
    "msg",
    "error",
    "reason",
    "detail",
    "title",
    "description",
    "tip",
    "notice",
)


def _is_queue_full_text(text: str) -> bool:
    lower = (text or "").lower()
    return any(kw in lower for kw in _QUEUE_FULL_KEYWORDS)


def _is_failure_hint_text(text: str) -> bool:
    lower = (text or "").lower()
    return any(kw in lower for kw in _UPSTREAM_FAILURE_KEYWORDS)


def _extract_text_fragments(obj: Any, depth: int = 0) -> list[str]:
    """从未知或嵌套的 SSE JSON 载荷中安全提取可读文本提示/错误片段。"""
    if depth > 5 or obj is None:
        return []
    fragments: list[str] = []
    if isinstance(obj, str):
        val = obj.strip()
        if val and val.lower() not in ("ok", "true", "false", "success", "heartbeat", "agentend", "nodestart", "nodeend"):
            fragments.append(val)
        return fragments
    if isinstance(obj, list):
        for item in obj[:20]:
            fragments.extend(_extract_text_fragments(item, depth + 1))
        return fragments
    if isinstance(obj, dict):
        for key in _TEXT_FIELD_KEYS:
            if key in obj and obj[key] is not None:
                fragments.extend(_extract_text_fragments(obj[key], depth + 1))
        for nest_key in ("data", "card", "payload", "result", "error_info"):
            if nest_key in obj and obj[nest_key] is not None:
                fragments.extend(_extract_text_fragments(obj[nest_key], depth + 1))
    # 去重保序
    seen: set[str] = set()
    unique: list[str] = []
    for f in fragments:
        if f not in seen:
            seen.add(f)
            unique.append(f)
    return unique


def build_headers(token: str = "", accept: str = "*/*", include_content_type: bool = True) -> dict[str, str]:
    """构造 Pavo 上游标准请求头，动态生成时间戳与随机设备 ID。"""
    headers: dict[str, str] = {
        "X-Platform": "1",
        "Cache-Control": "no-cache",
        "Origin": "https://app.pavo-ai.work",
        "Referer": "https://app.pavo-ai.work/",
        "X-App-Timezone": "Asia/Shanghai",
        "X-User-Language": "zh",
        "User-Agent": CHROME_USER_AGENT,
        "Accept": accept,
        "X-Client-Time-Ms": str(int(time.time() * 1000)),
        "X-Device-Id": base64.b64encode(os.urandom(64)).decode(),
    }
    if include_content_type:
        headers["Content-Type"] = "application/json"
    clean = strip_bearer(token)
    if clean:
        headers["Authorization"] = f"Bearer {clean}"
    return headers


def resolve_proxy_urls(account_proxy: str = "") -> tuple[str | None, str | None]:
    """根据全局配置与账号专属代理计算 (主请求代理, 媒体传输代理)。"""
    settings = db.get_all_settings()
    global_enabled = settings.get("proxy_enabled", "false").lower() == "true"
    global_proxy = (settings.get("proxy_url") or "").strip()
    media_enabled = settings.get("media_proxy_enabled", "false").lower() == "true"

    acct_proxy = (account_proxy or "").strip()
    if acct_proxy:
        main_proxy: str | None = acct_proxy
    elif global_enabled and global_proxy:
        main_proxy = global_proxy
    else:
        main_proxy = None

    if media_enabled:
        media_proxy: str | None = acct_proxy or global_proxy or None
    else:
        media_proxy = None

    return main_proxy, media_proxy


def _get_base_url(base_url: str | None = None) -> str:
    """获取规范化后的上游 Base URL。"""
    raw = (base_url or config.UPSTREAM_BASE_URL).strip().rstrip("/")
    return raw or "https://api.pixa-ai.work/api/v1"


def _create_client(proxy_url: str | None = None, timeout: httpx.Timeout = DEFAULT_TIMEOUT) -> httpx.AsyncClient:
    """创建配置好超时与可选代理的 httpx.AsyncClient。"""
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
    }
    if proxy_url:
        kwargs["proxy"] = proxy_url
    return httpx.AsyncClient(**kwargs)


async def create_conversation(
    token: str,
    title_text: str = "New Chat",
    proxy_url: str | None = None,
    base_url: str | None = None,
) -> str:
    """调用 POST /chat/conversation 创建会话并返回 conversation_id。"""
    url = f"{_get_base_url(base_url)}/chat/conversation"
    payload = {
        "title": json.dumps([{"type": "text", "content": (title_text or "New Chat")[:60]}], ensure_ascii=False),
        "folder_id": "",
        "kb_strict": False,
    }
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp = await client.post(
                url,
                json=payload,
                headers=build_headers(token, accept="*/*"),
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"创建会话网络异常: {exc}", status_code=502, retryable=True) from exc

    if resp.status_code in (401, 403):
        raise PavoUpstreamError(
            f"账号鉴权失败 (HTTP {resp.status_code}): {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=False,
        )
    if resp.status_code >= 400:
        raise PavoUpstreamError(
            f"创建会话 HTTP 错误 {resp.status_code}: {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=resp.status_code >= 500 or resp.status_code == 429,
        )

    try:
        body = resp.json()
    except ValueError as exc:
        raise PavoUpstreamError(f"创建会话返回非 JSON 响应: {resp.text[:200]}", status_code=502, retryable=True) from exc

    if body.get("code") != "000000":
        code = str(body.get("code") or "")
        msg = body.get("msg") or body.get("message") or str(body)
        is_auth = resp.status_code in (401, 403) or "auth" in msg.lower() or "token" in msg.lower()
        raise PavoUpstreamError(
            f"创建会话失败: {msg}",
            status_code=401 if is_auth else 502,
            retryable=not is_auth,
            code=code,
        )

    conv_id = (body.get("data") or {}).get("conversation_id")
    if not conv_id:
        raise PavoUpstreamError(f"创建会话响应缺少 conversation_id: {body}", status_code=502, retryable=True)
    return str(conv_id)


async def upload_media_bytes(
    token: str,
    data: bytes,
    filename: str,
    content_type: str | None = None,
    proxy_url: str | None = None,
    media_proxy_url: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """执行 Pavo 三步上传（presigned-url → PUT → inspect），返回 {url, meta_data}。"""
    if not data:
        raise PavoUpstreamError("上传文件内容为空", status_code=400, retryable=False)

    safe_name = os.path.basename(filename or "upload.bin") or "upload.bin"
    mime = content_type
    if not mime:
        guessed, _ = mimetypes.guess_type(safe_name)
        if guessed:
            mime = guessed
        elif safe_name.lower().endswith(".mp3"):
            mime = "audio/mpeg"
        else:
            mime = "application/octet-stream"

    api_base = _get_base_url(base_url)

    # 1. 获取预签名上传地址
    presign_payload = {
        "purpose": "chat_attachment",
        "content_type": mime,
        "filename": safe_name,
    }
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp1 = await client.post(
                f"{api_base}/file/presigned-url",
                json=presign_payload,
                headers=build_headers(token, accept="application/json"),
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"获取预签名地址失败: {exc}", status_code=502, retryable=True) from exc

    if resp1.status_code in (401, 403):
        raise PavoUpstreamError(f"上传鉴权失败 (HTTP {resp1.status_code})", status_code=resp1.status_code, retryable=False)
    if resp1.status_code >= 400:
        raise PavoUpstreamError(
            f"获取预签名地址 HTTP 错误 {resp1.status_code}: {resp1.text[:300]}",
            status_code=resp1.status_code,
            retryable=True,
        )

    res1 = resp1.json()
    if res1.get("code") != "000000":
        raise PavoUpstreamError(f"获取 presigned-url 失败: {res1}", status_code=502, retryable=True)

    info = res1.get("data") or {}
    upload_url = info["upload_url"]
    public_url = info["public_url"]
    required_headers = info.get("required_headers") or {"Content-Type": mime}
    method = str(info.get("method") or "PUT").upper()
    meta_data = info.get("meta_data") or {
        "original_filename": safe_name,
        "content_type": mime,
        "purpose": "chat_attachment",
    }

    # 2. 直传二进制文件到 COS / 对象存储
    try:
        async with _create_client(proxy_url=media_proxy_url) as media_client:
            resp2 = await media_client.request(
                method,
                upload_url,
                content=data,
                headers=required_headers,
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"媒体文件 PUT 上传失败: {exc}", status_code=502, retryable=True) from exc

    if resp2.status_code not in (200, 201, 204):
        raise PavoUpstreamError(
            f"COS 上传失败: HTTP {resp2.status_code} {resp2.text[:200]}",
            status_code=resp2.status_code,
            retryable=True,
        )

    # 3. 校验已上传文件
    inspect_payload = {
        "content_type": mime,
        "url": public_url,
    }
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp3 = await client.post(
                f"{api_base}/file/inspect",
                json=inspect_payload,
                headers=build_headers(token, accept="application/json"),
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"文件 inspect 校验网络异常: {exc}", status_code=502, retryable=True) from exc

    if resp3.status_code >= 400:
        raise PavoUpstreamError(
            f"文件 inspect 校验 HTTP 错误 {resp3.status_code}: {resp3.text[:300]}",
            status_code=resp3.status_code,
            retryable=True,
        )

    res3 = resp3.json()
    if res3.get("code") != "000000":
        raise PavoUpstreamError(f"文件 inspect 校验失败: {res3}", status_code=502, retryable=True)

    return {"url": public_url, "meta_data": meta_data}


def _decode_data_uri(data_uri: str, default_mime: str, prefix: str, idx: int) -> tuple[bytes, str, str]:
    """解析 data:<mime>;base64,<payload> 字符串为 (bytes, filename, mime)。"""
    header, _, b64_part = data_uri.partition(",")
    if not b64_part:
        raise PavoUpstreamError(f"第 {idx + 1} 项 data URI 格式无效", status_code=400, retryable=False)
    mime = default_mime
    if ";" in header:
        raw_mime = header[5:].split(";", 1)[0].strip()
        if raw_mime:
            mime = raw_mime
    try:
        raw_bytes = base64.b64decode(b64_part, validate=False)
    except Exception as exc:
        raise PavoUpstreamError(f"第 {idx + 1} 项 base64 解码失败: {exc}", status_code=400, retryable=False) from exc

    ext = mimetypes.guess_extension(mime) or (".mp3" if mime.startswith("audio/") else ".jpg")
    if ext == ".jpe":
        ext = ".jpg"
    filename = f"{prefix}_{idx}{ext}"
    return raw_bytes, filename, mime


async def _download_external_media(
    url: str,
    default_mime: str,
    prefix: str,
    idx: int,
    media_proxy_url: str | None = None,
) -> tuple[bytes, str, str]:
    """下载外部 HTTP(S) 媒体资源并返回 (bytes, filename, mime)。"""
    try:
        async with _create_client(proxy_url=media_proxy_url) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"下载外部媒体失败 ({url}): {exc}", status_code=400, retryable=True) from exc

    if resp.status_code >= 400:
        raise PavoUpstreamError(
            f"下载外部媒体 HTTP {resp.status_code} ({url})",
            status_code=400,
            retryable=resp.status_code >= 500,
        )

    parsed = urlparse(url)
    base_name = os.path.basename(parsed.path)
    content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip()
    if not content_type or content_type == "application/octet-stream":
        guessed, _ = mimetypes.guess_type(base_name)
        content_type = guessed or default_mime
    if not base_name or "." not in base_name:
        ext = mimetypes.guess_extension(content_type) or (".mp3" if content_type.startswith("audio/") else ".jpg")
        if ext == ".jpe":
            ext = ".jpg"
        base_name = f"{prefix}_{idx}{ext}"

    return resp.content, base_name, content_type


async def resolve_media_list(
    token: str,
    items: list[str | dict[str, Any]] | None,
    default_mime: str = "image/jpeg",
    prefix: str = "media",
    proxy_url: str | None = None,
    media_proxy_url: str | None = None,
    base_url: str | None = None,
) -> list[dict[str, Any]]:
    """统一解析媒体列表：支持完整 dict、data:base64 解码上传、外部 URL 下载并上传。"""
    if not items:
        return []

    resolved: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if isinstance(item, dict):
            if not item.get("url"):
                raise PavoUpstreamError(f"第 {idx + 1} 项媒体对象缺少 url 字段", status_code=400, retryable=False)
            meta = item.get("meta_data") or {"original_filename": f"{prefix}_{idx}"}
            resolved.append({"url": str(item["url"]), "meta_data": meta})
            continue

        if not isinstance(item, str) or not item.strip():
            raise PavoUpstreamError(f"第 {idx + 1} 项媒体参数无效", status_code=400, retryable=False)

        raw_str = item.strip()
        if raw_str.startswith("data:"):
            data_bytes, filename, mime = _decode_data_uri(raw_str, default_mime, prefix, idx)
            uploaded = await upload_media_bytes(
                token=token,
                data=data_bytes,
                filename=filename,
                content_type=mime,
                proxy_url=proxy_url,
                media_proxy_url=media_proxy_url,
                base_url=base_url,
            )
            resolved.append(uploaded)
        elif raw_str.startswith(("http://", "https://")):
            data_bytes, filename, mime = await _download_external_media(
                raw_str,
                default_mime=default_mime,
                prefix=prefix,
                idx=idx,
                media_proxy_url=media_proxy_url,
            )
            uploaded = await upload_media_bytes(
                token=token,
                data=data_bytes,
                filename=filename,
                content_type=mime,
                proxy_url=proxy_url,
                media_proxy_url=media_proxy_url,
                base_url=base_url,
            )
            resolved.append(uploaded)
        else:
            raise PavoUpstreamError(
                f"第 {idx + 1} 项媒体格式不支持，请传 dict、http(s) URL 或 data:base64",
                status_code=400,
                retryable=False,
            )

    return resolved


def build_image_payload(
    prompt: str,
    conversation_id: str,
    ratio: str = "9:16",
    resolution: str = "hd",
    images: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """构造 agnes-image 生图请求体。"""
    payload: dict[str, Any] = {
        "conversation_id": conversation_id,
        "prompt": prompt,
        "mode": "generate_image",
        "model": "agnes-image",
        "ratio": ratio or "9:16",
        "resolution": resolution or "hd",
        "creative_prompt_json": json.dumps([{"type": "text", "content": prompt}], ensure_ascii=False),
    }
    if images:
        payload["images"] = images
    return payload


def _build_omni_creative_prompt(
    prompt: str,
    images: list[dict[str, Any]],
    audios: list[dict[str, Any]],
) -> str:
    """构造 omni_to_video 模式的 creative_prompt_json 块数组。"""
    blocks: list[dict[str, Any]] = []
    for idx, img in enumerate(images, start=1):
        blocks.append({"type": "image", "url": img["url"], "source_index": idx})
    blocks.append({"type": "text", "content": prompt})
    for aud in audios:
        blocks.append({"type": "audio", "url": aud["url"]})
    return json.dumps(blocks, ensure_ascii=False)


def build_video_payload(
    prompt: str,
    conversation_id: str,
    duration: int = 4,
    mode: str = "omni_to_video",
    ratio: str = "auto",
    resolution: str = "hd",
    sound: bool = True,
    images: list[dict[str, Any]] | None = None,
    audios: list[dict[str, Any]] | None = None,
    creative_prompt_json: str | None = None,
) -> dict[str, Any]:
    """构造 agnes-video-new-flash 视频请求体，严格区分 omni_to_video 与 frames_to_video。"""
    norm_images = images or []
    norm_audios = audios or []

    if mode == "frames_to_video" and not norm_images:
        raise PavoUpstreamError("frames_to_video 模式必须提供 images（首帧/尾帧）", status_code=400, retryable=False)

    payload: dict[str, Any] = {
        "conversation_id": conversation_id,
        "prompt": prompt,
        "mode": mode,
        "model": "agnes-video-new-flash",
        "ratio": ratio or "auto",
        "duration": int(duration),
        "resolution": resolution or "hd",
        "sound": bool(sound),
    }

    if mode == "frames_to_video":
        payload["images"] = norm_images
    else:
        if norm_images:
            payload["images"] = norm_images
        if norm_audios:
            payload["audios"] = norm_audios
        payload["creative_prompt_json"] = (
            creative_prompt_json
            if creative_prompt_json is not None
            else _build_omni_creative_prompt(prompt, norm_images, norm_audios)
        )

    return payload


async def _emit_progress(callback: ProgressCallback | None, event: dict[str, Any]) -> None:
    """安全触发同步或异步进度回调。"""
    if callback is None:
        return
    ret = callback(event)
    if asyncio.iscoroutine(ret) or isinstance(ret, Awaitable):
        await ret


async def _next_line_with_cancel(
    line_iter: Any,
    cancel_event: asyncio.Event | None,
    deadline: float,
) -> str | None:
    """在支持异步取消与总超时控制下读取下一行 SSE 文本，流结束返回 None。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("生成任务超时")

    next_task = asyncio.create_task(line_iter.__anext__())
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
    tasks = {next_task} if cancel_task is None else {next_task, cancel_task}

    try:
        done, pending = await asyncio.wait(
            tasks,
            timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        if not done:
            raise TimeoutError("生成任务超时")

        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("任务已被取消")

        try:
            return next_task.result()
        except StopAsyncIteration:
            return None
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_generation_sse(
    token: str,
    payload: dict[str, Any],
    timeout_seconds: float = 300.0,
    proxy_url: str | None = None,
    base_url: str | None = None,
    on_progress: ProgressCallback | None = None,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """向 POST /chat/stream 发起 SSE 生成请求并解析事件直至 AgentEnd。"""
    url = f"{_get_base_url(base_url)}/chat/stream"
    t0 = time.monotonic()
    deadline = t0 + max(5.0, float(timeout_seconds))

    event_name: str | None = None
    heartbeats = 0
    text_chunks: list[str] = []
    results: list[dict[str, Any]] = []
    urls: list[str] = []
    video_urls: list[str] = []
    image_urls: list[str] = []
    thumbnail_urls: list[str] = []
    token_usage: dict[str, Any] = {}
    raw_events: list[dict[str, Any]] = []
    upstream_errors: list[str] = []
    agent_ended = False

    def _append_unique(target: list[str], value: Any) -> None:
        if isinstance(value, str) and value and value not in target:
            target.append(value)

    def _build_diagnostics() -> dict[str, Any]:
        return {
            "conversation_id": payload.get("conversation_id", ""),
            "model": payload.get("model", ""),
            "mode": payload.get("mode", ""),
            "elapsed": round(time.monotonic() - t0, 2),
            "heartbeats": heartbeats,
            "text": "".join(text_chunks),
            "urls": urls,
            "image_urls": image_urls,
            "video_urls": video_urls,
            "thumbnail_urls": thumbnail_urls,
            "results": results,
            "token_usage": token_usage,
            "raw_events": raw_events,
            "upstream_errors": upstream_errors,
        }

    try:
        async with _create_client(proxy_url=proxy_url) as client:
            async with client.stream(
                "POST",
                url,
                json=payload,
                headers=build_headers(token, accept="text/event-stream"),
            ) as resp:
                if resp.status_code in (401, 403):
                    body_text = (await resp.aread()).decode("utf-8", "ignore")
                    raise PavoUpstreamError(
                        f"上游鉴权失败 (HTTP {resp.status_code}): {body_text[:300]}",
                        status_code=resp.status_code,
                        retryable=False,
                        details=_build_diagnostics(),
                    )
                if resp.status_code >= 400:
                    body_text = (await resp.aread()).decode("utf-8", "ignore")
                    is_q_full = resp.status_code == 429 or _is_queue_full_text(body_text)
                    raise PavoUpstreamError(
                        f"上游流请求失败 (HTTP {resp.status_code}): {body_text[:300]}",
                        status_code=429 if is_q_full else resp.status_code,
                        retryable=resp.status_code >= 500 or is_q_full,
                        code="upstream_queue_full" if is_q_full else "http_error",
                        details=_build_diagnostics(),
                    )

                line_iter = resp.aiter_lines()
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError("任务已被取消")

                    raw_line = await _next_line_with_cancel(line_iter, cancel_event, deadline)
                    if raw_line is None:
                        break

                    line = raw_line.rstrip("\r\n")
                    if not line:
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip()
                        continue
                    if not line.startswith("data:"):
                        continue

                    raw_data = line[5:].strip()
                    try:
                        data = json.loads(raw_data)
                    except json.JSONDecodeError:
                        continue

                    elapsed = round(time.monotonic() - t0, 2)
                    evt = event_name or (data.get("type") if isinstance(data, dict) else "") or "message"
                    evt_lower = str(evt).lower()

                    if evt_lower == "heartbeat":
                        heartbeats += 1
                        await _emit_progress(
                            on_progress,
                            {
                                "type": "heartbeat",
                                "heartbeats": heartbeats,
                                "elapsed": elapsed,
                            },
                        )
                        continue

                    if len(raw_events) < 40:
                        raw_events.append(
                            {
                                "event": evt,
                                "elapsed": elapsed,
                                "data": raw_data[:300],
                            }
                        )

                    if evt_lower in ("message", "agentmessage", "assistantmessage", "text", "textdelta", "delta", "chunk") or evt_lower.endswith("message"):
                        inner_data = data.get("data") if isinstance(data, dict) else None
                        if isinstance(inner_data, dict) and isinstance(inner_data.get("content"), str):
                            content = inner_data["content"]
                        else:
                            content = " ".join(_extract_text_fragments(data))
                        if content:
                            text_chunks.append(content)
                            if _is_failure_hint_text(content):
                                _append_unique(upstream_errors, content)
                            await _emit_progress(
                                on_progress,
                                {
                                    "type": "message",
                                    "content": content,
                                    "elapsed": elapsed,
                                },
                            )
                        continue

                    if evt_lower in ("nodestart", "nodeend", "generationstart"):
                        await _emit_progress(
                            on_progress,
                            {
                                "type": evt_lower,
                                "event": evt,
                                "data": data.get("data", data) if isinstance(data, dict) else data,
                                "elapsed": elapsed,
                            },
                        )
                        continue

                    if evt_lower == "tokenusage":
                        token_usage = data.get("data", data) if isinstance(data, dict) else {}
                        await _emit_progress(
                            on_progress,
                            {
                                "type": "token_usage",
                                "data": token_usage,
                                "elapsed": elapsed,
                            },
                        )
                        continue

                    if evt_lower == "generationsuccess":
                        is_video = payload.get("mode") in ("omni_to_video", "frames_to_video")
                        batch = ((data.get("data") or {}).get("results") or []) if isinstance(data, dict) else []
                        for item in batch:
                            if isinstance(item, dict):
                                results.append(item)
                                u = item.get("url")
                                vu = item.get("video_url")
                                tu = item.get("thumbnail_url")
                                primary = vu or u
                                if item.get("success") is False or (not primary and item.get("message") not in (None, "", "ok")):
                                    err_reason = str(item.get("message") or item.get("error") or "生成结果失败")
                                    _append_unique(upstream_errors, err_reason)
                                _append_unique(urls, primary)
                                _append_unique(urls, u)
                                if is_video:
                                    _append_unique(video_urls, primary)
                                else:
                                    _append_unique(image_urls, u)
                                _append_unique(thumbnail_urls, tu)
                        await _emit_progress(
                            on_progress,
                            {
                                "type": "generation_success",
                                "results": batch,
                                "urls": list(urls),
                                "elapsed": elapsed,
                            },
                        )
                        continue

                    if any(k in evt_lower for k in ("error", "fail", "limit", "quota", "reject")):
                        frags = _extract_text_fragments(data)
                        err_msg = "；".join(frags) if frags else raw_data[:300]
                        _append_unique(upstream_errors, err_msg)
                        is_q_full = _is_queue_full_text(err_msg)
                        raise PavoUpstreamError(
                            f"上游生成返回错误: {err_msg}",
                            status_code=429 if is_q_full else 502,
                            retryable=True,
                            code="upstream_queue_full" if is_q_full else "upstream_error",
                            details=_build_diagnostics(),
                        )

                    if evt_lower == "agentend":
                        frags = _extract_text_fragments(data)
                        for f in frags:
                            if _is_failure_hint_text(f):
                                _append_unique(upstream_errors, f)
                        agent_ended = True
                        break

                    # 其他未显式枚举的事件（如队列提示卡片、工具返回、状态提示）：提取文本并检测错误关键词
                    extra_frags = _extract_text_fragments(data)
                    if extra_frags:
                        joined = " ".join(extra_frags)
                        text_chunks.append(joined)
                        if _is_failure_hint_text(joined):
                            _append_unique(upstream_errors, joined)
                        await _emit_progress(
                            on_progress,
                            {
                                "type": "message",
                                "content": joined,
                                "elapsed": elapsed,
                            },
                        )
    except TimeoutError as exc:
        raise PavoUpstreamError(
            f"等待上游生成超时 ({int(timeout_seconds)}s)",
            status_code=504,
            retryable=True,
            code="timeout",
            details=_build_diagnostics(),
        ) from exc
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(
            f"SSE 流网络传输中断: {exc}",
            status_code=502,
            retryable=True,
            code="network_error",
            details=_build_diagnostics(),
        ) from exc

    full_text = "".join(text_chunks).strip()
    if not urls:
        if upstream_errors:
            err_msg = "；".join(upstream_errors)
        elif full_text:
            err_msg = f"上游未返回媒体结果: {full_text[:400]}"
        elif not agent_ended:
            err_msg = "上游 SSE 流意外中断，未收到生成结果"
        else:
            err_msg = "上游已结束但未返回任何图片或视频结果"

        is_q_full = (
            _is_queue_full_text(err_msg)
            or _is_queue_full_text(full_text)
            or _is_queue_full_text(json.dumps(raw_events, ensure_ascii=False))
        )
        raise PavoUpstreamError(
            err_msg,
            status_code=429 if is_q_full else 502,
            retryable=True,
            code="upstream_queue_full" if is_q_full else "empty_result",
            details=_build_diagnostics(),
        )

    return _build_diagnostics()


async def test_account(
    token: str,
    proxy_url: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """检测账号 JWT 是否有效（先校验本地 exp，再调用 create_conversation 验证上游连通性）。"""
    meta = parse_jwt_meta(token)
    if not meta["valid_format"]:
        return {
            "ok": False,
            "status": "invalid",
            "jwt_sub": "",
            "jwt_exp": 0,
            "is_expired": False,
            "conversation_id": "",
            "latency_ms": 0.0,
            "error": "JWT 格式无效",
        }
    if meta["is_expired"]:
        return {
            "ok": False,
            "status": "expired",
            "jwt_sub": meta["sub"],
            "jwt_exp": meta["exp"],
            "is_expired": True,
            "conversation_id": "",
            "latency_ms": 0.0,
            "error": "JWT Token 已过期",
        }

    t0 = time.monotonic()
    try:
        conv_id = await create_conversation(
            token=token,
            title_text="Pavo2API Check",
            proxy_url=proxy_url,
            base_url=base_url,
        )
        latency_ms = round((time.monotonic() - t0) * 1000, 1)
        return {
            "ok": True,
            "status": "active",
            "jwt_sub": meta["sub"],
            "jwt_exp": meta["exp"],
            "is_expired": False,
            "conversation_id": conv_id,
            "latency_ms": latency_ms,
            "error": "",
        }
    except PavoUpstreamError as exc:
        latency_ms = round((time.monotonic() - t0) * 1000, 1)
        return {
            "ok": False,
            "status": "error",
            "jwt_sub": meta["sub"],
            "jwt_exp": meta["exp"],
            "is_expired": False,
            "conversation_id": "",
            "latency_ms": latency_ms,
            "error": exc.message,
        }


async def test_proxy(proxy_url: str, base_url: str | None = None) -> dict[str, Any]:
    """通过指定代理请求上游地址根路径以检测代理隧道可用性。"""
    clean_proxy = (proxy_url or "").strip()
    if not clean_proxy:
        return {"ok": False, "latency_ms": 0.0, "status_code": 0, "message": "代理地址不能为空"}

    api_base = _get_base_url(base_url)
    parsed = urlparse(api_base)
    probe_url = f"{parsed.scheme}://{parsed.netloc}/" if parsed.scheme and parsed.netloc else api_base

    t0 = time.monotonic()
    try:
        async with _create_client(
            proxy_url=clean_proxy,
            timeout=httpx.Timeout(connect=10.0, read=10.0, write=10.0, pool=10.0),
        ) as client:
            resp = await client.get(probe_url, headers={"User-Agent": CHROME_USER_AGENT})
        latency_ms = round((time.monotonic() - t0) * 1000, 1)
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "status_code": resp.status_code,
            "message": f"代理连接成功 (HTTP {resp.status_code}, {latency_ms} ms)",
        }
    except Exception as exc:
        latency_ms = round((time.monotonic() - t0) * 1000, 1)
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "status_code": 0,
            "message": f"代理连接失败: {exc}",
        }
