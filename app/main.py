"""
Pavo2API FastAPI 主应用装配模块。
核心职责：
1. 通过 lifespan 管理数据库初始化与全局任务调度器的启动/优雅关闭；
2. 挂载管理后台路由（/api/admin/*）与对外公开 API 路由（/v1/*）；
3. 提供健康检查接口 /healthz、静态资源目录（/css、/js）及登录页/控制台页面入口。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app import config, db
from app.routers import admin_router, public_api_router
from app.scheduler import get_scheduler


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """应用生命周期钩子：初始化数据库并启停调度器。"""
    db.init_db()
    scheduler = get_scheduler()
    scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()
        db.close_db()


app = FastAPI(
    title="Pavo2API",
    description="Pavo Web API 代理网关与多账号调度管理控制台",
    version=config.APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(admin_router)
app.include_router(public_api_router)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    """容器与负载均衡健康检查接口。"""
    return {"ok": True, "status": "healthy", "version": config.APP_VERSION}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    """避免浏览器默认请求 /favicon.ico 产生 404 控制台报错。"""
    return Response(status_code=204)


app.mount("/css", StaticFiles(directory=str(config.WEB_DIR / "css"), check_dir=False), name="css")
app.mount("/js", StaticFiles(directory=str(config.WEB_DIR / "js"), check_dir=False), name="js")


@app.get("/login")
async def login_page() -> FileResponse:
    """返回管理员登录页面。"""
    return FileResponse(config.WEB_DIR / "login.html")


@app.get("/")
async def index_page() -> FileResponse:
    """返回管理控制台首页。"""
    return FileResponse(config.WEB_DIR / "index.html")
