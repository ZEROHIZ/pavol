"""
Pavo2API 服务启动入口模块。
核心职责：
读取配置中的监听地址与端口，使用 Uvicorn 单 Worker 模式拉起 FastAPI 应用，
并配置长连接保活超时与代理头透传以支持 SSE 流式响应。
"""

import uvicorn

from app import config


def main() -> None:
    """启动 Pavo2API Uvicorn 服务。"""
    uvicorn.run(
        "app.main:app",
        host=config.HOST,
        port=config.PORT,
        workers=1,
        timeout_keep_alive=75,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
