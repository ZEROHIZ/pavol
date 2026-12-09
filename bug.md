# Pavo2API Bug 记录档案

## Bug-001: 测试页面生成中途停在 35%（GenerationStart），队列已显示完成但测试页无结果返回

- **发现时间**：2026-11-30
- **复现现象**：
  在「测试页面」点击「开始生成」后，日志停在 `[07:19:30] 上游事件 GenerationStart`（进度 35%），切到「队列任务」可见该任务（`task_52a8ec35e4f54c96`）已在 24s 完成且状态为「已完成 100%」，但测试页始终未收到/未显示结果，按钮变回「开始生成」。
- **根本原因**：
  1. **切 Tab 主动中断 SSE 流**：`web/js/playground.js` 的 `unmount()` 在用户切出「测试页面」（如切换到「队列任务」查看进度）时，直接调用 `activeAbortCtrl.abort()` 并把 `state.running` 置为 `false`，但后端调度任务并未取消而继续跑完；切回「测试页面」后仅渲染停在 35% 的旧快照，既不继续订阅也没有向后端同步状态。
  2. **非终态断流缺少对账与尾帧刷出**：`playground.js` 的 SSE 读取循环退出前未调用 `decoder.decode()` 刷出尾字节，且流若在收到 `completed` / `error` / `cancelled` 前关闭，未查询后端任务状态或续订 SSE，也没有持久化 `task_id` 以支持页面刷新恢复。
- **修复方案**：
  1. [app/db.py](file:///d:/daima/pavoapi/app/db.py)：新增 `get_log_by_task_id(task_id)`，支持按 `task_id` 查询持久化日志。
  2. [app/routers/admin.py](file:///d:/daima/pavoapi/app/routers/admin.py)：新增 `GET /api/admin/queue/{task_id}`（内存任务不存在时自动回退查询 `request_logs`）与 `GET /api/admin/queue/{task_id}/stream`（复用 `QueueTask.subscribe()` 回放历史事件并续订实时 SSE）。
  3. [web/js/playground.js](file:///d:/daima/pavoapi/web/js/playground.js)：
     - `unmount()` 仅置空 `containerEl`，保持后台 SSE 读取不断流；
     - 持久化当前 `task_id` 到 `sessionStorage`，若 SSE 非终态中断或刷新页面，自动调用 `/api/admin/queue/{task_id}` 对账并按需续订 `/stream`（重复回放事件按序号去重，不重复刷日志）；
     - 刷出 `TextDecoder` 尾字节，并在 `loadAccounts()` 渲染前调用 `syncFormValuesFromDom()` 避免覆盖已输入参数。
- **防退化检查点**：
  - 切出「测试页面」到其他 Tab 再切回，必须实时显示最终进度与生成媒体；
  - 浏览器刷新页面后重新进入「测试页面」，仍能恢复正在运行或刚完成任务的最终结果；
  - 仅用户主动点击「取消任务」时才终止 SSE 与后端任务，不得触发自动重连。


## Bug-002: 上游返回队列满卡片但仍发 AgentEnd 时被误判为「已完成 100%」且引发内部队列雪崩放行

- **发现时间**：2026-12-09
- **复现现象**：
  1. 2 个账号（总并发上限 6）下提交超过 6 个请求时，超出槽位的请求看似未排队，紧接着大量返回；
  2. Pavo 上游返回「系统等待队列已达上限 / 视频处理队列已满」提示并随后发送 `AgentEnd`，未返回任何视频 URL（`video_urls: []`），但任务却显示 `status="completed"`, `progress=100`, `error=""`，请求日志与队列详情中完全看不到错误信息（包括超时与空结果场景）。
- **根本原因**：
  1. [app/pavo_client.py](file:///d:/daima/pavoapi/app/pavo_client.py)：`run_generation_sse` 仅解析 `event: Message` 的 `data.data.content` 与小写 `event: error`，未提取其他未知卡片/提示事件文本，且仅在 `not agent_ended and not urls and not text_chunks` 时才抛错——当上游返回拒单文案后紧跟 `AgentEnd` 时，`urls == []` 被当作成功。
  2. [app/scheduler.py](file:///d:/daima/pavoapi/app/scheduler.py)：
     - 上述假成功在 12~40 秒内释放并发槽位，使内部队列中的后续任务立即涌入上游撞墙并再次假完成；
     - 缺少对上游队列满（429 / 「队列已达上限」）的账号短暂冷却与排队重入逻辑；
     - 重试回队列时只 `publish` 了 `status: "queued"` 而未同步更新 `task.status = "queued"`；失败/超时时未把 `exc.details` 诊断信息写入 `task.result` 与 `request_logs.response_json`。
- **修复方案**：
  1. [app/pavo_client.py](file:///d:/daima/pavoapi/app/pavo_client.py)：全量捕获未知事件/卡片/错误文本，只要 `not urls`（无图片或视频 URL）一律抛出带 `details` 诊断信息的 `PavoUpstreamError`；识别上游队列满关键词返回 `status_code=429, code="upstream_queue_full"`；超时与网络异常同样携带 `details`。
  2. [app/scheduler.py](file:///d:/daima/pavoapi/app/scheduler.py)：为上游队列满增加账号冷却（`PAVO_QUEUE_COOLDOWN_SECONDS`，默认 20s）而不误封禁账号，优先切换其他未冷却账号或回退内部 FIFO 队列等待冷却；重试时同步更新 `task.status = "queued"`；任务最终失败/超时时将完整诊断信息写入 `task.result` 与 `request_logs.response_json`。
  3. [web/js/queue.js](file:///d:/daima/pavoapi/web/js/queue.js)：支持展示 `cooldown_wait` 阶段并在失败任务行直接预览错误摘要。
- **防退化检查点**：
  - 上游返回 `AgentEnd` 但无任何图片/视频 URL 时，绝不能标记为 `completed`，必须记录真实错误与诊断上下文；
  - 2 账号（槽位 6）并发提交 8 个请求时，活跃执行数峰值必须严格 `<= 6`，其余先排队；
  - 遇到上游队列满限流时触发账号短暂冷却与重试，且不触发连续错误封禁；超时（504）同样完整记录诊断信息。
