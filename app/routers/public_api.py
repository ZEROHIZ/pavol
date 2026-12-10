"""
Pavo2API 对外公开接口路由模块（/v1/*）。
核心职责：
1. 提供 Pavo 原生图像/视频生成、媒体上传与异步任务提交/查询/取消接口；
2. 提供 OpenAI 兼容的 /v1/models、/v1/images/generations 与 /v1/chat/completions 接口；
3. 统一封装 SSE 流式输出与定时 `: ping` 保活机制，防止反向代理与 CDN 长连接断流。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from app import config, db, pavo_client
from app.auth import require_api_key
from app.pavo_client import PavoUpstreamError
from app.scheduler import QueueTask, get_scheduler
from app.schemas import (
    ChatCompletionRequest,
    FileUploadResponse,
    ImageGenerateRequest,
    MessageResponse,
    ModelCard,
    ModelListResponse,
    OpenAIImageGenerationRequest,
    TaskCreateRequest,
    TaskStatusResponse,
    TaskSubmitResponse,
    VideoGenerateRequest,
)

router = APIRouter(
    prefix="/v1",
    tags=["v1"],
    dependencies=[Depends(require_api_key)],
)

SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

_SIZE_TO_RATIO: dict[str, str] = {
    "1024x1024": "1:1",
    "512x512": "1:1",
    "1024x1792": "9:16",
    "720x1280": "9:16",
    "1792x1024": "16:9",
    "1280x720": "16:9",
    "1024x1536": "2:3",
    "1536x1024": "3:2",
    "768x1024": "3:4",
    "960x1280": "3:4",
    "1024x768": "4:3",
    "1280x960": "4:3",
}


def format_sse_event(event_name: str, data: dict[str, Any]) -> str:
    """将事件名与载荷序列化为标准 SSE 文本帧。"""
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def iter_task_sse(
    task: QueueTask,
    ping_interval: float | None = None,
) -> AsyncIterator[str]:
    """订阅调度任务事件并在空闲间隔发送 `: ping` 保活注释帧。"""
    interval = max(1.0, float(ping_interval or config.SSE_PING_INTERVAL))
    sub = task.subscribe()
    pending_next: asyncio.Task[dict[str, Any]] | None = None
    try:
        while True:
            if pending_next is None:
                pending_next = asyncio.create_task(sub.__anext__())
            done, _ = await asyncio.wait({pending_next}, timeout=interval)
            if not done:
                yield ": ping\n\n"
                continue
            try:
                event = pending_next.result()
            except StopAsyncIteration:
                pending_next = None
                break
            pending_next = None
            event_name = str(event.get("type") or "message")
            yield format_sse_event(event_name, event)
    finally:
        if pending_next is not None and not pending_next.done():
            pending_next.cancel()
            await asyncio.gather(pending_next, return_exceptions=True)
        aclose = getattr(sub, "aclose", None)
        if aclose is not None:
            await aclose()


def create_task_sse_response(task: QueueTask) -> StreamingResponse:
    """构造带防缓冲响应头的任务进度 SSE StreamingResponse。"""
    return StreamingResponse(
        iter_task_sse(task),
        media_type="text/event-stream; charset=utf-8",
        headers=SSE_HEADERS,
    )


def pick_upload_account(account_id: int | None = None) -> dict[str, Any]:
    """选择用于独立文件上传接口的可用账号。"""
    if account_id is not None:
        acc = db.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail=f"指定的账号 #{account_id} 不存在")
        if not acc["enabled"]:
            raise HTTPException(status_code=400, detail=f"指定的账号 #{account_id} 已禁用")
        if acc["is_expired"]:
            raise HTTPException(status_code=400, detail=f"指定的账号 #{account_id} Token 已过期")
        return acc

    accounts = [a for a in db.list_accounts(enabled_only=True) if not a.get("is_expired")]
    if not accounts:
        raise HTTPException(
            status_code=503,
            detail="没有可用的启用账号，请先在管理后台添加并启用有效 Token",
        )
    return accounts[0]


async def _wait_task_result(task: QueueTask) -> dict[str, Any]:
    """等待任务结束并将调度/上游异常转换为标准 HTTPException。"""
    try:
        return await task.wait()
    except asyncio.CancelledError as exc:
        raise HTTPException(status_code=499, detail=str(exc) or "任务已取消") from exc
    except PavoUpstreamError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _resolve_openai_ratio(size: str | None, ratio: str | None) -> str:
    if ratio:
        return ratio
    if not size:
        return "1:1"
    s = size.strip().lower()
    if s in _SIZE_TO_RATIO:
        return _SIZE_TO_RATIO[s]
    if ":" in s:
        return s
    return "1:1"


def _resolve_openai_resolution(quality: str | None, resolution: str | None) -> str:
    if resolution:
        return resolution
    if not quality:
        return "hd"
    q = quality.strip().lower()
    if q in ("uhd", "4k"):
        return "uhd"
    if q in ("sd", "standard", "low"):
        return "sd"
    return "hd"


async def _fetch_url_as_b64(url: str) -> str:
    """下载生成结果图片并编码为 Base64 字符串（用于 OpenAI b64_json）。"""
    _, media_proxy = pavo_client.resolve_proxy_urls("")
    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(30.0), "follow_redirects": True}
    if media_proxy:
        kwargs["proxy"] = media_proxy
    async with httpx.AsyncClient(**kwargs) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return base64.b64encode(resp.content).decode("ascii")


def _extract_chat_inputs(body: ChatCompletionRequest) -> tuple[str, list[str | dict[str, Any]], list[str | dict[str, Any]]]:
    """从 OpenAI Chat messages 中提取提示词文本、图片 URL 与音频输入。"""
    system_parts: list[str] = []
    last_user_idx = -1
    for idx, msg in enumerate(body.messages):
        if msg.role == "user":
            last_user_idx = idx
    target_idx = last_user_idx if last_user_idx >= 0 else len(body.messages) - 1

    for idx, msg in enumerate(body.messages):
        if msg.role == "system" and idx < target_idx:
            if isinstance(msg.content, str) and msg.content.strip():
                system_parts.append(msg.content.strip())
            elif isinstance(msg.content, list):
                for part in msg.content:
                    if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                        system_parts.append(str(part["text"]).strip())

    target_msg = body.messages[target_idx]
    text_parts: list[str] = []
    images: list[str | dict[str, Any]] = []
    audios: list[str | dict[str, Any]] = list(body.audios or [])

    if isinstance(target_msg.content, str):
        if target_msg.content.strip():
            text_parts.append(target_msg.content.strip())
    elif isinstance(target_msg.content, list):
        for part in target_msg.content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text" and part.get("text"):
                text_parts.append(str(part["text"]).strip())
            elif ptype in ("image_url", "image"):
                img_val = part.get("image_url") if ptype == "image_url" else part.get("url")
                if isinstance(img_val, dict):
                    u = img_val.get("url")
                    if u:
                        images.append(str(u))
                elif isinstance(img_val, str) and img_val.strip():
                    images.append(img_val.strip())
            elif ptype in ("audio_url", "audio", "input_audio"):
                aud_val = part.get("audio_url") or part.get("input_audio") or part.get("url")
                if isinstance(aud_val, dict) and aud_val.get("url"):
                    audios.append(str(aud_val["url"]))
                elif isinstance(aud_val, str) and aud_val.strip():
                    audios.append(aud_val.strip())

    combined = "\n".join([*system_parts, *text_parts]).strip()
    return combined, images, audios


def _format_chat_markdown(result: dict[str, Any], is_video: bool) -> str:
    """将生成结果格式化为 Markdown 字符串。"""
    lines: list[str] = []
    text = (result.get("text") or "").strip()
    if text:
        lines.append(text)

    if is_video:
        v_urls = result.get("video_urls") or result.get("urls") or []
        thumbs = result.get("thumbnail_urls") or []
        for idx, u in enumerate(v_urls, start=1):
            lines.append(f"[生成视频 {idx}]({u})")
        for idx, t in enumerate(thumbs, start=1):
            lines.append(f"![视频封面 {idx}]({t})")
    else:
        i_urls = result.get("image_urls") or result.get("urls") or []
        for idx, u in enumerate(i_urls, start=1):
            lines.append(f"![生成图片 {idx}]({u})")

    if not lines:
        return "生成完成，但未返回媒体链接。"
    return "\n\n".join(lines)


@router.get("/models", response_model=ModelListResponse)
async def list_models() -> ModelListResponse:
    """列出支持的 Pavo 模型（OpenAI 兼容格式）。"""
    return ModelListResponse(
        data=[
            ModelCard(
                id="agnes-image",
                owned_by="pavo",
                capabilities=["image_generation", "image_editing"],
            ),
            ModelCard(
                id="agnes-video-new-flash",
                owned_by="pavo",
                capabilities=["video_generation", "omni_to_video", "frames_to_video"],
            ),
        ]
    )


@router.post("/files/upload", response_model=FileUploadResponse)
async def upload_file(
    file: UploadFile = File(...),
    account_id: int | None = Form(default=None),
) -> FileUploadResponse:
    """上传本地图片或音频到 Pavo 存储，返回可在生成接口中复用的 {url, meta_data}。"""
    acc = pick_upload_account(account_id)
    data = await file.read()
    main_proxy, media_proxy = pavo_client.resolve_proxy_urls(acc.get("proxy_url", ""))
    try:
        purpose = pavo_client.resolve_upload_purpose(file.filename or "upload.bin", file.content_type)
        res = await pavo_client.upload_media_bytes(
            token=acc["token"],
            data=data,
            filename=file.filename or "upload.bin",
            content_type=file.content_type,
            proxy_url=main_proxy,
            media_proxy_url=media_proxy,
            base_url=pavo_client.resolve_account_base_url(acc),
            purpose=purpose,
        )
    except PavoUpstreamError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return FileUploadResponse(**res)


@router.post("/images/generate")
async def generate_image(body: ImageGenerateRequest) -> Any:
    """Pavo 原生生图接口（支持 stream: true|false）。"""
    scheduler = get_scheduler()
    task = await scheduler.submit_task(
        operation_type="image",
        prompt=body.prompt,
        params={
            "ratio": body.ratio,
            "resolution": body.resolution,
            "images": body.images,
        },
        account_id=body.account_id,
        conversation_id=body.conversation_id,
    )
    if body.stream:
        return create_task_sse_response(task)

    result = await _wait_task_result(task)
    return {
        "task_id": task.task_id,
        "status": "completed",
        "model": task.model,
        **result,
    }


@router.post("/videos/generate")
async def generate_video(body: VideoGenerateRequest) -> Any:
    """Pavo 原生视频生成接口（支持 omni_to_video 与 frames_to_video，支持 stream: true|false）。"""
    if body.mode == "frames_to_video" and not body.images:
        raise HTTPException(
            status_code=400,
            detail="frames_to_video 模式必须传入 images（首帧/尾帧 URL 或对象列表）",
        )

    scheduler = get_scheduler()
    task = await scheduler.submit_task(
        operation_type="video",
        prompt=body.prompt,
        params={
            "mode": body.mode,
            "ratio": body.ratio,
            "duration": body.duration,
            "resolution": body.resolution,
            "sound": body.sound,
            "images": body.images,
            "audios": body.audios,
            "creative_prompt_json": body.creative_prompt_json,
        },
        account_id=body.account_id,
        conversation_id=body.conversation_id,
    )
    if body.stream:
        return create_task_sse_response(task)

    result = await _wait_task_result(task)
    return {
        "task_id": task.task_id,
        "status": "completed",
        "model": task.model,
        **result,
    }


@router.post("/tasks", response_model=TaskSubmitResponse)
async def create_async_task(body: TaskCreateRequest) -> TaskSubmitResponse:
    """提交异步生成任务并立即返回 task_id，适合长视频轮询场景。"""
    if body.operation_type == "video" and body.mode == "frames_to_video" and not body.images:
        raise HTTPException(
            status_code=400,
            detail="frames_to_video 模式必须传入 images（首帧/尾帧 URL 或对象列表）",
        )
    if body.operation_type == "image" and not body.prompt.strip():
        raise HTTPException(status_code=400, detail="生图任务 prompt 不能为空")

    scheduler = get_scheduler()
    params: dict[str, Any] = {
        "ratio": body.ratio if body.operation_type == "video" or body.ratio != "auto" else "9:16",
        "resolution": body.resolution,
        "images": body.images,
    }
    if body.operation_type == "video":
        params.update(
            {
                "mode": body.mode,
                "duration": body.duration,
                "sound": body.sound,
                "audios": body.audios,
                "creative_prompt_json": body.creative_prompt_json,
            }
        )

    task = await scheduler.submit_task(
        operation_type=body.operation_type,
        prompt=body.prompt,
        params=params,
        account_id=body.account_id,
        conversation_id=body.conversation_id,
    )
    return TaskSubmitResponse(
        task_id=task.task_id,
        status=task.status,
        operation_type=task.operation_type,
        model=task.model,
        created_at=task.created_at,
    )


@router.get("/tasks/{task_id}", response_model=TaskStatusResponse)
async def get_async_task(task_id: str) -> TaskStatusResponse:
    """查询指定异步任务的排队/执行状态与生成结果。"""
    task = get_scheduler().get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 不存在")
    return TaskStatusResponse(**task.to_dict())


@router.delete("/tasks/{task_id}", response_model=MessageResponse)
async def cancel_async_task(task_id: str) -> MessageResponse:
    """取消指定排队中或执行中的异步任务。"""
    scheduler = get_scheduler()
    task = scheduler.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 不存在")
    ok = await scheduler.cancel_task(task_id)
    if not ok:
        raise HTTPException(status_code=400, detail=f"任务 {task_id} 已结束，无法取消")
    return MessageResponse(ok=True, message=f"任务 {task_id} 已取消")


@router.post("/images/generations")
async def openai_images_generations(body: OpenAIImageGenerationRequest) -> Any:
    """OpenAI Images API (/v1/images/generations) 兼容接口。"""
    ratio = _resolve_openai_ratio(body.size, body.ratio)
    resolution = _resolve_openai_resolution(body.quality, body.resolution)
    scheduler = get_scheduler()

    if body.stream:
        task = await scheduler.submit_task(
            operation_type="image",
            prompt=body.prompt,
            params={
                "ratio": ratio,
                "resolution": resolution,
                "images": body.images,
            },
        )
        return create_task_sse_response(task)

    tasks = [
        await scheduler.submit_task(
            operation_type="image",
            prompt=body.prompt,
            params={
                "ratio": ratio,
                "resolution": resolution,
                "images": body.images,
            },
        )
        for _ in range(body.n)
    ]
    results = await asyncio.gather(*[_wait_task_result(t) for t in tasks])

    collected_urls: list[str] = []
    for res in results:
        urls = res.get("image_urls") or res.get("urls") or []
        for u in urls:
            if u not in collected_urls:
                collected_urls.append(u)

    selected_urls = collected_urls[: body.n] if collected_urls else []
    data_items: list[dict[str, Any]] = []
    if body.response_format == "b64_json":
        b64_list = await asyncio.gather(*[_fetch_url_as_b64(u) for u in selected_urls])
        for b64 in b64_list:
            data_items.append({"b64_json": b64, "revised_prompt": body.prompt})
    else:
        for u in selected_urls:
            data_items.append({"url": u, "revised_prompt": body.prompt})

    return {
        "created": int(time.time()),
        "data": data_items,
    }


@router.post("/chat/completions")
async def openai_chat_completions(body: ChatCompletionRequest) -> Any:
    """OpenAI Chat Completions (/v1/chat/completions) 兼容接口，支持 stream: true|false。"""
    prompt_text, extracted_images, extracted_audios = _extract_chat_inputs(body)
    if not prompt_text and not extracted_images:
        raise HTTPException(status_code=400, detail="messages 中缺少有效的文本提示词或图片内容")

    is_video = "video" in (body.model or "").lower()
    operation_type = "video" if is_video else "image"
    model_name = "agnes-video-new-flash" if is_video else "agnes-image"

    params: dict[str, Any] = {
        "ratio": body.ratio or ("auto" if is_video else "9:16"),
        "resolution": body.resolution or "hd",
        "images": extracted_images or None,
    }
    if is_video:
        mode = body.mode or "omni_to_video"
        if mode == "frames_to_video" and not extracted_images:
            raise HTTPException(
                status_code=400,
                detail="frames_to_video 模式需要在 messages 中提供图片 URL",
            )
        params.update(
            {
                "mode": mode,
                "duration": body.duration or 4,
                "sound": body.sound,
                "audios": extracted_audios or None,
            }
        )

    scheduler = get_scheduler()
    task = await scheduler.submit_task(
        operation_type=operation_type,
        prompt=prompt_text or "根据参考图生成",
        params=params,
    )

    if not body.stream:
        result = await _wait_task_result(task)
        markdown_content = _format_chat_markdown(result, is_video=is_video)
        return {
            "id": f"chatcmpl-{task.task_id}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": markdown_content,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        }

    async def _stream_chat_sse() -> AsyncIterator[str]:
        interval = max(1.0, float(config.SSE_PING_INTERVAL))
        created_ts = int(time.time())
        cmpl_id = f"chatcmpl-{task.task_id}"
        wait_task = asyncio.create_task(task.wait())
        try:
            while True:
                done, _ = await asyncio.wait({wait_task}, timeout=interval)
                if not done:
                    yield ": ping\n\n"
                    continue
                break

            result = wait_task.result()
            markdown_content = _format_chat_markdown(result, is_video=is_video)

            chunk_role = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_name,
                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
            }
            chunk_content = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_name,
                "choices": [{"index": 0, "delta": {"content": markdown_content}, "finish_reason": None}],
            }
            chunk_end = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_name,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(chunk_role, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps(chunk_content, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps(chunk_end, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        except asyncio.CancelledError as exc:
            err_payload = {"error": {"message": str(exc) or "任务已取消", "type": "cancelled"}}
            yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as exc:
            err_payload = {"error": {"message": str(exc) or "生成失败", "type": "upstream_error"}}
            yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            if not wait_task.done():
                wait_task.cancel()
                await asyncio.gather(wait_task, return_exceptions=True)

    return StreamingResponse(
        _stream_chat_sse(),
        media_type="text/event-stream; charset=utf-8",
        headers=SSE_HEADERS,
    )
