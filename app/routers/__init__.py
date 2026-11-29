"""
Pavo2API 路由包初始化模块
核心职责：
统一导出管理后台路由（admin）与对外公开接口路由（public_api），供主应用装配挂载。
"""

from .admin import router as admin_router
from .public_api import router as public_api_router

__all__ = ["admin_router", "public_api_router"]
