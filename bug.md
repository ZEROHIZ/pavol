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

