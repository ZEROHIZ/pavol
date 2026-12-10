"""
Pavo2API 全局配置模块。
核心职责：
1. 从环境变量读取服务监听地址、端口、数据目录、默认管理员凭证、API Key、上游地址与 SSE 保活间隔；
2. 暴露应用版本号（APP_VERSION）、路径常量（BASE_DIR、DATA_DIR、DB_PATH、WEB_DIR）与目录初始化辅助函数。
"""

import os
from pathlib import Path

APP_VERSION: str = "1.2.2"
BASE_DIR: Path = Path(__file__).resolve().parent.parent
WEB_DIR: Path = BASE_DIR / "web"

HOST: str = os.getenv("PAVO_HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT: int = int(os.getenv("PAVO_PORT", "8000"))

_raw_data_dir = os.getenv("PAVO_DATA_DIR", "data").strip() or "data"
DATA_DIR: Path = Path(_raw_data_dir) if Path(_raw_data_dir).is_absolute() else (BASE_DIR / _raw_data_dir)
DB_PATH: Path = DATA_DIR / "pavo.db"

ADMIN_USER: str = os.getenv("PAVO_ADMIN_USER", "admin").strip() or "admin"
ADMIN_PASS: str = os.getenv("PAVO_ADMIN_PASS", "admin123")
API_KEY: str = os.getenv("PAVO_API_KEY", "").strip()

UPSTREAM_BASE_URL: str = (
    os.getenv("PAVO_UPSTREAM_BASE_URL", "https://api.pixa-ai.work/api/v1").strip().rstrip("/")
    or "https://api.pixa-ai.work/api/v1"
)
CN_UPSTREAM_BASE_URL: str = (
    os.getenv("PAVO_CN_UPSTREAM_BASE_URL", "https://api.pavo-ai.cn/api/v1").strip().rstrip("/")
    or "https://api.pavo-ai.cn/api/v1"
)

SSE_PING_INTERVAL: int = max(1, int(os.getenv("PAVO_SSE_PING_INTERVAL", "15")))


def ensure_data_dir() -> Path:
    """确保数据持久化目录存在并返回其 Path 对象。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR
