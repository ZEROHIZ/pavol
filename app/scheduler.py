"""
Pavo2API 任务调度与并发控制模块。
核心职责：
1. 实现单例 TaskScheduler：按单账号默认并发（或账号覆盖并发）分配执行槽位，动态计算总槽位；
2. 支持 least_loaded / random / round_robin 轮询与指定 account_id，满载时进入 FIFO 队列并支持排队超时；
3. 支持单条任务取消、取消全部待执行、清理历史、失败自动切换可用账号重试（记录 token_failovers）与连续失败自动禁用；
4. 为每个 QueueTask 维护事件订阅广播（支持 SSE 订阅与异步结果等待），完成后写入 request_logs 并更新账号计数；
5. 支持双引擎切换：无限画布模式（canvas，默认 30 次自动新建画布，短轮询真并发）与会话模式（chat，每次独立新建会话）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app import db, pavo_client
from app.pavo_client import PavoUpstreamError

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
UPSTREAM_QUEUE_COOLDOWN_SECONDS = max(0.5, float(os.getenv("PAVO_QUEUE_COOLDOWN_SECONDS", "20") or "20"))


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class QueueTask:
    """队列任务状态与事件广播载体。"""

    task_id: str
    operation_type: str  # "image" | "video"
    model: str
    prompt: str
    params: dict[str, Any]
    pinned_account_id: int | None = None
    explicit_conversation_id: str = ""
    conversation_id: str = ""
    status: str = "queued"  # queued | running | completed | failed | cancelled
    progress: int = 0
    stage: str = "queued"
    account_id: int | None = None
    account_name: str = ""
    heartbeats: int = 0
    retries: int = 0
    token_failovers: int = 0
    error: str = ""
    result: dict[str, Any] | None = None
    created_at: str = field(default_factory=_now_iso)
    started_at: str | None = None
    finished_at: str | None = None
    created_mono: float = field(default_factory=time.monotonic)
    started_mono: float | None = None
    finished_mono: float | None = None

    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    done_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    history_events: list[dict[str, Any]] = field(default_factory=list, repr=False)
    subscribers: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set, repr=False)
    _runner: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_mono if self.finished_mono is not None else time.monotonic()
        start = self.started_mono if self.started_mono is not None else self.created_mono
        return round(max(0.0, end - start), 2)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可安全对外返回的任务状态字典。"""
        return {
            "task_id": self.task_id,
            "operation_type": self.operation_type,
            "model": self.model,
            "status": self.status,
            "progress": self.progress,
            "stage": self.stage,
            "account_id": self.account_id,
            "account_name": self.account_name,
            "conversation_id": self.conversation_id,
            "prompt": self.prompt[:200],
            "heartbeats": self.heartbeats,
            "retries": self.retries,
            "token_failovers": self.token_failovers,
            "error": self.error,
            "result": self.result,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": self.elapsed_seconds,
        }

    def publish(self, event: dict[str, Any]) -> None:
        """记录历史事件并向所有订阅者广播。"""
        payload = {"task_id": self.task_id, **event}
        self.history_events.append(payload)
        if len(self.history_events) > 200:
            # 保留首条排队事件与最近事件，控制内存增长
            self.history_events = [self.history_events[0], *self.history_events[-150:]]
        for q in list(self.subscribers):
            q.put_nowait(payload)

    def finish_broadcast(self) -> None:
        """标记任务结束并通知所有 SSE 订阅者关闭流。"""
        self.done_event.set()
        for q in list(self.subscribers):
            q.put_nowait(None)

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """异步迭代任务事件流（先回放历史事件，再实时订阅直至终态）。"""
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        snapshot = list(self.history_events)
        already_done = self.done_event.is_set()
        if not already_done:
            self.subscribers.add(queue)

        try:
            for item in snapshot:
                yield item
            if already_done:
                return
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            self.subscribers.discard(queue)

    async def wait(self, timeout: float | None = None) -> dict[str, Any]:
        """阻塞等待任务完成并返回结果；失败或取消时抛出对应异常。"""
        if timeout is not None:
            await asyncio.wait_for(self.done_event.wait(), timeout=timeout)
        else:
            await self.done_event.wait()

        if self.status == "completed" and self.result is not None:
            return self.result
        if self.status == "cancelled":
            raise asyncio.CancelledError(self.error or "任务已取消")
        raise PavoUpstreamError(self.error or "任务执行失败", status_code=502, retryable=False)


