"""
Pavo 上游异步 HTTP/SSE 客户端模块。
核心职责：
1. 构造与 Pavo Web 一致的动态请求头（X-Client-Time-Ms、随机 64 字节 base64 X-Device-Id 等）；
2. 封装会话创建（/chat/conversation）、无限画布项目创建/详情查询/节点批量提交/生成任务/短轮询/画布整理（nodes/batch）；
3. 封装三步媒体上传（presigned-url → PUT → inspect）与媒体列表解析（dict/外部 URL 下载上传/data:base64 解码上传）；
4. 封装生图与视频载荷构建及 SSE 流式生成执行（支持进度回调、超时与异步取消），以及账号/代理连通性测试。
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import time
import uuid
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


def _resolve_origin_referer(base_url: str | None = None) -> tuple[str, str]:
    """根据上游 Base URL 匹配对应的 Origin 与 Referer 请求头。"""
    resolved = _get_base_url(base_url).lower()
    if "pavo-ai.cn" in resolved:
        return "https://app.pavo-ai.cn", "https://app.pavo-ai.cn/"
    return "https://app.pavo-ai.work", "https://app.pavo-ai.work/"


def build_headers(
    token: str = "",
    accept: str = "*/*",
    include_content_type: bool = True,
    base_url: str | None = None,
) -> dict[str, str]:
    """构造 Pavo 上游标准请求头，动态生成时间戳与随机设备 ID 并按站点自动匹配 Origin/Referer。"""
    origin, referer = _resolve_origin_referer(base_url)
    headers: dict[str, str] = {
        "X-Platform": "1",
        "Cache-Control": "no-cache",
        "Origin": origin,
        "Referer": referer,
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


def resolve_account_base_url(account: dict[str, Any] | None = None, region: str | None = None) -> str:
    """根据账号区域配置返回国际版或国内版上游 Base URL。"""
    reg = (region or (account.get("region") if isinstance(account, dict) else "") or "global").strip().lower()
    if reg == "cn":
        return config.CN_UPSTREAM_BASE_URL
    return config.UPSTREAM_BASE_URL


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
                headers=build_headers(token, accept="*/*", base_url=base_url),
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
    purpose: str = "chat_attachment",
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
        "purpose": purpose or "chat_attachment",
        "content_type": mime,
        "filename": safe_name,
    }
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp1 = await client.post(
                f"{api_base}/file/presigned-url",
                json=presign_payload,
                headers=build_headers(token, accept="application/json", base_url=api_base),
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
                headers=build_headers(token, accept="application/json", base_url=api_base),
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
    purpose: str = "chat_attachment",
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
                purpose=purpose,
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
                purpose=purpose,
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


def _media_file_stem(item: dict[str, Any], fallback: str) -> str:
    """从媒体 meta_data 中提取不含扩展名的 fileName。"""
    fname = str((item.get("meta_data") or {}).get("original_filename") or fallback)
    return os.path.splitext(fname)[0] or fname


def _normalize_creative_prompt_blocks(
    creative_prompt_json: str | None,
    prompt: str,
    images: list[dict[str, Any]],
    audios: list[dict[str, Any]],
    *,
    for_canvas: bool,
    raw_image_urls: list[str] | None = None,
    raw_audio_urls: list[str] | None = None,
    audio_source_offset: int = 0,
) -> list[dict[str, Any]]:
    """统一解析并规范化 omni_to_video 的多模态穿插块数组（兼容画布与会话双引擎）。"""
    parsed_blocks: list[dict[str, Any]] | None = None
    if creative_prompt_json and isinstance(creative_prompt_json, str):
        try:
            raw_blocks = json.loads(creative_prompt_json)
            if isinstance(raw_blocks, list) and any(isinstance(b, dict) for b in raw_blocks):
                parsed_blocks = [b for b in raw_blocks if isinstance(b, dict)]
        except ValueError:
            parsed_blocks = None

    if parsed_blocks is None:
        blocks: list[dict[str, Any]] = []
        for idx, img in enumerate(images, start=1):
            blk: dict[str, Any] = {"type": "image", "url": img["url"], "source_index": idx}
            if for_canvas:
                blk["fileName"] = _media_file_stem(img, f"image_{idx}")
            blocks.append(blk)
        blocks.append({"type": "text", "content": prompt})
        for idx, aud in enumerate(audios, start=1):
            if for_canvas:
                blocks.append(
                    {
                        "type": "audio",
                        "url": aud["url"],
                        "source_index": audio_source_offset + idx,
                        "fileName": _media_file_stem(aud, f"audio_{idx}"),
                    }
                )
            else:
                blocks.append({"type": "audio", "url": aud["url"]})
        return blocks

    raw_image_map: dict[str, int] = {}
    for k, u in enumerate(raw_image_urls or []):
        su = (u or "").strip()
        if su and su not in raw_image_map:
            raw_image_map[su] = k
    resolved_image_map = {str(img.get("url") or "").strip(): k for k, img in enumerate(images) if img.get("url")}

    raw_audio_map: dict[str, int] = {}
    for k, u in enumerate(raw_audio_urls or []):
        su = (u or "").strip()
        if su and su not in raw_audio_map:
            raw_audio_map[su] = k
    resolved_audio_map = {str(aud.get("url") or "").strip(): k for k, aud in enumerate(audios) if aud.get("url")}

    img_cursor = 0
    aud_cursor = 0
    normalized: list[dict[str, Any]] = []

    for block in parsed_blocks:
        btype = str(block.get("type") or "").strip()
        if btype == "image":
            raw_url = str(block.get("url") or "").strip()
            k: int | None = raw_image_map.get(raw_url)
            if k is None:
                k = resolved_image_map.get(raw_url)
            if k is None:
                src_idx = block.get("source_index")
                if not isinstance(src_idx, bool) and src_idx is not None:
                    try:
                        idx_val = int(src_idx)
                        if 1 <= idx_val <= len(images):
                            k = idx_val - 1
                    except (TypeError, ValueError):
                        pass
            if k is None and not raw_url and img_cursor < len(images):
                k = img_cursor
                img_cursor += 1

            if k is not None and 0 <= k < len(images):
                img = images[k]
                out = dict(block)
                out["type"] = "image"
                out["url"] = img["url"]
                out["source_index"] = k + 1
                if for_canvas and not out.get("fileName"):
                    out["fileName"] = _media_file_stem(img, f"image_{k + 1}")
                normalized.append(out)
            else:
                out = dict(block)
                if for_canvas and not out.get("fileName") and raw_url:
                    stem = os.path.splitext(os.path.basename(urlparse(raw_url).path) or "image")[0]
                    out["fileName"] = stem or "image"
                normalized.append(out)
        elif btype == "audio":
            raw_url = str(block.get("url") or "").strip()
            k = raw_audio_map.get(raw_url)
            if k is None:
                k = resolved_audio_map.get(raw_url)
            if k is None:
                src_idx = block.get("source_index")
                if not isinstance(src_idx, bool) and src_idx is not None:
                    try:
                        idx_val = int(src_idx)
                        if 1 <= idx_val <= len(audios):
                            k = idx_val - 1
                        elif audio_source_offset > 0 and audio_source_offset < idx_val <= audio_source_offset + len(audios):
                            k = idx_val - audio_source_offset - 1
                    except (TypeError, ValueError):
                        pass
            if k is None and not raw_url and aud_cursor < len(audios):
                k = aud_cursor
                aud_cursor += 1

            if k is not None and 0 <= k < len(audios):
                aud = audios[k]
                if for_canvas:
                    out = dict(block)
                    out["type"] = "audio"
                    out["url"] = aud["url"]
                    out["source_index"] = audio_source_offset + k + 1
                    if not out.get("fileName"):
                        out["fileName"] = _media_file_stem(aud, f"audio_{k + 1}")
                    normalized.append(out)
                else:
                    normalized.append({"type": "audio", "url": aud["url"]})
            else:
                out = dict(block)
                if for_canvas and not out.get("fileName") and raw_url:
                    stem = os.path.splitext(os.path.basename(urlparse(raw_url).path) or "audio")[0]
                    out["fileName"] = stem or "audio"
                normalized.append(out)
        else:
            normalized.append(dict(block))

    return normalized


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
    raw_image_urls: list[str] | None = None,
    raw_audio_urls: list[str] | None = None,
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
        payload["creative_prompt_json"] = json.dumps(
            _normalize_creative_prompt_blocks(
                creative_prompt_json,
                prompt,
                norm_images,
                norm_audios,
                for_canvas=False,
                raw_image_urls=raw_image_urls,
                raw_audio_urls=raw_audio_urls,
            ),
            ensure_ascii=False,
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
                headers=build_headers(token, accept="text/event-stream", base_url=base_url),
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


# ==================== 无限画布模式接口 (/pixa/canvas/*) ====================


async def create_canvas_project(
    token: str,
    title: str = "Pavo2API Canvas",
    proxy_url: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """调用 POST /pixa/canvas/project/create 创建无限画布项目，返回 project_id / canvas_uuid / version。"""
    url = f"{_get_base_url(base_url)}/pixa/canvas/project/create"
    payload = {"title": (title or "Pavo2API Canvas")[:60], "cover_url": ""}
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp = await client.post(
                url,
                json=payload,
                headers=build_headers(token, accept="*/*", base_url=base_url),
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"创建无限画布网络异常: {exc}", status_code=502, retryable=True) from exc

    if resp.status_code in (401, 403):
        raise PavoUpstreamError(
            f"账号鉴权失败 (HTTP {resp.status_code}): {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=False,
        )
    if resp.status_code >= 400:
        raise PavoUpstreamError(
            f"创建无限画布 HTTP 错误 {resp.status_code}: {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=resp.status_code >= 500 or resp.status_code == 429,
        )

    try:
        body = resp.json()
    except ValueError as exc:
        raise PavoUpstreamError(f"创建无限画布返回非 JSON: {resp.text[:200]}", status_code=502, retryable=True) from exc

    if body.get("code") != "000000":
        msg = body.get("message") or body.get("msg") or str(body)
        raise PavoUpstreamError(f"创建无限画布失败: {msg}", status_code=502, retryable=True)

    data = body.get("data") or {}
    proj = data.get("project") or {}
    canvas = data.get("canvas") or {}
    project_id = str(
        proj.get("project_uuid")
        or data.get("project_uuid")
        or data.get("projectId")
        or ""
    ).strip()
    canvas_uuid = str(
        data.get("canvas_uuid")
        or data.get("canvasUuid")
        or canvas.get("canvas_uuid")
        or canvas.get("canvasUuid")
        or ""
    ).strip()
    version = int(canvas.get("version") if canvas.get("version") is not None else (data.get("version") or 0))
    if not project_id or not canvas_uuid:
        raise PavoUpstreamError(f"创建无限画布响应缺少 project_uuid 或 canvas_uuid: {body}", status_code=502, retryable=True)

    return {
        "project_id": project_id,
        "canvas_uuid": canvas_uuid,
        "version": version,
    }


def _make_upload_node(
    media_item: dict[str, Any],
    media_type: str,
    target_node_key: str,
    idx: int,
    base_y: int = 40,
) -> tuple[str, dict[str, Any]]:
    """构造画布图片/音频 upload 节点。"""
    prefix = "a" if media_type == "audio" else "i"
    node_key = f"{prefix}-{uuid.uuid4().hex[:12]}"
    meta = media_item.get("meta_data") or {}
    default_ext = "mp3" if media_type == "audio" else "jpg"
    orig_name = str(meta.get("original_filename") or f"{media_type}_{idx + 1}.{default_ext}")
    file_stem = os.path.splitext(orig_name)[0] or orig_name
    default_mime = "audio/mpeg" if media_type == "audio" else "image/jpeg"
    mime = str(meta.get("content_type") or mimetypes.guess_type(orig_name)[0] or default_mime)

    node_data = {
        "title": orig_name,
        "fileName": file_stem,
        "mediaType": media_type,
        "node_key": node_key,
        "task_id": "-1",
        "mimetype": mime,
        "url": [str(media_item["url"])],
        "target": [target_node_key],
        "isExecutable": False,
    }
    node = {
        "nodeKey": node_key,
        "type": "upload",
        "name": orig_name,
        "position": {"positionX": "40", "positionY": str(base_y + idx * 320)},
        "measured": {"width": "280", "height": "280"},
        "parentKey": "",
        "data": json.dumps(node_data, ensure_ascii=False),
    }
    return node_key, node


def build_canvas_batch_payload(
    canvas_uuid: str,
    version: int,
    operation_type: str,
    prompt: str,
    ratio: str = "9:16",
    resolution: str = "hd",
    duration: int = 4,
    sound: bool = True,
    mode: str = "omni_to_video",
    images: list[dict[str, Any]] | None = None,
    audios: list[dict[str, Any]] | None = None,
    creative_prompt_json: str | None = None,
    slot_index: int = 0,
    raw_image_urls: list[str] | None = None,
    raw_audio_urls: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """构造单次 /nodes/batch 请求体（同时创建上传素材节点、生成节点及连线），返回 (gen_node_key, payload)。"""
    is_video = operation_type == "video"
    gen_node_key = f"{'v' if is_video else 'i'}-{uuid.uuid4().hex[:12]}"
    gen_type = "video" if is_video else "image"

    norm_images = images or []
    norm_audios = audios or [] if (is_video and mode != "frames_to_video") else []

    create_nodes: list[dict[str, Any]] = []
    connections_create: list[dict[str, Any]] = []
    source_keys: list[str] = []
    base_y = 40 + max(0, int(slot_index)) * 642
    upload_idx = 0

    # 先创建图片节点，再创建音频节点，使 source 中序号与 images(1..N)、audios(N+1..N+M) 对齐
    image_keys: list[str] = []
    for img in norm_images:
        ikey, inode = _make_upload_node(img, "image", gen_node_key, upload_idx, base_y=base_y)
        upload_idx += 1
        create_nodes.append(inode)
        image_keys.append(ikey)
        source_keys.append(ikey)
        connections_create.append(
            {
                "connection_id": f"e-image-{gen_type}-{uuid.uuid4().hex[:6]}",
                "source": ikey,
                "target": gen_node_key,
            }
        )

    audio_keys: list[str] = []
    for aud in norm_audios:
        akey, anode = _make_upload_node(aud, "audio", gen_node_key, upload_idx, base_y=base_y)
        upload_idx += 1
        create_nodes.append(anode)
        audio_keys.append(akey)
        source_keys.append(akey)
        connections_create.append(
            {
                "connection_id": f"e-audio-{gen_type}-{uuid.uuid4().hex[:6]}",
                "source": akey,
                "target": gen_node_key,
            }
        )

    if is_video:
        if mode == "frames_to_video":
            if not norm_images:
                raise PavoUpstreamError("frames_to_video 模式必须提供 images（首帧/尾帧）", status_code=400, retryable=False)
            video_mode = "first_last_frame" if len(norm_images) >= 2 else "first_frame"
            prompt_blocks: list[dict[str, Any]] = [{"type": "text", "content": prompt}]
        else:
            video_mode = "reference_image" if (norm_images or norm_audios) else "text_to_video"
            prompt_blocks = _normalize_creative_prompt_blocks(
                creative_prompt_json,
                prompt,
                norm_images,
                norm_audios,
                for_canvas=True,
                raw_image_urls=raw_image_urls,
                raw_audio_urls=raw_audio_urls,
                audio_source_offset=len(norm_images),
            )

        gen_name = "视频节点"
        gen_data: dict[str, Any] = {
            "title": gen_name,
            "node_key": gen_node_key,
            "task_id": "-1",
            "videoMode": video_mode,
            "params": {
                "model": "agnes-video-new-flash",
                "modeType": ["text_to_video", "first_frame", "first_last_frame", "reference_image"],
                "settings": {
                    "ratio": ratio or "auto",
                    "resolution": resolution or "hd",
                    "generateAudio": bool(sound),
                },
                "duration": int(duration),
                "power": 0,
                "prompt": prompt_blocks,
            },
            "url": [],
            "source": source_keys,
            "isExecutable": True,
        }
    else:
        gen_name = "图片节点"
        img_prompt_blocks: list[dict[str, Any]] = []
        for idx, img in enumerate(norm_images, start=1):
            fname = str((img.get("meta_data") or {}).get("original_filename") or f"image_{idx}")
            img_prompt_blocks.append(
                {
                    "type": "image",
                    "url": img["url"],
                    "source_index": idx,
                    "fileName": os.path.splitext(fname)[0] or fname,
                }
            )
        img_prompt_blocks.append({"type": "text", "content": prompt})

        gen_data = {
            "title": gen_name,
            "node_key": gen_node_key,
            "task_id": "-1",
            "url": [],
            "params": {
                "prompt": img_prompt_blocks,
                "model": "agnes-image",
                "modeType": ["text_to_image", "image_to_image"],
                "count": 1,
                "settings": {
                    "ratio": ratio or "9:16",
                    "resolution": resolution or "hd",
                    "generateAudio": False,
                },
                "power": 0,
            },
            "source": source_keys,
            "isExecutable": True,
        }

    create_nodes.append(
        {
            "nodeKey": gen_node_key,
            "type": gen_type,
            "name": gen_name,
            "position": {"positionX": "440" if (norm_images or norm_audios) else "40", "positionY": str(base_y)},
            "measured": {"width": "280", "height": "280"},
            "parentKey": "",
            "data": json.dumps(gen_data, ensure_ascii=False),
        }
    )

    payload = {
        "canvasUuid": canvas_uuid,
        "nodes": {
            "create": create_nodes,
            "update": [],
            "delete": [],
        },
        "connections": {
            "create": connections_create,
            "delete": [],
        },
        "version": int(version),
        "requestId": f"req-{uuid.uuid4()}",
        "sessionId": f"session-{uuid.uuid4()}",
        "timestamp": int(time.time() * 1000),
    }
    return gen_node_key, payload


async def submit_canvas_batch(
    token: str,
    project_id: str,
    batch_payload: dict[str, Any],
    proxy_url: str | None = None,
    base_url: str | None = None,
) -> int:
    """调用 POST /pixa/canvas/project/{project_id}/nodes/batch 写入节点图并返回最新 version。"""
    url = f"{_get_base_url(base_url)}/pixa/canvas/project/{project_id}/nodes/batch"
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp = await client.post(
                url,
                json=batch_payload,
                headers=build_headers(token, accept="*/*", base_url=base_url),
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"画布节点提交网络异常: {exc}", status_code=502, retryable=True) from exc

    if resp.status_code in (401, 403):
        raise PavoUpstreamError(
            f"账号鉴权失败 (HTTP {resp.status_code}): {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=False,
        )
    if resp.status_code == 404:
        raise PavoUpstreamError(
            f"画布项目不存在 ({project_id}): {resp.text[:200]}",
            status_code=404,
            retryable=True,
            code="canvas_not_found",
        )
    if resp.status_code == 409:
        raise PavoUpstreamError(
            f"画布版本冲突: {resp.text[:200]}",
            status_code=409,
            retryable=True,
            code="canvas_version_conflict",
        )
    if resp.status_code >= 400:
        raise PavoUpstreamError(
            f"画布节点提交 HTTP {resp.status_code}: {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=resp.status_code >= 500 or resp.status_code == 429,
        )

    try:
        body = resp.json()
    except ValueError as exc:
        raise PavoUpstreamError(f"画布节点提交返回非 JSON: {resp.text[:200]}", status_code=502, retryable=True) from exc

    if body.get("code") != "000000":
        msg = str(body.get("message") or body.get("msg") or body)
        lower = msg.lower()
        if "version" in lower or "conflict" in lower:
            raise PavoUpstreamError(f"画布版本冲突: {msg}", status_code=409, retryable=True, code="canvas_version_conflict")
        if "not found" in lower or "project" in lower:
            raise PavoUpstreamError(f"画布项目无效: {msg}", status_code=404, retryable=True, code="canvas_not_found")
        raise PavoUpstreamError(f"画布节点提交失败: {msg}", status_code=502, retryable=True)

    data = body.get("data") or {}
    if isinstance(data, dict) and data.get("version") is not None:
        return int(data["version"])
    return int(batch_payload.get("version") or 0) + 1


async def get_canvas_project_detail(
    token: str,
    project_id: str,
    proxy_url: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """调用 GET /pixa/canvas/project/detail?uuid={project_id} 获取画布最新版本号、节点与连线列表。"""
    url = f"{_get_base_url(base_url)}/pixa/canvas/project/detail"
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp = await client.get(
                url,
                params={"uuid": project_id},
                headers=build_headers(token, accept="*/*", base_url=base_url),
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"查询画布详情网络异常: {exc}", status_code=502, retryable=True) from exc

    if resp.status_code in (401, 403):
        raise PavoUpstreamError(
            f"账号鉴权失败 (HTTP {resp.status_code}): {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=False,
        )
    if resp.status_code == 404:
        raise PavoUpstreamError(
            f"画布项目不存在 ({project_id}): {resp.text[:200]}",
            status_code=404,
            retryable=True,
            code="canvas_not_found",
        )
    if resp.status_code >= 400:
        raise PavoUpstreamError(
            f"查询画布详情 HTTP {resp.status_code}: {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=resp.status_code >= 500 or resp.status_code == 429,
        )

    try:
        body = resp.json()
    except ValueError as exc:
        raise PavoUpstreamError(f"查询画布详情返回非 JSON: {resp.text[:200]}", status_code=502, retryable=True) from exc

    if body.get("code") != "000000":
        msg = str(body.get("message") or body.get("msg") or body)
        lower = msg.lower()
        if "not found" in lower or "project" in lower:
            raise PavoUpstreamError(f"画布项目无效: {msg}", status_code=404, retryable=True, code="canvas_not_found")
        raise PavoUpstreamError(f"查询画布详情失败: {msg}", status_code=502, retryable=True)

    data = body.get("data") or {}
    current_canvas = data.get("current_canvas") or {}
    version_val = data.get("version") if data.get("version") is not None else (current_canvas.get("version") or 0)
    return {
        "project_id": project_id,
        "canvas_uuid": str(current_canvas.get("canvas_uuid") or ""),
        "version": int(version_val),
        "nodes": data.get("node_list") or [],
        "connections": data.get("connection_list") or [],
    }


def _node_key_of(node: dict[str, Any]) -> str:
    return str(node.get("node_key") or node.get("nodeKey") or "")


def _node_height_of(node: dict[str, Any]) -> int:
    measured = node.get("measured") or {}
    raw_h = measured.get("height")
    try:
        h = int(float(raw_h))
        if h > 0:
            return h
    except (TypeError, ValueError):
        pass
    ntype = str(node.get("node_type") or node.get("type") or "")
    return 522 if ntype in ("image", "video") else 280


def _node_width_of(node: dict[str, Any]) -> int:
    measured = node.get("measured") or {}
    raw_w = measured.get("width")
    try:
        w = int(float(raw_w))
        if w > 0:
            return w
    except (TypeError, ValueError):
        pass
    return 280


def build_canvas_tidy_payload(
    canvas_uuid: str,
    version: int,
    nodes: list[dict[str, Any]],
    connections: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """根据当前节点与连线关系计算无重叠网格坐标，构造整理画布的 nodes/batch update 载荷。"""
    node_map: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []
    # 按 id / 创建顺序稳定排列
    sorted_nodes = sorted(
        enumerate(nodes),
        key=lambda pair: (str(pair[1].get("created_at") or ""), int(pair[1].get("id") or 0), pair[0]),
    )
    for _, node in sorted_nodes:
        key = _node_key_of(node)
        if key and key not in node_map:
            node_map[key] = node
            ordered_keys.append(key)

    sources_by_target: dict[str, list[str]] = {k: [] for k in ordered_keys}
    linked_as_source: set[str] = set()
    for conn in connections or []:
        if not isinstance(conn, dict):
            continue
        src = str(conn.get("source") or conn.get("source_node_key") or "")
        tgt = str(conn.get("target") or conn.get("target_node_key") or "")
        if src in node_map and tgt in node_map and src != tgt:
            if src not in sources_by_target[tgt]:
                sources_by_target[tgt].append(src)
            linked_as_source.add(src)

    # 兜底：若 connection_list 为空但 node.data.source 记录了来源节点，也视为关联关系
    for key in ordered_keys:
        raw_data = node_map[key].get("data")
        parsed_data = raw_data
        if isinstance(raw_data, str):
            try:
                parsed_data = json.loads(raw_data)
            except ValueError:
                parsed_data = {}
        if isinstance(parsed_data, dict):
            for src in parsed_data.get("source") or []:
                skey = str(src or "")
                if skey in node_map and skey != key:
                    if skey not in sources_by_target[key]:
                        sources_by_target[key].append(skey)
                    linked_as_source.add(skey)

    placed_coords: dict[str, tuple[int, int]] = {}
    cursor_y = 40
    group_gap_y = 120
    src_gap_y = 80

    # 先按目标节点成组排布（左侧 X=40 叠放输入节点，右侧 X=440 放生成节点）
    for key in ordered_keys:
        if key in placed_coords:
            continue
        srcs = [s for s in sources_by_target.get(key, []) if s not in placed_coords]
        if not srcs:
            continue

        src_y = cursor_y
        for skey in srcs:
            placed_coords[skey] = (40, src_y)
            src_y += _node_height_of(node_map[skey]) + src_gap_y
        src_col_height = max(0, src_y - cursor_y - src_gap_y)

        placed_coords[key] = (440, cursor_y)
        tgt_height = _node_height_of(node_map[key])
        cursor_y += max(src_col_height, tgt_height) + group_gap_y

    # 其余孤立节点单列排布于 X=40
    for key in ordered_keys:
        if key in placed_coords:
            continue
        placed_coords[key] = (40, cursor_y)
        cursor_y += _node_height_of(node_map[key]) + group_gap_y

    update_nodes: list[dict[str, Any]] = []
    for key in ordered_keys:
        node = node_map[key]
        x, y = placed_coords[key]
        w = _node_width_of(node)
        h = _node_height_of(node)
        raw_data = node.get("data")
        data_str = json.dumps(raw_data, ensure_ascii=False) if isinstance(raw_data, dict) else str(raw_data or "{}")
        update_nodes.append(
            {
                "nodeKey": key,
                "type": str(node.get("node_type") or node.get("type") or "image"),
                "name": str(node.get("name") or ""),
                "position": {"positionX": str(x), "positionY": str(y)},
                "measured": {"width": str(w), "height": str(h)},
                "parentKey": str(node.get("parent_key") if node.get("parent_key") is not None else (node.get("parentKey") or "")),
                "data": data_str,
            }
        )

    return {
        "canvasUuid": canvas_uuid,
        "nodes": {
            "create": [],
            "update": update_nodes,
            "delete": [],
        },
        "connections": {
            "create": [],
            "delete": [],
        },
        "version": int(version),
        "requestId": f"req-{uuid.uuid4()}",
        "sessionId": f"session-{uuid.uuid4()}",
        "timestamp": int(time.time() * 1000),
    }


async def tidy_canvas_layout(
    token: str,
    project_id: str,
    proxy_url: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """拉取画布当前节点图并重新排布坐标，消除节点堆积。"""
    for attempt in range(2):
        detail = await get_canvas_project_detail(
            token=token,
            project_id=project_id,
            proxy_url=proxy_url,
            base_url=base_url,
        )
        nodes = detail["nodes"]
        canvas_uuid = detail["canvas_uuid"]
        if not nodes or not canvas_uuid:
            return {"version": detail["version"], "node_count": 0, "tidied": False}

        payload = build_canvas_tidy_payload(
            canvas_uuid=canvas_uuid,
            version=detail["version"],
            nodes=nodes,
            connections=detail["connections"],
        )
        try:
            new_ver = await submit_canvas_batch(
                token=token,
                project_id=project_id,
                batch_payload=payload,
                proxy_url=proxy_url,
                base_url=base_url,
            )
            return {"version": new_ver, "node_count": len(nodes), "tidied": True}
        except PavoUpstreamError as exc:
            if attempt == 0 and exc.code == "canvas_version_conflict":
                continue
            raise

    return {"version": None, "node_count": 0, "tidied": False}


async def create_canvas_generation(
    token: str,
    project_id: str,
    canvas_uuid: str,
    node_key: str,
    proxy_url: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """调用 POST /pixa/canvas/project/{project_id}/generation/create 提交节点执行并返回 task_id。"""
    url = f"{_get_base_url(base_url)}/pixa/canvas/project/{project_id}/generation/create"
    payload = {
        "nodeKey": node_key,
        "requestId": f"req-{uuid.uuid4()}",
        "canvasUuid": canvas_uuid,
    }
    try:
        async with _create_client(proxy_url=proxy_url) as client:
            resp = await client.post(
                url,
                json=payload,
                headers=build_headers(token, accept="*/*", base_url=base_url),
            )
    except httpx.HTTPError as exc:
        raise PavoUpstreamError(f"画布任务提交网络异常: {exc}", status_code=502, retryable=True) from exc

    if resp.status_code in (401, 403):
        raise PavoUpstreamError(
            f"账号鉴权失败 (HTTP {resp.status_code}): {resp.text[:300]}",
            status_code=resp.status_code,
            retryable=False,
        )
    if resp.status_code >= 400:
        is_q_full = resp.status_code == 429 or _is_queue_full_text(resp.text)
        raise PavoUpstreamError(
            f"画布任务提交 HTTP {resp.status_code}: {resp.text[:300]}",
            status_code=429 if is_q_full else resp.status_code,
            retryable=resp.status_code >= 500 or is_q_full,
            code="upstream_queue_full" if is_q_full else "canvas_create_failed",
        )

    try:
        body = resp.json()
    except ValueError as exc:
        raise PavoUpstreamError(f"画布任务提交返回非 JSON: {resp.text[:200]}", status_code=502, retryable=True) from exc

    if body.get("code") != "000000":
        msg = str(body.get("message") or body.get("msg") or body)
        is_q_full = _is_queue_full_text(msg)
        raise PavoUpstreamError(
            f"画布任务提交失败: {msg}",
            status_code=429 if is_q_full else 502,
            retryable=True,
            code="upstream_queue_full" if is_q_full else "canvas_create_failed",
        )

    data = body.get("data") or {}
    err_msg = str(data.get("errorMessage") or data.get("errorCode") or "").strip()
    task_id = str(data.get("task_id") or data.get("taskId") or "").strip()
    if err_msg or not task_id:
        reason = err_msg or f"画布任务提交响应缺少 task_id: {body}"
        is_q_full = _is_queue_full_text(reason)
        raise PavoUpstreamError(
            reason,
            status_code=429 if is_q_full else 502,
            retryable=True,
            code="upstream_queue_full" if is_q_full else "canvas_create_failed",
        )

    return {
        "task_id": task_id,
        "version": data.get("version"),
        "estimated_generation_time": data.get("estimated_generation_time"),
    }


def resolve_upload_purpose(filename: str = "", content_type: str | None = None) -> str:
    """根据当前生成引擎与媒体 MIME 自动选择 Pavo 上传 purpose。"""
    engine = (db.get_setting("generation_engine", "canvas") or "canvas").strip().lower()
    if engine != "canvas":
        return "chat_attachment"
    mime = (content_type or "").lower()
    if not mime and filename:
        guessed, _ = mimetypes.guess_type(filename)
        mime = (guessed or "").lower()
    if mime.startswith("audio/") or filename.lower().endswith((".mp3", ".wav", ".m4a", ".aac", ".ogg")):
        return "ugc_audio"
    return "ugc_image"


async def poll_canvas_generation(
    token: str,
    task_id: str,
    operation_type: str,
    model: str,
    mode: str,
    project_id: str,
    timeout_seconds: float = 300.0,
    poll_interval: float | None = None,
    proxy_url: str | None = None,
    base_url: str | None = None,
    on_progress: ProgressCallback | None = None,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """短连接轮询 POST /pixa/canvas/generation/progress 直至任务成功、失败或超时。"""
    url = f"{_get_base_url(base_url)}/pixa/canvas/generation/progress"
    t0 = time.monotonic()
    deadline = t0 + max(5.0, float(timeout_seconds))
    effective_poll = (
        float(poll_interval)
        if poll_interval is not None
        else max(0.05, float(os.getenv("PAVO_CANVAS_POLL_INTERVAL", "2.0") or "2.0"))
    )
    polls = 0
    last_pct = -1
    last_progress_item: dict[str, Any] = {}
    is_video = operation_type == "video"

    def _build_canvas_diag(extra: dict[str, Any] | None = None) -> dict[str, Any]:
        diag: dict[str, Any] = {
            "conversation_id": project_id,
            "canvas_project_id": project_id,
            "canvas_task_id": task_id,
            "model": model,
            "mode": mode,
            "elapsed": round(time.monotonic() - t0, 2),
            "heartbeats": polls,
            "engine": "canvas",
            "last_progress": last_progress_item,
        }
        if extra:
            diag.update(extra)
        return diag

    async with _create_client(proxy_url=proxy_url) as client:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("任务已被取消")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PavoUpstreamError(
                    f"等待画布生成超时 ({int(timeout_seconds)}s)",
                    status_code=504,
                    retryable=True,
                    code="timeout",
                    details=_build_canvas_diag(),
                )

            polls += 1
            try:
                resp = await client.post(
                    url,
                    json={"taskIds": [task_id]},
                    headers=build_headers(token, accept="*/*", base_url=base_url),
                )
            except httpx.HTTPError as exc:
                raise PavoUpstreamError(
                    f"轮询画布进度网络异常: {exc}",
                    status_code=502,
                    retryable=True,
                    code="network_error",
                    details=_build_canvas_diag(),
                ) from exc

            if resp.status_code in (401, 403):
                raise PavoUpstreamError(
                    f"账号鉴权失败 (HTTP {resp.status_code}): {resp.text[:200]}",
                    status_code=resp.status_code,
                    retryable=False,
                    details=_build_canvas_diag(),
                )

            if resp.status_code < 400:
                try:
                    body = resp.json()
                except ValueError:
                    body = {}
                progresses = (body.get("data") or {}).get("progresses") or []
                if progresses and isinstance(progresses[0], dict):
                    item = progresses[0]
                    last_progress_item = item
                    status_val = item.get("status")
                    status_text = str(item.get("statusText") or "").lower()
                    pct = int(item.get("progressPercent") or 0)
                    err_code = str(item.get("errorCode") or "").strip()
                    err_msg = str(item.get("errorMessage") or "").strip()
                    elapsed = round(time.monotonic() - t0, 2)

                    if pct != last_pct:
                        last_pct = pct
                        await _emit_progress(
                            on_progress,
                            {
                                "type": "canvas_progress",
                                "progress": pct,
                                "heartbeats": polls,
                                "elapsed": elapsed,
                                "status_text": status_text,
                            },
                        )

                    # 成功状态 (status == 2 或 statusText == "succeeded")
                    if status_val == 2 or status_text == "succeeded":
                        raw_res = item.get("taskResult")
                        parsed_res: dict[str, Any] = {}
                        if isinstance(raw_res, dict):
                            parsed_res = raw_res
                        elif isinstance(raw_res, str) and raw_res.strip():
                            try:
                                parsed_res = json.loads(raw_res)
                            except ValueError:
                                parsed_res = {}

                        if parsed_res.get("success") is False or parsed_res.get("error_message") or err_msg:
                            reason = str(parsed_res.get("error_message") or err_msg or parsed_res.get("message") or err_code or "画布生成失败")
                            is_q_full = _is_queue_full_text(reason)
                            raise PavoUpstreamError(
                                reason,
                                status_code=429 if is_q_full else 502,
                                retryable=True,
                                code="upstream_queue_full" if is_q_full else "canvas_failed",
                                details=_build_canvas_diag({"task_result": parsed_res}),
                            )

                        results = parsed_res.get("results") or []
                        urls: list[str] = []
                        image_urls: list[str] = []
                        video_urls: list[str] = []
                        thumbnail_urls: list[str] = []

                        def _add(target: list[str], v: Any) -> None:
                            if isinstance(v, str) and v and v not in target:
                                target.append(v)

                        for res_obj in results:
                            if not isinstance(res_obj, dict):
                                continue
                            u = res_obj.get("url") or res_obj.get("original_url")
                            if is_video:
                                vu = res_obj.get("video_url") or u
                                tu = res_obj.get("first_frame_url") or res_obj.get("thumbnail_url") or res_obj.get("cover_url")
                                _add(urls, vu)
                                _add(video_urls, vu)
                                _add(thumbnail_urls, tu)
                            else:
                                tu = res_obj.get("thumbnail_url")
                                _add(urls, u)
                                _add(image_urls, u)
                                _add(thumbnail_urls, tu)

                        if not urls:
                            raise PavoUpstreamError(
                                "画布任务已结束但未返回任何媒体 URL",
                                status_code=502,
                                retryable=True,
                                code="empty_result",
                                details=_build_canvas_diag({"task_result": parsed_res}),
                            )

                        return {
                            "conversation_id": project_id,
                            "canvas_project_id": project_id,
                            "canvas_task_id": task_id,
                            "engine": "canvas",
                            "model": model,
                            "mode": mode,
                            "elapsed": elapsed,
                            "heartbeats": polls,
                            "text": "",
                            "urls": urls,
                            "image_urls": image_urls,
                            "video_urls": video_urls,
                            "thumbnail_urls": thumbnail_urls,
                            "results": results,
                            "token_usage": {
                                "task_id": task_id,
                                "trace_id": parsed_res.get("trace_id", ""),
                                "engine": "canvas",
                            },
                        }

                    # 失败 / 取消状态
                    if (
                        status_val not in (None, 0, 1, 2)
                        or status_text in ("failed", "error", "cancelled", "timeout")
                        or err_msg
                        or err_code
                    ):
                        raw_res = item.get("taskResult")
                        parsed_res = {}
                        if isinstance(raw_res, dict):
                            parsed_res = raw_res
                        elif isinstance(raw_res, str) and raw_res.strip():
                            try:
                                parsed_res = json.loads(raw_res)
                            except ValueError:
                                parsed_res = {}
                        reason = str(
                            err_msg
                            or parsed_res.get("error_message")
                            or parsed_res.get("message")
                            or err_code
                            or f"画布生成失败 (status={status_val}, {status_text})"
                        )
                        is_q_full = _is_queue_full_text(reason)
                        raise PavoUpstreamError(
                            reason,
                            status_code=429 if is_q_full else 502,
                            retryable=True,
                            code="upstream_queue_full" if is_q_full else "canvas_failed",
                            details=_build_canvas_diag({"task_result": parsed_res}),
                        )

            wait_sec = min(effective_poll, max(0.1, deadline - time.monotonic()))
            if cancel_event is not None:
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=wait_sec)
                    raise asyncio.CancelledError("任务已被取消")
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(wait_sec)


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
