# Media API Gateway

多账号轮询调度、队列并发控制、带 Web 管理后台与 OpenAI 兼容接口的本地/容器化媒体生成网关服务。

> [!WARNING]
> **安全提醒**：公开上传或推送代码前，**切勿提交包含真实凭据的本地测试脚本、`.env` 或 `data/` 目录**！本项目已在 `.gitignore` 与 `.dockerignore` 中默认排除敏感文件，推送前仍建议执行 `git status` 复核。

---

## 核心特性

- **多账号池与并发调度**：单账号默认并发 3（支持按账号单独覆盖），支持负载优先（`least_loaded`）、随机（`random`）与顺序（`round_robin`）轮询；满载自动进入 FIFO 队列等待，失败自动故障转移与连续错误自动禁用。
- **原生 + OpenAI 兼容接口**：
  - 原生接口：`/v1/images/generate`、`/v1/videos/generate`（全能参考 & 首尾帧模式）、`/v1/tasks` 异步任务提交/查询/取消、`/v1/files/upload`。
  - OpenAI 兼容：`/v1/models`、`/v1/images/generations`、`/v1/chat/completions`（支持文本与图片 URL 解析，支持 `stream: true/false`）。
- **SSE 长连接防断流**：所有流式响应自动设置 `Cache-Control: no-cache, no-transform`、`X-Accel-Buffering: no`，并在排队及生成等待期间定期主动发送 `: ping` 保活帧。
- **Web 管理后台**：内置登录鉴权、Token 池管理（增删改查、导入导出、有效性检测）、系统配置、请求日志、队列监控、在线测试与交互式 API 接口说明。

---

## 一键本地启动

前置要求：Python 3.11+（推荐 3.12）。

```bash
# 1. 创建并激活虚拟环境
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate

# 2. 安装依赖
pip install -r requirements.txt

# 3. 启动服务（默认监听 http://0.0.0.0:8000）
python run.py
```

启动后访问 `http://127.0.0.1:8000`，默认管理员账号 `admin`，默认密码 `admin123`（上线后请在后台「系统配置」中修改）。

---

## Docker 部署

### 一行命令启动（`docker run`）

```bash
docker run -d --name pavo2api --restart unless-stopped -p 8000:8000 -v "$(pwd)/data:/app/data" --add-host=host.docker.internal:host-gateway -e TZ=Asia/Shanghai -e PAVO_DATA_DIR=/app/data -e PAVO_ADMIN_USER=admin -e PAVO_ADMIN_PASS=admin123 -e PAVO_SSE_PING_INTERVAL=15 ghcr.io/zerohiz/pavol:latest
```

> - 本地构建运行时：先执行 `docker build -t media-gateway:latest .`，再将 `<your-image>:latest` 替换为 `media-gateway:latest`。
> - Windows PowerShell：把上面命令中的 `$(pwd)` 替换为 `${PWD}`。
> - 自定义端口、初始密码、API Key、SSE 心跳间隔等环境变量配置示例请查看 [docker-compose.yml](docker-compose.yml)。

### Docker Compose 部署

```bash
# 构建并后台启动
docker compose up -d --build

# 查看运行状态与日志
docker compose ps
docker compose logs -f
```

> [!TIP]
> 在 Docker 容器内如需使用宿主机代理（如 Clash / v2ray），`docker-compose.yml` 与上述 `docker run` 均已配置 `host.docker.internal:host-gateway`，在后台「系统配置 → 代理配置」中填写 `http://host.docker.internal:端口`（或 `socks5://host.docker.internal:端口`）即可。

---

## Nginx / 反向代理长连接防断流配置

视频生成耗时较长，虽然服务端会定时发送 `: ping` 保活，仍建议在 Nginx / 反代层关闭缓冲并调大读写超时：

```nginx
server {
    listen 80;
    server_name api.example.com;

    # 允许上传较大的参考图片/音频
    client_max_body_size 50m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";

        # 关键：关闭代理缓冲与响应缓存，确保 SSE 实时下发
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding on;

        # 关键：拉长长连接读写超时（适配长视频 SSE 生成）
        proxy_connect_timeout 60s;
        proxy_send_timeout 1800s;
        proxy_read_timeout 1800s;
    }
}
```

如果经过 Cloudflare 等 CDN，部分节点仍有 100 秒 HTTP 无响应超时限制，此时建议优先使用异步任务接口（`POST /v1/tasks` 提交 + `GET /v1/tasks/{task_id}` 轮询）。