class TaskScheduler:
    """Pavo2API 账号池与 FIFO 队列调度器（全局单例）。"""

    def __init__(self) -> None:
        self._tasks: dict[str, QueueTask] = {}
        self._waiting_queue: deque[str] = deque()
        self._in_flight_by_account: dict[int, int] = {}
        self._account_cooldown_until: dict[int, float] = {}
        self._conv_locks: dict[int, asyncio.Lock] = {}
        self._canvas_tidy_countdown: dict[int, int] = {}
        self._rr_cursor: int = 0
        self._condition: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _get_condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._condition is None or self._loop is not loop:
            self._condition = asyncio.Condition()
            self._loop = loop
        return self._condition

    def start(self) -> None:
        """在当前运行事件循环初始化调度原语。"""
        self._get_condition()

    async def stop(self) -> None:
        """关闭调度器并取消所有未完成任务。"""
        for task in list(self._tasks.values()):
            if task.status not in TERMINAL_STATUSES:
                task.cancel_event.set()
                if task._runner and not task._runner.done():
                    task._runner.cancel()
        cond = self._condition
        if cond is not None:
            async with cond:
                cond.notify_all()

    def notify_state_change(self) -> None:
        """账号或配置变更时唤醒等待队列重新检查可用槽位。"""
        if self._condition is None or self._loop is None or self._loop.is_closed():
            return

        async def _wake() -> None:
            async with self._condition:  # type: ignore[union-attr]
                self._condition.notify_all()  # type: ignore[union-attr]

        try:
            running = asyncio.get_running_loop()
            if running is self._loop:
                running.create_task(_wake())
            else:
                self._loop.call_soon_threadsafe(lambda: self._loop.create_task(_wake()))  # type: ignore[union-attr]
        except RuntimeError:
            self._loop.call_soon_threadsafe(lambda: self._loop.create_task(_wake()))

    def _get_effective_concurrency(self, account: dict[str, Any], default_conc: int) -> int:
        override = account.get("max_concurrency")
        if override is not None and int(override) > 0:
            return int(override)
        return max(1, default_conc)

    def _get_eligible_accounts(self) -> list[dict[str, Any]]:
        """返回所有已启用且未过期的账号列表。"""
        accounts = db.list_accounts(enabled_only=True)
        return [acc for acc in accounts if not acc.get("is_expired")]

    def get_total_slots(self) -> int:
        """计算当前所有启用且未过期账号的有效并发槽位总和。"""
        default_conc = max(1, int(db.get_setting("default_account_concurrency", "3") or "3"))
        return sum(self._get_effective_concurrency(acc, default_conc) for acc in self._get_eligible_accounts())

    def get_account_concurrency_map(self) -> dict[int, int]:
        """返回各账号当前的活跃并发计数快照 {account_id: active_count}。"""
        return dict(self._in_flight_by_account)

    def get_stats(self) -> dict[str, int]:
        """返回供仪表盘展示的槽位与任务数汇总。"""
        active_tasks = sum(1 for t in self._tasks.values() if t.status == "running")
        queued_tasks = sum(1 for t in self._tasks.values() if t.status == "queued")
        completed_tasks = sum(1 for t in self._tasks.values() if t.status in TERMINAL_STATUSES)
        return {
            "total_slots": self.get_total_slots(),
            "active_tasks": active_tasks,
            "queued_tasks": queued_tasks,
            "completed_tasks": completed_tasks,
        }

    def get_task(self, task_id: str) -> QueueTask | None:
        return self._tasks.get(task_id)

    def list_tasks(self) -> list[dict[str, Any]]:
        """返回任务列表（优先排队与运行中，其次最近历史，按创建时间倒序）。"""
        tasks = list(self._tasks.values())
        tasks.sort(key=lambda t: t.created_mono, reverse=True)
        return [t.to_dict() for t in tasks]

    def get_queue_overview(self) -> dict[str, Any]:
        stats = self.get_stats()
        return {
            **stats,
            "tasks": self.list_tasks(),
        }

    def _select_account_unlocked(
        self,
        pinned_account_id: int | None,
        excluded_ids: set[int],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """
        选择当前可用账号并占用一个并发槽位。
        返回 (selected_account, fatal_error_message)。
        若无致命错误但全部账号满载，返回 (None, None) 表示继续排队等待。
        """
        default_conc = max(1, int(db.get_setting("default_account_concurrency", "3") or "3"))
        rotation_mode = db.get_setting("rotation_mode", "least_loaded") or "least_loaded"

        now_mono = time.monotonic()
        if pinned_account_id is not None:
            acc = db.get_account(pinned_account_id)
            if not acc:
                return None, f"指定的账号 #{pinned_account_id} 不存在"
            if not acc["enabled"]:
                return None, f"指定的账号 {acc['name']} (#{pinned_account_id}) 已禁用"
            if acc["is_expired"]:
                return None, f"指定的账号 {acc['name']} (#{pinned_account_id}) Token 已过期"
            if self._account_cooldown_until.get(int(acc["id"]), 0.0) > now_mono:
                return None, None
            max_conc = self._get_effective_concurrency(acc, default_conc)
            in_flight = self._in_flight_by_account.get(acc["id"], 0)
            if in_flight < max_conc:
                return acc, None
            return None, None

        eligible = self._get_eligible_accounts()
        if not eligible:
            return None, "没有可用的启用账号，请先在 Token 管理中添加或启用有效 Token"

        # 优先选择本次任务尚未失败过且未处于上游队列冷却期的账号
        candidates_pool = [acc for acc in eligible if acc["id"] not in excluded_ids]
        if not candidates_pool:
            return None, None

        non_cooled = [
            acc for acc in candidates_pool
            if self._account_cooldown_until.get(int(acc["id"]), 0.0) <= now_mono
        ]
        if not non_cooled:
            return None, None

        available: list[tuple[dict[str, Any], int, int]] = []
        for acc in non_cooled:
            max_conc = self._get_effective_concurrency(acc, default_conc)
            in_flight = self._in_flight_by_account.get(acc["id"], 0)
            if in_flight < max_conc:
                available.append((acc, in_flight, max_conc))

        if not available:
            return None, None

        if rotation_mode == "random":
            chosen = random.choice(available)[0]
        elif rotation_mode == "round_robin":
            n = len(available)
            idx = self._rr_cursor % n
            chosen = available[idx][0]
            self._rr_cursor += 1
        else:
            # least_loaded: 优先负载率最低、其次当前并发最少、再次最近使用最早
            available.sort(
                key=lambda item: (
                    item[1] / item[2],
                    item[1],
                    item[0].get("last_used_at") or "",
                    item[0]["id"],
                )
            )
            chosen = available[0][0]

        return chosen, None

    async def _acquire_slot(
        self,
        task: QueueTask,
        excluded_ids: set[int],
        queue_deadline: float,
    ) -> dict[str, Any]:
        """FIFO 排队等待并获取一个账号并发槽位。"""
        cond = self._get_condition()
        if task.task_id not in self._waiting_queue:
            self._waiting_queue.append(task.task_id)

        async with cond:
            while True:
                if task.cancel_event.is_set():
                    self._remove_from_waiting(task.task_id)
                    raise asyncio.CancelledError("任务已取消")

                # FIFO：仅当排在队头（或前方任务是固定不同账号等但为严格 FIFO 公平性仅检查排在前面的队列位置）
                # 允许当队头或者前面有指定特定账号无法启动时跳过被阻塞的指定账号任务
                is_my_turn = self._is_eligible_in_fifo(task.task_id, task.pinned_account_id)
                if is_my_turn:
                    acc, fatal_err = self._select_account_unlocked(task.pinned_account_id, excluded_ids)
                    if fatal_err:
                        self._remove_from_waiting(task.task_id)
                        raise PavoUpstreamError(fatal_err, status_code=503, retryable=False)
                    if acc is not None:
                        acc_id = int(acc["id"])
                        self._in_flight_by_account[acc_id] = self._in_flight_by_account.get(acc_id, 0) + 1
                        self._remove_from_waiting(task.task_id)
                        cond.notify_all()
                        return acc

                remaining = queue_deadline - time.monotonic()
                if remaining <= 0:
                    self._remove_from_waiting(task.task_id)
                    raise PavoUpstreamError("任务排队等待超时", status_code=504, retryable=False)

                try:
                    await asyncio.wait_for(cond.wait(), timeout=min(remaining, 2.0))
                except TimeoutError:
                    continue

    def _is_eligible_in_fifo(self, task_id: str, pinned_account_id: int | None) -> bool:
        """判断当前任务在 FIFO 队列中是否可尝试取槽（避免被前面绑定已满账号的任务永久阻塞）。"""
        for queued_id in self._waiting_queue:
            if queued_id == task_id:
                return True
            other = self._tasks.get(queued_id)
            if other is None or other.cancel_event.is_set() or other.status in TERMINAL_STATUSES:
                continue
            # 若前方存在同为非固定账号（或同账号）的活跃排队任务，保持严格 FIFO
            if other.pinned_account_id is None or other.pinned_account_id == pinned_account_id:
                return False
        return True

    def _remove_from_waiting(self, task_id: str) -> None:
        try:
            self._waiting_queue.remove(task_id)
        except ValueError:
            pass

    async def _release_slot(self, account_id: int) -> None:
        cond = self._get_condition()
        async with cond:
            cur = self._in_flight_by_account.get(account_id, 0)
            if cur <= 1:
                self._in_flight_by_account.pop(account_id, None)
            else:
                self._in_flight_by_account[account_id] = cur - 1
            cond.notify_all()

    async def submit_task(
        self,
        operation_type: str,
        prompt: str,
        params: dict[str, Any] | None = None,
        account_id: int | None = None,
        conversation_id: str | None = None,
    ) -> QueueTask:
        """提交生成任务到调度队列，立即返回 QueueTask 实例。"""
        self._get_condition()
        op = "video" if operation_type in ("video", "omni_to_video", "frames_to_video") else "image"
        model = "agnes-video-new-flash" if op == "video" else "agnes-image"
        task_id = f"task_{uuid.uuid4().hex[:16]}"
        clean_params = dict(params or {})

        task = QueueTask(
            task_id=task_id,
            operation_type=op,
            model=model,
            prompt=prompt,
            params=clean_params,
            pinned_account_id=account_id,
            explicit_conversation_id=(conversation_id or "").strip(),
            conversation_id=(conversation_id or "").strip(),
        )
        self._tasks[task_id] = task
        self._waiting_queue.append(task_id)
        task.publish(
            {
                "type": "queued",
                "status": "queued",
                "stage": "queued",
                "progress": 0,
                "queue_position": len(self._waiting_queue),
            }
        )

        # 启动后台执行协程
        task._runner = asyncio.create_task(self._run_task(task))
        return task

    def _get_conv_lock(self, account_id: int) -> asyncio.Lock:
        lock = self._conv_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._conv_locks[account_id] = lock
        return lock

    @staticmethod
    def _extract_raw_media_urls(items: list[Any] | None) -> list[str]:
        urls: list[str] = []
        for item in items or []:
            if isinstance(item, str):
                urls.append(item.strip())
            elif isinstance(item, dict):
                urls.append(str(item.get("url") or "").strip())
            else:
                urls.append("")
        return urls

    async def _submit_canvas_locked(
        self,
        task: QueueTask,
        account: dict[str, Any],
        main_proxy: str | None,
        resolved_images: list[dict[str, Any]],
        resolved_audios: list[dict[str, Any]],
        raw_image_urls: list[str] | None = None,
        raw_audio_urls: list[str] | None = None,
    ) -> tuple[str, str]:
        """在账号锁内完成画布项目获取/新建、/nodes/batch 写图与 /generation/create 提交，随后立刻放锁以便并发轮询。"""
        acc_id = int(account["id"])
        raw_max_uses = db.get_setting("conversation_max_uses", "30")
        max_uses = max(0, int("30" if raw_max_uses == "" else raw_max_uses))
        acc_base_url = pavo_client.resolve_account_base_url(account)
        lock = self._get_conv_lock(acc_id)

        async with lock:
            for attempt in range(3):
                fresh = db.get_account(acc_id) or account
                acc_base_url = pavo_client.resolve_account_base_url(fresh)
                project_id = (fresh.get("canvas_project_id") or "").strip()
                canvas_uuid = (fresh.get("canvas_uuid") or "").strip()
                version = int(fresh.get("canvas_version") or 0)
                use_count = int(fresh.get("canvas_use_count") or 0)

                if not project_id or not canvas_uuid or (max_uses > 0 and use_count >= max_uses):
                    task.stage = "creating_conversation"
                    task.progress = max(task.progress, 15)
                    created = await pavo_client.create_canvas_project(
                        token=account["token"],
                        title="Pavo2API Canvas",
                        proxy_url=main_proxy,
                        base_url=acc_base_url,
                    )
                    project_id = created["project_id"]
                    canvas_uuid = created["canvas_uuid"]
                    version = int(created.get("version") or 0)
                    use_count = 0
                    db.update_account(
                        acc_id,
                        canvas_project_id=project_id,
                        canvas_uuid=canvas_uuid,
                        canvas_version=version,
                        canvas_use_count=0,
                    )

                gen_node_key, batch_payload = pavo_client.build_canvas_batch_payload(
                    canvas_uuid=canvas_uuid,
                    version=version,
                    operation_type=task.operation_type,
                    prompt=task.prompt,
                    ratio=str(task.params.get("ratio") or ("auto" if task.operation_type == "video" else "9:16")),
                    resolution=str(task.params.get("resolution") or "hd"),
                    duration=int(task.params.get("duration") or 4),
                    sound=bool(task.params.get("sound", True)),
                    mode=str(task.params.get("mode") or "omni_to_video"),
                    images=resolved_images,
                    audios=resolved_audios,
                    creative_prompt_json=task.params.get("creative_prompt_json"),
                    slot_index=use_count,
                    raw_image_urls=raw_image_urls,
                    raw_audio_urls=raw_audio_urls,
                )

                try:
                    next_ver = await pavo_client.submit_canvas_batch(
                        token=account["token"],
                        project_id=project_id,
                        batch_payload=batch_payload,
                        proxy_url=main_proxy,
                        base_url=acc_base_url,
                    )
                    gen_res = await pavo_client.create_canvas_generation(
                        token=account["token"],
                        project_id=project_id,
                        canvas_uuid=canvas_uuid,
                        node_key=gen_node_key,
                        proxy_url=main_proxy,
                        base_url=acc_base_url,
                    )
                except PavoUpstreamError as exc:
                    if exc.code == "canvas_version_conflict" and attempt == 0:
                        try:
                            detail = await pavo_client.get_canvas_project_detail(
                                token=account["token"],
                                project_id=project_id,
                                proxy_url=main_proxy,
                                base_url=acc_base_url,
                            )
                            db.update_account(
                                acc_id,
                                canvas_version=int(detail["version"]),
                                canvas_uuid=detail["canvas_uuid"] or canvas_uuid,
                            )
                            continue
                        except PavoUpstreamError as detail_exc:
                            if detail_exc.code != "canvas_not_found":
                                raise
                    if exc.code == "canvas_not_found" or (exc.code == "canvas_version_conflict" and attempt <= 1):
                        db.update_account(
                            acc_id,
                            canvas_project_id="",
                            canvas_uuid="",
                            canvas_version=0,
                            canvas_use_count=0,
                        )
                        continue
                    raise

                final_ver = int(gen_res["version"]) if gen_res.get("version") is not None else next_ver
                db.update_account(
                    acc_id,
                    canvas_project_id=project_id,
                    canvas_uuid=canvas_uuid,
                    canvas_version=final_ver,
                    canvas_use_count=use_count + 1,
                )
                task.conversation_id = project_id
                return project_id, gen_res["task_id"]

            raise PavoUpstreamError("画布节点提交失败（版本冲突重试耗尽）", status_code=502, retryable=True)

    async def _maybe_tidy_canvas(
        self,
        account: dict[str, Any],
        project_id: str,
        main_proxy: str | None,
    ) -> None:
        """每 1~3 次成功生成后自动整理一次画布节点排版，避免长期复用产生堆积。"""
        acc_id = int(account["id"])
        remaining = self._canvas_tidy_countdown.get(acc_id)
        if remaining is None:
            remaining = random.randint(1, 3)
        remaining -= 1
        if remaining > 0:
            self._canvas_tidy_countdown[acc_id] = remaining
            return
        self._canvas_tidy_countdown[acc_id] = random.randint(1, 3)

        lock = self._get_conv_lock(acc_id)
        try:
            async with lock:
                fresh = db.get_account(acc_id) or account
                if (fresh.get("canvas_project_id") or "").strip() != project_id:
                    return
                res = await pavo_client.tidy_canvas_layout(
                    token=fresh.get("token") or account["token"],
                    project_id=project_id,
                    proxy_url=main_proxy,
                    base_url=pavo_client.resolve_account_base_url(fresh),
                )
                if res.get("version") is not None:
                    db.update_account(acc_id, canvas_version=int(res["version"]))
        except Exception as exc:
            logger.warning("整理画布失败 (account_id=%s, project_id=%s): %s", acc_id, project_id, exc)

    async def _execute_attempt(
        self,
        task: QueueTask,
        account: dict[str, Any],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """在已锁定槽位的单个账号上执行一次完整上游请求（支持 canvas 与 chat 双引擎）。"""
        token = account["token"]
        acc_id = int(account["id"])
        acc_base_url = pavo_client.resolve_account_base_url(account)
        main_proxy, media_proxy = pavo_client.resolve_proxy_urls(account.get("proxy_url", ""))
        engine = (db.get_setting("generation_engine", "canvas") or "canvas").strip().lower()
        is_canvas = engine == "canvas"

        images_input = task.params.get("images")
        audios_input = task.params.get("audios")
        raw_image_urls = self._extract_raw_media_urls(images_input)
        raw_audio_urls = self._extract_raw_media_urls(audios_input)

        resolved_images: list[dict[str, Any]] = []
        resolved_audios: list[dict[str, Any]] = []

        if images_input or audios_input:
            task.stage = "uploading"
            task.progress = max(task.progress, 10)
            task.publish(
                {
                    "type": "status",
                    "status": "running",
                    "stage": "uploading",
                    "progress": task.progress,
                    "account_id": account["id"],
                    "account_name": account["name"],
                }
            )
            if images_input:
                resolved_images = await pavo_client.resolve_media_list(
                    token=token,
                    items=images_input,
                    default_mime="image/jpeg",
                    prefix="image",
                    proxy_url=main_proxy,
                    media_proxy_url=media_proxy,
                    base_url=acc_base_url,
                    purpose="ugc_image" if is_canvas else "chat_attachment",
                )
            if audios_input:
                resolved_audios = await pavo_client.resolve_media_list(
                    token=token,
                    items=audios_input,
                    default_mime="audio/mpeg",
                    prefix="audio",
                    proxy_url=main_proxy,
                    media_proxy_url=media_proxy,
                    base_url=acc_base_url,
                    purpose="ugc_audio" if is_canvas else "chat_attachment",
                )

        async def _on_progress(evt: dict[str, Any]) -> None:
            etype = evt.get("type")
            if etype == "canvas_progress":
                task.heartbeats = int(evt.get("heartbeats", task.heartbeats + 1))
                pct = int(evt.get("progress") or 0)
                task.progress = max(task.progress, min(95, pct))
                task.publish(
                    {
                        **evt,
                        "type": "heartbeat",
                        "status": task.status,
                        "stage": task.stage,
                        "progress": task.progress,
                        "account_id": account["id"],
                        "account_name": account["name"],
                    }
                )
                return
            if etype == "heartbeat":
                task.heartbeats = int(evt.get("heartbeats", task.heartbeats + 1))
                # 平滑推进进度至最多 90%
                task.progress = min(90, max(task.progress, 30 + task.heartbeats * 3))
            elif etype == "generation_success":
                task.progress = 95
                task.stage = "finalizing"
            elif etype == "generationstart":
                task.progress = max(task.progress, 35)
            task.publish(
                {
                    **evt,
                    "status": task.status,
                    "stage": task.stage,
                    "progress": task.progress,
                    "account_id": account["id"],
                    "account_name": account["name"],
                }
            )

        if is_canvas:
            project_id, canvas_task_id = await self._submit_canvas_locked(
                task=task,
                account=account,
                main_proxy=main_proxy,
                resolved_images=resolved_images,
                resolved_audios=resolved_audios,
                raw_image_urls=raw_image_urls,
                raw_audio_urls=raw_audio_urls,
            )
            task.stage = "generating"
            task.progress = max(task.progress, 20)
            task.publish(
                {
                    "type": "status",
                    "status": "running",
                    "stage": "generating",
                    "progress": task.progress,
                    "conversation_id": project_id,
                    "canvas_task_id": canvas_task_id,
                    "account_id": account["id"],
                    "account_name": account["name"],
                }
            )
            try:
                result = await pavo_client.poll_canvas_generation(
                    token=token,
                    task_id=canvas_task_id,
                    operation_type=task.operation_type,
                    model=task.model,
                    mode=str(task.params.get("mode") or ("omni_to_video" if task.operation_type == "video" else "generate_image")),
                    project_id=project_id,
                    timeout_seconds=timeout_seconds,
                    proxy_url=main_proxy,
                    base_url=acc_base_url,
                    on_progress=_on_progress,
                    cancel_event=task.cancel_event,
                )
            except PavoUpstreamError as exc:
                if exc.status_code == 404 or exc.code == "canvas_not_found":
                    db.update_account(
                        acc_id,
                        canvas_project_id="",
                        canvas_uuid="",
                        canvas_version=0,
                        canvas_use_count=0,
                    )
                    task.conversation_id = ""
                raise
            await self._maybe_tidy_canvas(account, project_id, main_proxy)
            return result

        # 会话模式 (chat)：每次请求均使用独立新建会话（除非调用方显式指定 conversation_id）
        if task.explicit_conversation_id:
            conv_id = task.explicit_conversation_id
        else:
            task.stage = "creating_conversation"
            task.progress = max(task.progress, 15)
            conv_id = await pavo_client.create_conversation(
                token=token,
                title_text=task.prompt[:40] or "Pavo2API",
                proxy_url=main_proxy,
                base_url=acc_base_url,
            )
        task.conversation_id = conv_id

        if task.operation_type == "video":
            payload = pavo_client.build_video_payload(
                prompt=task.prompt,
                conversation_id=conv_id,
                duration=int(task.params.get("duration") or 4),
                mode=str(task.params.get("mode") or "omni_to_video"),
                ratio=str(task.params.get("ratio") or "auto"),
                resolution=str(task.params.get("resolution") or "hd"),
                sound=bool(task.params.get("sound", True)),
                images=resolved_images,
                audios=resolved_audios,
                creative_prompt_json=task.params.get("creative_prompt_json"),
                raw_image_urls=raw_image_urls,
                raw_audio_urls=raw_audio_urls,
            )
        else:
            payload = pavo_client.build_image_payload(
                prompt=task.prompt,
                conversation_id=conv_id,
                ratio=str(task.params.get("ratio") or "9:16"),
                resolution=str(task.params.get("resolution") or "hd"),
                images=resolved_images or None,
            )

        task.stage = "generating"
        task.progress = max(task.progress, 25)
        task.publish(
            {
                "type": "status",
                "status": "running",
                "stage": "generating",
                "progress": task.progress,
                "conversation_id": conv_id,
                "account_id": account["id"],
                "account_name": account["name"],
            }
        )

        return await pavo_client.run_generation_sse(
            token=token,
            payload=payload,
            timeout_seconds=timeout_seconds,
            proxy_url=main_proxy,
            base_url=acc_base_url,
            on_progress=_on_progress,
            cancel_event=task.cancel_event,
        )

    async def _run_task(self, task: QueueTask) -> None:
        """任务调度主生命周期：排队 -> 取槽执行 -> 失败切换重试 -> 写日志。"""
        settings = db.get_all_settings()
        queue_timeout = max(10, int(settings.get("queue_timeout", "1800") or "1800"))
        max_retries = max(0, int(settings.get("max_retries", "3") or "3"))
        error_ban_threshold = max(0, int(settings.get("error_ban_threshold", "3") or "3"))
        if task.operation_type == "video":
            exec_timeout = max(10, int(settings.get("video_timeout", "1500") or "1500"))
        else:
            exec_timeout = max(10, int(settings.get("image_timeout", "300") or "300"))

        queue_deadline = time.monotonic() + queue_timeout
        failed_account_ids: set[int] = set()
        last_error = ""
        last_status_code = 502
        last_diagnostic: dict[str, Any] | None = None

        try:
            while True:
                if task.cancel_event.is_set():
                    raise asyncio.CancelledError("任务已取消")

                account = await self._acquire_slot(task, failed_account_ids, queue_deadline)
                acc_id = int(account["id"])
                task.account_id = acc_id
                task.account_name = account["name"]
                if task.started_at is None:
                    task.started_at = _now_iso()
                    task.started_mono = time.monotonic()
                task.status = "running"

                try:
                    result = await self._execute_attempt(task, account, exec_timeout)
                    # 执行成功
                    task.result = result
                    task.status = "completed"
                    task.stage = "completed"
                    task.progress = 100
                    task.finished_at = _now_iso()
                    task.finished_mono = time.monotonic()

                    db.record_account_success(acc_id, task.operation_type)
                    self._write_log(task, status_code=200)
                    task.publish(
                        {
                            "type": "completed",
                            "status": "completed",
                            "stage": "completed",
                            "progress": 100,
                            "result": result,
                            "elapsed_seconds": task.elapsed_seconds,
                            "account_id": acc_id,
                            "account_name": account["name"],
                        }
                    )
                    task.finish_broadcast()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_error = str(exc)
                    last_status_code = exc.status_code if isinstance(exc, PavoUpstreamError) else 500
                    retryable = exc.retryable if isinstance(exc, PavoUpstreamError) else True
                    is_queue_full = isinstance(exc, PavoUpstreamError) and (
                        exc.code == "upstream_queue_full" or exc.status_code == 429
                    )

                    if isinstance(exc, PavoUpstreamError) and exc.details:
                        last_diagnostic = {
                            **exc.details,
                            "error": last_error,
                            "status_code": last_status_code,
                            "retries": task.retries,
                            "token_failovers": task.token_failovers,
                        }
                    else:
                        last_diagnostic = {
                            "conversation_id": task.conversation_id,
                            "model": task.model,
                            "heartbeats": task.heartbeats,
                            "error": last_error,
                            "status_code": last_status_code,
                            "retries": task.retries,
                            "token_failovers": task.token_failovers,
                        }

                    if is_queue_full:
                        # 上游队列已满属于临时限流：进入短暂冷却，不累计连续失败封禁账号
                        self._account_cooldown_until[acc_id] = time.monotonic() + UPSTREAM_QUEUE_COOLDOWN_SECONDS
                        db.update_account(acc_id, last_error=last_error[:500])

                        if task.retries < max_retries:
                            now_mono = time.monotonic()
                            eligible_accounts = self._get_eligible_accounts()
                            has_ready_other = (
                                task.pinned_account_id is None
                                and any(
                                    a["id"] != acc_id
                                    and a["id"] not in failed_account_ids
                                    and self._account_cooldown_until.get(int(a["id"]), 0.0) <= now_mono
                                    for a in eligible_accounts
                                )
                            )
                            task.retries += 1
                            if has_ready_other:
                                failed_account_ids.add(acc_id)
                                task.token_failovers += 1
                                task.conversation_id = ""
                                task.explicit_conversation_id = ""
                                task.status = "queued"
                                task.stage = "retrying"
                            else:
                                # 无立即可用的未冷却其他账号：回退到内部队列等待冷却期结束后重试
                                failed_account_ids.discard(acc_id)
                                task.status = "queued"
                                task.stage = "cooldown_wait"
                            task.publish(
                                {
                                    "type": "retry",
                                    "status": task.status,
                                    "stage": task.stage,
                                    "progress": task.progress,
                                    "retries": task.retries,
                                    "token_failovers": task.token_failovers,
                                    "error": last_error,
                                    "failed_account_id": acc_id,
                                }
                            )
                            continue
                        raise PavoUpstreamError(
                            last_error,
                            status_code=last_status_code,
                            retryable=False,
                            code="upstream_queue_full",
                            details=last_diagnostic,
                        )

                    db.record_account_error(acc_id, last_error, error_ban_threshold)
                    failed_account_ids.add(acc_id)

                    # 判断是否还有机会切换账号重试
                    can_failover = (
                        task.pinned_account_id is None
                        and task.retries < max_retries
                        and any(a["id"] not in failed_account_ids for a in self._get_eligible_accounts())
                    )
                    can_same_account_retry = (
                        retryable
                        and task.retries < max_retries
                        and not can_failover
                    )

                    if can_failover:
                        task.retries += 1
                        task.token_failovers += 1
                        task.conversation_id = ""
                        task.explicit_conversation_id = ""
                        task.status = "queued"
                        task.stage = "retrying"
                        task.publish(
                            {
                                "type": "retry",
                                "status": "queued",
                                "stage": "retrying",
                                "progress": task.progress,
                                "retries": task.retries,
                                "token_failovers": task.token_failovers,
                                "error": last_error,
                                "failed_account_id": acc_id,
                            }
                        )
                        continue
                    elif can_same_account_retry:
                        # 检查该账号是否仍可用（未被自动封禁）
                        refreshed = db.get_account(acc_id)
                        if refreshed and refreshed["enabled"] and not refreshed["is_expired"]:
                            failed_account_ids.discard(acc_id)
                            task.retries += 1
                            task.conversation_id = ""
                            task.status = "queued"
                            task.stage = "retrying"
                            task.publish(
                                {
                                    "type": "retry",
                                    "status": "queued",
                                    "stage": "retrying",
                                    "progress": task.progress,
                                    "retries": task.retries,
                                    "token_failovers": task.token_failovers,
                                    "error": last_error,
                                }
                            )
                            continue

                    raise PavoUpstreamError(
                        last_error,
                        status_code=last_status_code,
                        retryable=False,
                        details=last_diagnostic,
                    )
                finally:
                    await self._release_slot(acc_id)

        except asyncio.CancelledError:
            self._remove_from_waiting(task.task_id)
            task.status = "cancelled"
            task.stage = "cancelled"
            task.error = task.error or "任务已取消"
            task.finished_at = _now_iso()
            task.finished_mono = time.monotonic()
            self._write_log(task, status_code=499)
            task.publish(
                {
                    "type": "cancelled",
                    "status": "cancelled",
                    "stage": "cancelled",
                    "progress": task.progress,
                    "error": task.error,
                }
            )
            task.finish_broadcast()
        except Exception as exc:
            self._remove_from_waiting(task.task_id)
            err_msg = str(exc) or last_error or "任务执行失败"
            status_code = exc.status_code if isinstance(exc, PavoUpstreamError) else last_status_code
            if isinstance(exc, PavoUpstreamError) and exc.details:
                task.result = exc.details
            elif last_diagnostic is not None:
                task.result = last_diagnostic
            else:
                task.result = {
                    "conversation_id": task.conversation_id,
                    "model": task.model,
                    "heartbeats": task.heartbeats,
                    "error": err_msg,
                    "status_code": status_code,
                }
            task.status = "failed"
            task.stage = "failed"
            task.error = err_msg
            task.finished_at = _now_iso()
            task.finished_mono = time.monotonic()
            self._write_log(task, status_code=status_code)
            task.publish(
                {
                    "type": "error",
                    "status": "failed",
                    "stage": "failed",
                    "progress": task.progress,
                    "error": err_msg,
                    "status_code": status_code,
                    "result": task.result,
                }
            )
            task.finish_broadcast()

    def _sanitize_request_params(self, task: QueueTask) -> dict[str, Any]:
        """脱敏请求参数（避免将超长 base64 媒体内容写入日志数据库）。"""
        sanitized: dict[str, Any] = {
            "prompt": task.prompt,
            "operation_type": task.operation_type,
            "model": task.model,
        }
        for key, val in task.params.items():
            if key in ("images", "audios") and isinstance(val, list):
                sanitized[key] = [
                    (v[:80] + "...(data_uri)" if isinstance(v, str) and v.startswith("data:") else v)
                    for v in val
                ]
            else:
                sanitized[key] = val
        return sanitized

    def _write_log(self, task: QueueTask, status_code: int) -> None:
        """将任务最终执行结果持久化到 request_logs 表。"""
        summary_parts = [f"{task.operation_type}({task.model})"]
        if task.prompt:
            summary_parts.append(task.prompt[:60])
        if task.token_failovers:
            summary_parts.append(f"failovers={task.token_failovers}")
        summary = " | ".join(summary_parts)

        try:
            db.create_log(
                task_id=task.task_id,
                operation_type=task.operation_type,
                model=task.model,
                account_id=task.account_id,
                account_name=task.account_name,
                status=task.status,
                progress=task.progress,
                status_code=status_code,
                summary=summary,
                elapsed_seconds=task.elapsed_seconds,
                request_data=self._sanitize_request_params(task),
                response_data=task.result or {},
                error_message=task.error,
                conversation_id=task.conversation_id,
                heartbeats=task.heartbeats,
            )
        except Exception:
            # 日志写入异常不应影响主调度路径
            pass

    async def cancel_task(self, task_id: str) -> bool:
        """取消指定排队中或运行中的任务。"""
        task = self._tasks.get(task_id)
        if not task or task.status in TERMINAL_STATUSES:
            return False
        task.error = "管理员/用户取消任务"
        task.cancel_event.set()
        self._remove_from_waiting(task_id)
        self.notify_state_change()
        return True

    async def cancel_all_queued(self) -> int:
        """取消全部处于排队中的任务，返回取消数量。"""
        count = 0
        for task_id in list(self._waiting_queue):
            task = self._tasks.get(task_id)
            if task and task.status == "queued":
                task.error = "批量取消排队任务"
                task.cancel_event.set()
                count += 1
        self._waiting_queue.clear()
        self.notify_state_change()
        return count

    def clear_history(self) -> int:
        """清理内存中已结束（completed/failed/cancelled）的历史任务记录。"""
        to_delete = [tid for tid, t in self._tasks.items() if t.status in TERMINAL_STATUSES]
        for tid in to_delete:
            self._tasks.pop(tid, None)
        return len(to_delete)


task_scheduler = TaskScheduler()


def get_scheduler() -> TaskScheduler:
    """获取全局唯一 TaskScheduler 实例。"""
    return task_scheduler
