"""
Pavo2API 管理后台路由模块（/api/admin/*）。
核心职责：
1. 提供管理员登录/登出/会话校验（Cookie + X-Admin-Session）；
2. 提供仪表盘统计、Token 账号池 CRUD、状态切换、检测与批量导入导出接口；
3. 提供系统配置管理（密码、API Key、代理与代理测试、并发超时、轮询策略、封禁阈值）；
4. 提供请求日志查询/详情/清空、队列监控/单任务状态与SSE续订/取消/清理与 Playground 媒体上传及 SSE 实时生成测试。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile

from app import config, db, pavo_client
from app.auth import (
    ADMIN_SESSION_COOKIE,
    ADMIN_SESSION_HEADER,
    hash_password,
    require_admin,
    verify_password,
)
from app.pavo_client import PavoUpstreamError
from app.routers.public_api import create_task_sse_response, pick_upload_account
from app.scheduler import get_scheduler
from app.schemas import (
    AccountCreate,
    AccountImportItem,
    AccountOut,
    AccountUpdate,
    AdminUserResponse,
    ApiKeyUpdateRequest,
    DashboardStatsOut,
    ErrorSettingsUpdateRequest,
    FileUploadResponse,
    GenerationSettingsUpdateRequest,
    LoginRequest,
    LoginResponse,
    MessageResponse,
    PasswordUpdateRequest,
    PlaygroundGenerateRequest,
    ProxySettingsUpdateRequest,
    ProxyTestRequest,
    ProxyTestResponse,
    QueueOverviewOut,
    QueueTaskOut,
    RequestLogListOut,
    RequestLogOut,
    RotationSettingsUpdateRequest,
    SettingsOut,
)

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _enrich_account(acc: dict[str, Any]) -> AccountOut:
    """补充账号有效并发上限与当前活跃并发数并转换为 AccountOut。"""
    default_conc = max(1, int(db.get_setting("default_account_concurrency", "3") or "3"))
    conc_map = get_scheduler().get_account_concurrency_map()
    override = acc.get("max_concurrency")
    eff_conc = int(override) if override is not None and int(override) > 0 else default_conc
    return AccountOut(
        id=int(acc["id"]),
        name=str(acc.get("name") or ""),
        token_masked=str(acc.get("token_masked") or ""),
        jwt_sub=str(acc.get("jwt_sub") or ""),
        jwt_exp=int(acc.get("jwt_exp") or 0),
        is_expired=bool(acc.get("is_expired")),
        enabled=bool(acc.get("enabled")),
        max_concurrency=int(override) if override is not None else None,
        effective_concurrency=eff_conc,
        active_concurrency=int(conc_map.get(int(acc["id"]), 0)),
        proxy_url=str(acc.get("proxy_url") or ""),
        region="cn" if str(acc.get("region") or "").strip().lower() == "cn" else "global",
        conversation_id=str(acc.get("conversation_id") or ""),
        conversation_use_count=int(acc.get("conversation_use_count") or 0),
        canvas_project_id=str(acc.get("canvas_project_id") or ""),
        canvas_uuid=str(acc.get("canvas_uuid") or ""),
        canvas_version=int(acc.get("canvas_version") or 0),
        canvas_use_count=int(acc.get("canvas_use_count") or 0),
        image_count=int(acc.get("image_count") or 0),
        video_count=int(acc.get("video_count") or 0),
        error_count=int(acc.get("error_count") or 0),
        consecutive_errors=int(acc.get("consecutive_errors") or 0),
        last_error=str(acc.get("last_error") or ""),
        last_used_at=str(acc.get("last_used_at") or ""),
        created_at=str(acc.get("created_at") or ""),
        updated_at=str(acc.get("updated_at") or ""),
    )


def _parse_import_items(payload: Any) -> list[dict[str, Any]]:
    """兼容前端 {tokens: [...]}、{items: [...]}、{raw_text: '...'} 与纯数组格式的导入请求。"""
    raw_items: list[Any] = []
    raw_text: str | None = None

    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        candidate = payload.get("items") or payload.get("tokens") or payload.get("accounts")
        if isinstance(candidate, list):
            raw_items = candidate
        if isinstance(payload.get("raw_text"), str):
            raw_text = payload["raw_text"]
    else:
        raise HTTPException(status_code=400, detail="无效的导入数据格式")

    if not raw_items and raw_text:
        text = raw_text.strip()
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise HTTPException(status_code=400, detail=f"JSON 解析失败: {exc}") from exc
            if isinstance(parsed, list):
                raw_items = parsed
            elif isinstance(parsed, dict):
                raw_items = parsed.get("items") or parsed.get("tokens") or parsed.get("accounts") or [parsed]
        else:
            for idx, line in enumerate(text.splitlines(), start=1):
                clean = line.strip()
                if not clean:
                    continue
                if "|" in clean:
                    name, tok = clean.split("|", 1)
                    raw_items.append({"name": name.strip(), "token": tok.strip()})
                else:
                    raw_items.append({"name": f"导入账号-{idx}", "token": clean})

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, str):
            normalized.append({"name": "", "token": item})
        elif isinstance(item, dict):
            coerced = dict(item)
            if coerced.get("proxy_url") is None:
                coerced["proxy_url"] = ""
            if coerced.get("name") is None:
                coerced["name"] = ""
            validated = AccountImportItem.model_validate(coerced)
            normalized.append(validated.model_dump())
    return normalized


# -------------------- 登录鉴权 --------------------


@router.post("/login", response_model=LoginResponse)
async def admin_login(body: LoginRequest, response: Response) -> LoginResponse:
    """管理员登录并签发 Cookie 会话。"""
    expected_user = db.get_setting("admin_username", config.ADMIN_USER)
    stored_hash = db.get_setting("admin_password_hash", "")
    if body.username != expected_user or not verify_password(body.password, stored_hash):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    session = db.create_session(expected_user)
    response.set_cookie(
        key=ADMIN_SESSION_COOKIE,
        value=session["session_id"],
        httponly=True,
        samesite="lax",
        path="/",
        max_age=86400 * 7,
    )
    return LoginResponse(
        ok=True,
        username=session["username"],
        session_id=session["session_id"],
        expires_at=session["expires_at"],
    )


@router.post("/logout", response_model=MessageResponse)
async def admin_logout(request: Request, response: Response) -> MessageResponse:
    """注销管理员会话并清除 Cookie。"""
    sid = (
        request.headers.get(ADMIN_SESSION_HEADER, "").strip()
        or request.cookies.get(ADMIN_SESSION_COOKIE, "").strip()
    )
    if sid:
        db.delete_session(sid)
    response.delete_cookie(key=ADMIN_SESSION_COOKIE, path="/")
    return MessageResponse(ok=True, message="已退出登录")


@router.get("/me", response_model=AdminUserResponse)
async def admin_me(session: dict[str, Any] = Depends(require_admin)) -> AdminUserResponse:
    """获取当前已登录管理员信息。"""
    return AdminUserResponse(username=str(session["username"]))


# -------------------- 统计概览 --------------------


@router.get("/stats", response_model=DashboardStatsOut)
async def get_stats(_: dict[str, Any] = Depends(require_admin)) -> DashboardStatsOut:
    """返回仪表盘 KPI 与调度槽位汇总。"""
    stats = db.get_dashboard_stats()
    sched = get_scheduler().get_stats()
    return DashboardStatsOut(
        **stats,
        total_slots=sched["total_slots"],
        active_tasks=sched["active_tasks"],
        queued_tasks=sched["queued_tasks"],
    )


# -------------------- Token / 账号管理 --------------------


@router.get("/tokens", response_model=list[AccountOut])
async def list_tokens(_: dict[str, Any] = Depends(require_admin)) -> list[AccountOut]:
    """获取全部账号列表（Token 脱敏）。"""
    accounts = db.list_accounts()
    return [_enrich_account(acc) for acc in accounts]


@router.post("/tokens", response_model=AccountOut)
async def create_token(
    payload: dict[str, Any] = Body(...),
    _: dict[str, Any] = Depends(require_admin),
) -> AccountOut:
    """新增 Pavo 账号 Token。"""
    coerced = dict(payload)
    if coerced.get("proxy_url") is None:
        coerced["proxy_url"] = ""
    if coerced.get("name") is None:
        coerced["name"] = ""
    body = AccountCreate.model_validate(coerced)

    if db.get_account_by_token(body.token):
        raise HTTPException(status_code=400, detail="该 JWT Token 已存在")

    try:
        acc = db.create_account(
            name=body.name,
            token=body.token,
            enabled=body.enabled,
            max_concurrency=body.max_concurrency,
            proxy_url=body.proxy_url,
            region=body.region,
            conversation_id=body.conversation_id,
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=400, detail="该 JWT Token 已存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    get_scheduler().notify_state_change()
    return _enrich_account(acc)


@router.get("/tokens/export")
async def export_tokens(_: dict[str, Any] = Depends(require_admin)) -> list[dict[str, Any]]:
    """导出全部账号配置 JSON（含完整 Token 以便迁移恢复）。"""
    accounts = db.list_accounts()
    return [
        {
            "name": acc["name"],
            "token": acc["token"],
            "enabled": acc["enabled"],
            "max_concurrency": acc["max_concurrency"],
            "proxy_url": acc["proxy_url"],
            "region": acc.get("region", "global"),
            "conversation_id": acc.get("conversation_id", ""),
        }
        for acc in accounts
    ]


@router.post("/tokens/import")
async def import_tokens(
    payload: Any = Body(...),
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """批量导入账号 Token。"""
    items = _parse_import_items(payload)
    if not items:
        raise HTTPException(status_code=400, detail="未识别到有效的 Token 条目")

    res = db.import_accounts(items)
    get_scheduler().notify_state_change()
    return {
        "ok": True,
        "imported": res["created"],
        "created": res["created"],
        "skipped": res["skipped"],
        "errors": res["errors"],
    }


@router.put("/tokens/{account_id}", response_model=AccountOut)
async def update_token(
    account_id: int,
    body: AccountUpdate,
    _: dict[str, Any] = Depends(require_admin),
) -> AccountOut:
    """更新指定账号配置。"""
    updates: dict[str, Any] = {}
    if "name" in body.model_fields_set and body.name is not None:
        updates["name"] = body.name
    if "token" in body.model_fields_set and body.token is not None:
        updates["token"] = body.token
    if "enabled" in body.model_fields_set and body.enabled is not None:
        updates["enabled"] = body.enabled
    if "max_concurrency" in body.model_fields_set:
        updates["max_concurrency"] = body.max_concurrency
    if "proxy_url" in body.model_fields_set:
        updates["proxy_url"] = body.proxy_url or ""
    if "region" in body.model_fields_set and body.region is not None:
        updates["region"] = body.region
    if "conversation_id" in body.model_fields_set:
        updates["conversation_id"] = (body.conversation_id or "").strip()
    if "canvas_project_id" in body.model_fields_set:
        updates["canvas_project_id"] = (body.canvas_project_id or "").strip()

    try:
        acc = db.update_account(account_id, **updates)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=400, detail="该 JWT Token 已被其他账号占用") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not acc:
        raise HTTPException(status_code=404, detail=f"账号 #{account_id} 不存在")

    get_scheduler().notify_state_change()
    return _enrich_account(acc)


@router.delete("/tokens/{account_id}", response_model=MessageResponse)
async def delete_token(
    account_id: int,
    _: dict[str, Any] = Depends(require_admin),
) -> MessageResponse:
    """删除指定账号。"""
    if not db.delete_account(account_id):
        raise HTTPException(status_code=404, detail=f"账号 #{account_id} 不存在")
    get_scheduler().notify_state_change()
    return MessageResponse(ok=True, message="账号已删除")


@router.post("/tokens/{account_id}/toggle", response_model=AccountOut)
async def toggle_token(
    account_id: int,
    payload: dict[str, Any] | None = Body(default=None),
    _: dict[str, Any] = Depends(require_admin),
) -> AccountOut:
    """切换或设置指定账号的启用状态。"""
    explicit = payload.get("enabled") if isinstance(payload, dict) and "enabled" in payload else None
    acc = db.toggle_account(account_id, enabled=explicit)
    if not acc:
        raise HTTPException(status_code=404, detail=f"账号 #{account_id} 不存在")
    get_scheduler().notify_state_change()
    return _enrich_account(acc)


@router.post("/tokens/{account_id}/test")
async def test_token(
    account_id: int,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """检测指定账号 Token 有效性及上游连通性。"""
    acc = db.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail=f"账号 #{account_id} 不存在")

    main_proxy, _ = pavo_client.resolve_proxy_urls(acc.get("proxy_url", ""))
    res = await pavo_client.test_account(
        acc["token"],
        proxy_url=main_proxy,
        base_url=pavo_client.resolve_account_base_url(acc),
    )
    if res["ok"]:
        update_fields: dict[str, Any] = {"last_error": ""}
        if not acc.get("conversation_id") and res.get("conversation_id"):
            update_fields["conversation_id"] = res["conversation_id"]
            update_fields["conversation_use_count"] = 0
        db.update_account(account_id, **update_fields)
        message = f"Token 检测有效 (延迟 {res['latency_ms']} ms)"
    else:
        err = res.get("error") or "Token 检测失败"
        db.update_account(account_id, last_error=err)
        message = err

    return {
        **res,
        "account_id": account_id,
        "message": message,
    }


# -------------------- 系统配置 --------------------


@router.get("/settings", response_model=SettingsOut)
async def get_settings(_: dict[str, Any] = Depends(require_admin)) -> SettingsOut:
    """获取当前系统配置（不包含密码哈希）。"""
    s = db.get_all_settings()
    return SettingsOut(
        admin_username=s.get("admin_username", config.ADMIN_USER),
        api_key=s.get("api_key", ""),
        generation_engine=(s.get("generation_engine", "canvas") or "canvas") if (s.get("generation_engine", "canvas") in ("canvas", "chat")) else "canvas",
        default_account_concurrency=int(s.get("default_account_concurrency", "3") or "3"),
        conversation_max_uses=int(s.get("conversation_max_uses", "30") or "30"),
        image_timeout=int(s.get("image_timeout", "300") or "300"),
        video_timeout=int(s.get("video_timeout", "1500") or "1500"),
        queue_timeout=int(s.get("queue_timeout", "1800") or "1800"),
        max_retries=int(s.get("max_retries", "3") or "3"),
        rotation_mode=s.get("rotation_mode", "least_loaded") or "least_loaded",
        error_ban_threshold=int(s.get("error_ban_threshold", "3") or "3"),
        proxy_enabled=s.get("proxy_enabled", "false").lower() == "true",
        proxy_url=s.get("proxy_url", ""),
        media_proxy_enabled=s.get("media_proxy_enabled", "false").lower() == "true",
    )


@router.put("/settings/password", response_model=MessageResponse)
async def update_password(
    body: PasswordUpdateRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> MessageResponse:
    """校验旧密码并更新管理员密码。"""
    stored_hash = db.get_setting("admin_password_hash", "")
    if not verify_password(body.old_password, stored_hash):
        raise HTTPException(status_code=400, detail="旧密码不正确")
    db.set_setting("admin_password_hash", hash_password(body.new_password))
    return MessageResponse(ok=True, message="密码修改成功")


@router.put("/settings/api-key")
async def update_api_key(
    body: ApiKeyUpdateRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """更新对外公开接口的 API Key。"""
    new_key = body.api_key.strip()
    db.set_setting("api_key", new_key)
    return {"ok": True, "api_key": new_key, "message": "API Key 已更新"}


@router.put("/settings/proxy", response_model=MessageResponse)
async def update_proxy_settings(
    body: ProxySettingsUpdateRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> MessageResponse:
    """更新出站代理与媒体代理配置。"""
    db.update_settings(
        {
            "proxy_enabled": str(body.proxy_enabled).lower(),
            "proxy_url": body.proxy_url.strip(),
            "media_proxy_enabled": str(body.media_proxy_enabled).lower(),
        }
    )
    return MessageResponse(ok=True, message="代理配置已保存")


@router.post("/settings/proxy/test", response_model=ProxyTestResponse)
async def test_proxy_settings(
    body: ProxyTestRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> ProxyTestResponse:
    """测试代理服务器到上游服务的连通性。"""
    res = await pavo_client.test_proxy(body.proxy_url)
    return ProxyTestResponse(**res)


@router.put("/settings/generation", response_model=MessageResponse)
async def update_generation_settings(
    body: GenerationSettingsUpdateRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> MessageResponse:
    """更新并发上限、超时时间与重试次数配置。"""
    updates = {
        "default_account_concurrency": str(body.default_account_concurrency),
        "image_timeout": str(body.image_timeout),
        "video_timeout": str(body.video_timeout),
        "queue_timeout": str(body.queue_timeout),
        "max_retries": str(body.max_retries),
    }
    if "generation_engine" in body.model_fields_set:
        updates["generation_engine"] = body.generation_engine
    if "conversation_max_uses" in body.model_fields_set:
        updates["conversation_max_uses"] = str(body.conversation_max_uses)
    db.update_settings(updates)
    get_scheduler().notify_state_change()
    return MessageResponse(ok=True, message="生成与并发配置已保存")


@router.put("/settings/rotation", response_model=MessageResponse)
async def update_rotation_settings(
    body: RotationSettingsUpdateRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> MessageResponse:
    """更新多账号 Token 轮询策略。"""
    db.set_setting("rotation_mode", body.rotation_mode)
    return MessageResponse(ok=True, message="轮询配置已保存")


@router.put("/settings/errors", response_model=MessageResponse)
async def update_error_settings(
    body: ErrorSettingsUpdateRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> MessageResponse:
    """更新账号连续错误自动封禁阈值。"""
    db.set_setting("error_ban_threshold", str(body.error_ban_threshold))
    return MessageResponse(ok=True, message="错误处理配置已保存")


# -------------------- 请求日志 --------------------


@router.get("/logs", response_model=RequestLogListOut)
async def list_request_logs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
    operation_type: str | None = Query(default=None),
    search: str | None = Query(default=None),
    _: dict[str, Any] = Depends(require_admin),
) -> RequestLogListOut:
    """分页查询请求执行日志。"""
    items, total = db.list_logs(
        limit=limit,
        offset=offset,
        status=status or None,
        operation_type=operation_type or None,
        search=search or None,
    )
    return RequestLogListOut(
        items=[RequestLogOut(**row) for row in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/logs/{log_id}", response_model=RequestLogOut)
async def get_request_log(
    log_id: int,
    _: dict[str, Any] = Depends(require_admin),
) -> RequestLogOut:
    """获取单条请求日志详情。"""
    row = db.get_log(log_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"日志 #{log_id} 不存在")
    return RequestLogOut(**row)


@router.delete("/logs")
async def delete_request_logs(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """清空全部请求日志。"""
    deleted = db.clear_logs()
    return {"ok": True, "deleted": deleted, "message": f"已清空 {deleted} 条日志"}


# -------------------- 队列任务管理 --------------------


@router.get("/queue", response_model=QueueOverviewOut)
async def get_queue_overview(_: dict[str, Any] = Depends(require_admin)) -> QueueOverviewOut:
    """获取当前并发槽位与队列任务列表。"""
    return QueueOverviewOut(**get_scheduler().get_queue_overview())


@router.get("/queue/{task_id}", response_model=QueueTaskOut)
async def get_queue_task_status(
    task_id: str,
    _: dict[str, Any] = Depends(require_admin),
) -> QueueTaskOut:
    """查询单个任务实时状态；若已从内存清理则回退查询 request_logs。"""
    task = get_scheduler().get_task(task_id)
    if task is not None:
        return QueueTaskOut(**task.to_dict())

    row = db.get_log_by_task_id(task_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 不存在")

    prompt = ""
    try:
        req_obj = json.loads(row.get("request_json") or "{}")
        if isinstance(req_obj, dict):
            prompt = str(req_obj.get("prompt") or "")
    except ValueError:
        prompt = ""

    result_obj: dict[str, Any] | None = None
    try:
        parsed_resp = json.loads(row.get("response_json") or "{}")
        if isinstance(parsed_resp, dict) and parsed_resp:
            result_obj = parsed_resp
    except ValueError:
        result_obj = None

    return QueueTaskOut(
        task_id=str(row["task_id"]),
        operation_type=str(row.get("operation_type") or "image"),
        model=str(row.get("model") or ""),
        status=str(row.get("status") or "completed"),
        progress=int(row.get("progress") or 0),
        stage=str(row.get("status") or "completed"),
        account_id=row.get("account_id"),
        account_name=str(row.get("account_name") or ""),
        conversation_id=str(row.get("conversation_id") or ""),
        prompt=prompt[:200],
        heartbeats=int(row.get("heartbeats") or 0),
        retries=0,
        token_failovers=0,
        error=str(row.get("error_message") or ""),
        result=result_obj,
        created_at=str(row.get("created_at") or ""),
        started_at=str(row.get("created_at") or ""),
        finished_at=str(row.get("created_at") or ""),
        elapsed_seconds=float(row.get("elapsed_seconds") or 0.0),
    )


@router.get("/queue/{task_id}/stream")
async def stream_queue_task(
    task_id: str,
    _: dict[str, Any] = Depends(require_admin),
) -> Any:
    """续订指定任务的实时 SSE 事件流（自动回放历史事件并继续推送至终态）。"""
    task = get_scheduler().get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 不存在或已清理")
    return create_task_sse_response(task)


@router.post("/queue/{task_id}/cancel", response_model=MessageResponse)
async def cancel_queue_task(
    task_id: str,
    _: dict[str, Any] = Depends(require_admin),
) -> MessageResponse:
    """取消指定排队或运行中的任务。"""
    ok = await get_scheduler().cancel_task(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 不存在或已结束")
    return MessageResponse(ok=True, message="任务已取消")


@router.post("/queue/cancel-all")
async def cancel_all_queue_tasks(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """取消全部处于排队等待状态的任务。"""
    cancelled = await get_scheduler().cancel_all_queued()
    return {"ok": True, "cancelled": cancelled, "message": f"已取消 {cancelled} 个排队任务"}


@router.post("/queue/clear-history")
async def clear_queue_history(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """清理内存中已结束的队列历史任务记录。"""
    cleared = get_scheduler().clear_history()
    return {"ok": True, "cleared": cleared, "message": f"已清理 {cleared} 条历史记录"}


# -------------------- Playground 在线测试 --------------------


@router.post("/playground/upload", response_model=FileUploadResponse)
async def playground_upload(
    file: UploadFile = File(...),
    account_id: int | None = Form(default=None),
    _: dict[str, Any] = Depends(require_admin),
) -> FileUploadResponse:
    """Playground 本地媒体上传接口（上传到 Pavo 存储）。"""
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


@router.post("/playground/generate")
async def playground_generate(
    body: PlaygroundGenerateRequest,
    _: dict[str, Any] = Depends(require_admin),
) -> Any:
    """Playground 实时生成测试接口（返回带 `: ping` 保活的 SSE 事件流）。"""
    if body.operation_type == "video" and body.mode == "frames_to_video" and not body.images:
        raise HTTPException(
            status_code=400,
            detail="frames_to_video 模式必须提供首帧/尾帧图片",
        )
    if body.operation_type == "image" and not body.prompt.strip():
        raise HTTPException(status_code=400, detail="生图提示词不能为空")

    params: dict[str, Any] = {
        "ratio": body.ratio,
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

    task = await get_scheduler().submit_task(
        operation_type=body.operation_type,
        prompt=body.prompt,
        params=params,
        account_id=body.account_id,
    )
    return create_task_sse_response(task)
