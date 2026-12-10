"""
Pavo2API 请求与响应数据模型（Pydantic v2）。
核心职责：定义管理后台（/api/admin/*）与公开 API（/v1/*）的全部请求校验与响应序列化结构。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# -------------------- 通用响应 --------------------


class MessageResponse(BaseModel):
    """通用简单结果响应。"""

    ok: bool = True
    message: str = ""


# -------------------- 管理员鉴权 --------------------


class LoginRequest(BaseModel):
    """管理员登录请求。"""

    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)


class LoginResponse(BaseModel):
    """管理员登录响应。"""

    ok: bool = True
    username: str
    session_id: str
    expires_at: float


class AdminUserResponse(BaseModel):
    """当前登录管理员信息响应。"""

    username: str


# -------------------- Token / 账号管理 --------------------


class AccountCreate(BaseModel):
    """新增账号请求。"""

    name: str = Field(default="", max_length=128)
    token: str = Field(..., min_length=10)
    enabled: bool = True
    max_concurrency: int | None = Field(default=None, ge=1, le=100)
    proxy_url: str = Field(default="", max_length=512)
    region: Literal["global", "cn"] = "global"
    conversation_id: str = Field(default="", max_length=128)


class AccountUpdate(BaseModel):
    """编辑账号请求。"""

    name: str | None = Field(default=None, max_length=128)
    token: str | None = Field(default=None, min_length=10)
    enabled: bool | None = None
    max_concurrency: int | None = Field(default=None, ge=0, le=100)
    proxy_url: str | None = Field(default=None, max_length=512)
    region: Literal["global", "cn"] | None = None
    conversation_id: str | None = Field(default=None, max_length=128)
    canvas_project_id: str | None = Field(default=None, max_length=128)


class AccountImportItem(BaseModel):
    """批量导入单项结构。"""

    name: str = ""
    token: str
    enabled: bool = True
    max_concurrency: int | None = None
    proxy_url: str = ""
    region: Literal["global", "cn"] = "global"
    conversation_id: str = ""


class AccountImportRequest(BaseModel):
    """批量导入请求：支持对象列表、JSON 文本或按行分隔的 Token 文本。"""

    items: list[AccountImportItem] | None = None
    raw_text: str | None = None


class AccountOut(BaseModel):
    """后台账号展示模型（Token 脱敏）。"""

    id: int
    name: str
    token_masked: str
    jwt_sub: str
    jwt_exp: int
    is_expired: bool
    enabled: bool
    max_concurrency: int | None
    effective_concurrency: int
    active_concurrency: int = 0
    proxy_url: str
    region: Literal["global", "cn"] = "global"
    conversation_id: str = ""
    conversation_use_count: int = 0
    canvas_project_id: str = ""
    canvas_uuid: str = ""
    canvas_version: int = 0
    canvas_use_count: int = 0
    image_count: int
    video_count: int
    error_count: int
    consecutive_errors: int
    last_error: str
    last_used_at: str
    created_at: str
    updated_at: str


class AccountTestResponse(BaseModel):
    """账号可用性检测结果。"""

    ok: bool
    account_id: int
    status: str
    jwt_sub: str = ""
    jwt_exp: int = 0
    is_expired: bool = False
    conversation_id: str = ""
    latency_ms: float = 0.0
    error: str = ""


# -------------------- 系统配置 --------------------


class SettingsOut(BaseModel):
    """系统配置响应（隐藏密码哈希）。"""

    admin_username: str
    api_key: str
    generation_engine: Literal["canvas", "chat"] = "canvas"
    default_account_concurrency: int
    conversation_max_uses: int = 30
    image_timeout: int
    video_timeout: int
    queue_timeout: int
    max_retries: int
    rotation_mode: str
    error_ban_threshold: int
    proxy_enabled: bool
    proxy_url: str
    media_proxy_enabled: bool


class PasswordUpdateRequest(BaseModel):
    """修改管理员密码请求。"""

    old_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=4, max_length=256)


class ApiKeyUpdateRequest(BaseModel):
    """更新 API Key 请求。"""

    api_key: str = Field(..., min_length=6, max_length=256)


class ProxySettingsUpdateRequest(BaseModel):
    """更新代理配置请求。"""

    proxy_enabled: bool
    proxy_url: str = Field(default="", max_length=512)
    media_proxy_enabled: bool = False


class ProxyTestRequest(BaseModel):
    """测试代理连通性请求。"""

    proxy_url: str = Field(..., min_length=1, max_length=512)


class ProxyTestResponse(BaseModel):
    """测试代理连通性响应。"""

    ok: bool
    latency_ms: float = 0.0
    status_code: int = 0
    message: str = ""


class GenerationSettingsUpdateRequest(BaseModel):
    """更新生成与并发配置请求。"""

    generation_engine: Literal["canvas", "chat"] = "canvas"
    default_account_concurrency: int = Field(..., ge=1, le=100)
    conversation_max_uses: int = Field(default=30, ge=0, le=10000)
    image_timeout: int = Field(..., ge=10, le=7200)
    video_timeout: int = Field(..., ge=10, le=7200)
    queue_timeout: int = Field(..., ge=10, le=7200)
    max_retries: int = Field(..., ge=0, le=20)


class RotationSettingsUpdateRequest(BaseModel):
    """更新 Token 轮询策略请求。"""

    rotation_mode: Literal["least_loaded", "random", "round_robin"]


class ErrorSettingsUpdateRequest(BaseModel):
    """更新错误处理阈值请求。"""

    error_ban_threshold: int = Field(..., ge=0, le=100)


# -------------------- 统计 / 日志 / 队列 --------------------


class DashboardStatsOut(BaseModel):
    """仪表盘 KPI 与调度槽位汇总。"""

    total_tokens: int
    active_tokens: int
    expired_tokens: int
    disabled_tokens: int
    total_images: int
    today_images: int
    total_videos: int
    today_videos: int
    total_errors: int
    today_errors: int
    total_slots: int = 0
    active_tasks: int = 0
    queued_tasks: int = 0


class RequestLogOut(BaseModel):
    """请求日志详情模型。"""

    id: int
    task_id: str
    operation_type: str
    model: str
    account_id: int | None
    account_name: str
    status: str
    progress: int
    status_code: int
    summary: str
    elapsed_seconds: float
    request_json: str
    response_json: str
    error_message: str
    conversation_id: str
    heartbeats: int
    created_at: str


class RequestLogListOut(BaseModel):
    """分页请求日志列表响应。"""

    items: list[RequestLogOut]
    total: int
    limit: int
    offset: int


class QueueTaskOut(BaseModel):
    """队列任务状态模型。"""

    task_id: str
    operation_type: str
    model: str
    status: str
    progress: int
    stage: str
    account_id: int | None = None
    account_name: str = ""
    conversation_id: str = ""
    prompt: str = ""
    heartbeats: int = 0
    retries: int = 0
    token_failovers: int = 0
    error: str = ""
    result: dict[str, Any] | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    elapsed_seconds: float = 0.0


class QueueOverviewOut(BaseModel):
    """队列总览响应。"""

    total_slots: int
    active_tasks: int
    queued_tasks: int
    completed_tasks: int
    tasks: list[QueueTaskOut]


# -------------------- Playground --------------------


class PlaygroundGenerateRequest(BaseModel):
    """后台测试页（Playground）生成请求。"""

    operation_type: Literal["image", "video"] = "image"
    prompt: str = Field(default="", max_length=20000)
    mode: str = "omni_to_video"
    ratio: str = "9:16"
    resolution: str = "hd"
    duration: int = Field(default=4, ge=1, le=60)
    sound: bool = True
    images: list[str | dict[str, Any]] | None = None
    audios: list[str | dict[str, Any]] | None = None
    creative_prompt_json: str | None = None
    account_id: int | None = None


# -------------------- 公开 API (/v1/*) --------------------


class ModelCard(BaseModel):
    """模型信息条目（OpenAI 兼容格式）。"""

    id: str
    object: str = "model"
    created: int = 1735689600
    owned_by: str = "pavo"
    capabilities: list[str] = Field(default_factory=list)


class ModelListResponse(BaseModel):
    """/v1/models 响应。"""

    object: str = "list"
    data: list[ModelCard]


class FileUploadResponse(BaseModel):
    """/v1/files/upload 响应。"""

    url: str
    meta_data: dict[str, Any] = Field(default_factory=dict)


class ImageGenerateRequest(BaseModel):
    """/v1/images/generate 请求。"""

    prompt: str = Field(..., min_length=1, max_length=20000)
    ratio: str = "9:16"
    resolution: str = "hd"
    images: list[str | dict[str, Any]] | None = None
    stream: bool = False
    account_id: int | None = None
    conversation_id: str | None = None


class VideoGenerateRequest(BaseModel):
    """/v1/videos/generate 请求。"""

    prompt: str = Field(default="", max_length=20000)
    mode: Literal["omni_to_video", "frames_to_video"] = "omni_to_video"
    ratio: str = "auto"
    duration: int = Field(default=4, ge=1, le=60)
    resolution: str = "hd"
    sound: bool = True
    images: list[str | dict[str, Any]] | None = None
    audios: list[str | dict[str, Any]] | None = None
    creative_prompt_json: str | None = None
    stream: bool = False
    account_id: int | None = None
    conversation_id: str | None = None


class TaskCreateRequest(BaseModel):
    """/v1/tasks 异步任务提交请求。"""

    operation_type: Literal["image", "video"] = "image"
    prompt: str = Field(default="", max_length=20000)
    mode: Literal["omni_to_video", "frames_to_video"] = "omni_to_video"
    ratio: str = "auto"
    resolution: str = "hd"
    duration: int = Field(default=4, ge=1, le=60)
    sound: bool = True
    images: list[str | dict[str, Any]] | None = None
    audios: list[str | dict[str, Any]] | None = None
    creative_prompt_json: str | None = None
    account_id: int | None = None
    conversation_id: str | None = None


class TaskSubmitResponse(BaseModel):
    """异步任务提交成功响应。"""

    task_id: str
    status: str
    operation_type: str
    model: str
    created_at: str


class TaskStatusResponse(QueueTaskOut):
    """异步任务状态查询响应。"""


class OpenAIImageGenerationRequest(BaseModel):
    """/v1/images/generations OpenAI 兼容生图请求。"""

    model: str = "agnes-image"
    prompt: str = Field(..., min_length=1, max_length=20000)
    n: int = Field(default=1, ge=1, le=4)
    size: str | None = None
    quality: str | None = None
    ratio: str | None = None
    resolution: str | None = None
    response_format: Literal["url", "b64_json"] = "url"
    stream: bool = False
    images: list[str | dict[str, Any]] | None = None


class ChatMessage(BaseModel):
    """OpenAI Chat 消息条目。"""

    role: str
    content: str | list[dict[str, Any]]


class ChatCompletionRequest(BaseModel):
    """/v1/chat/completions OpenAI 兼容聊天生成请求。"""

    model: str = "agnes-image"
    messages: list[ChatMessage] = Field(..., min_length=1)
    stream: bool = False
    ratio: str | None = None
    resolution: str | None = None
    duration: int | None = Field(default=None, ge=1, le=60)
    mode: Literal["omni_to_video", "frames_to_video"] | None = None
    sound: bool = True
    audios: list[str | dict[str, Any]] | None = None
