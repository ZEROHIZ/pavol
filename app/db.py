"""
Pavo2API SQLite 数据持久化模块。
核心职责：
1. 管理 SQLite 连接（启用 WAL 模式与 busy_timeout=5000）及线程安全锁；
2. 初始化 accounts（含持久化画布 conversation_id 列及旧库自动迁移）、settings、request_logs、admin_sessions 四张核心表与默认系统配置；
3. 提供账号、配置、请求日志、管理员会话的线程安全 CRUD，以及 clear_logs、get_log_by_task_id、get_dashboard_stats。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any

from app import config
from app.auth import hash_password, mask_token, parse_jwt_meta, strip_bearer

_LOCK = threading.RLock()
_CONN: sqlite3.Connection | None = None

DEFAULT_SETTINGS_BASE: dict[str, str] = {
    "generation_engine": "canvas",
    "default_account_concurrency": "3",
    "conversation_max_uses": "30",
    "image_timeout": "300",
    "video_timeout": "1500",
    "queue_timeout": "1800",
    "max_retries": "3",
    "rotation_mode": "least_loaded",
    "error_ban_threshold": "3",
    "proxy_enabled": "false",
    "proxy_url": "",
    "media_proxy_enabled": "false",
}


def _now_iso() -> str:
    """返回带本地时区信息的 ISO-8601 时间字符串（精确到秒）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _today_prefix() -> str:
    """返回本地时区当天日期前缀 YYYY-MM-DD。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _get_conn() -> sqlite3.Connection:
    """获取或延迟初始化全局 SQLite 连接。"""
    global _CONN
    if _CONN is None:
        config.ensure_data_dir()
        conn = sqlite3.connect(
            str(config.DB_PATH),
            check_same_thread=False,
            timeout=10.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        _CONN = conn
    return _CONN


def close_db() -> None:
    """关闭全局 SQLite 连接（用于应用退出或测试重置）。"""
    global _CONN
    with _LOCK:
        if _CONN is not None:
            _CONN.close()
            _CONN = None


def init_db() -> None:
    """初始化数据库表结构并写入默认配置（不预置任何账号 Token）。"""
    with _LOCK:
        conn = _get_conn()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL DEFAULT '',
                token TEXT NOT NULL UNIQUE,
                jwt_sub TEXT NOT NULL DEFAULT '',
                jwt_exp INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                max_concurrency INTEGER,
                proxy_url TEXT NOT NULL DEFAULT '',
                region TEXT NOT NULL DEFAULT 'global',
                conversation_id TEXT NOT NULL DEFAULT '',
                conversation_use_count INTEGER NOT NULL DEFAULT 0,
                canvas_project_id TEXT NOT NULL DEFAULT '',
                canvas_uuid TEXT NOT NULL DEFAULT '',
                canvas_version INTEGER NOT NULL DEFAULT 0,
                canvas_use_count INTEGER NOT NULL DEFAULT 0,
                image_count INTEGER NOT NULL DEFAULT 0,
                video_count INTEGER NOT NULL DEFAULT 0,
                error_count INTEGER NOT NULL DEFAULT 0,
                consecutive_errors INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                last_used_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS request_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL DEFAULT '',
                operation_type TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                account_id INTEGER,
                account_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                progress INTEGER NOT NULL DEFAULT 0,
                status_code INTEGER NOT NULL DEFAULT 200,
                summary TEXT NOT NULL DEFAULT '',
                elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                request_json TEXT NOT NULL DEFAULT '{}',
                response_json TEXT NOT NULL DEFAULT '{}',
                error_message TEXT NOT NULL DEFAULT '',
                conversation_id TEXT NOT NULL DEFAULT '',
                heartbeats INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_request_logs_created_at
                ON request_logs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_request_logs_task_id
                ON request_logs(task_id);

            CREATE TABLE IF NOT EXISTS admin_sessions (
                session_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )

        # 兼容旧版数据库：若 accounts 表缺少 conversation_id 列则自动平滑迁移
        acct_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(accounts)").fetchall()
        }
        if "conversation_id" not in acct_cols:
            conn.execute(
                "ALTER TABLE accounts ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''"
            )
        if "conversation_use_count" not in acct_cols:
            conn.execute(
                "ALTER TABLE accounts ADD COLUMN conversation_use_count INTEGER NOT NULL DEFAULT 0"
            )
        for col_name, col_def in (
            ("region", "TEXT NOT NULL DEFAULT 'global'"),
            ("canvas_project_id", "TEXT NOT NULL DEFAULT ''"),
            ("canvas_uuid", "TEXT NOT NULL DEFAULT ''"),
            ("canvas_version", "INTEGER NOT NULL DEFAULT 0"),
            ("canvas_use_count", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in acct_cols:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {col_name} {col_def}")

        defaults = dict(DEFAULT_SETTINGS_BASE)
        defaults["admin_username"] = config.ADMIN_USER
        defaults["admin_password_hash"] = hash_password(config.ADMIN_PASS)
        defaults["api_key"] = config.API_KEY or f"pavo-{secrets.token_urlsafe(24)}"

        for key, value in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, str(value)),
            )

        # 若环境变量显式指定了 PAVO_API_KEY 且库中为空，则写入
        if config.API_KEY:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'api_key'"
            ).fetchone()
            if row and not row["value"]:
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'api_key'",
                    (config.API_KEY,),
                )

        conn.commit()


def _row_to_account(row: sqlite3.Row) -> dict[str, Any]:
    """将 accounts 表行转换为标准化字典，附加脱敏 Token 与过期状态。"""
    data = dict(row)
    jwt_exp = int(data.get("jwt_exp") or 0)
    now = int(time.time())
    data["enabled"] = bool(data.get("enabled", 1))
    data["jwt_exp"] = jwt_exp
    data["is_expired"] = bool(jwt_exp > 0 and jwt_exp <= now)
    data["token_masked"] = mask_token(data.get("token", ""))
    data["region"] = "cn" if str(data.get("region") or "").strip().lower() == "cn" else "global"
    data["conversation_id"] = str(data.get("conversation_id") or "")
    data["conversation_use_count"] = int(data.get("conversation_use_count") or 0)
    data["canvas_project_id"] = str(data.get("canvas_project_id") or "")
    data["canvas_uuid"] = str(data.get("canvas_uuid") or "")
    data["canvas_version"] = int(data.get("canvas_version") or 0)
    data["canvas_use_count"] = int(data.get("canvas_use_count") or 0)
    return data


# -------------------- 账号 CRUD --------------------


def list_accounts(enabled_only: bool = False) -> list[dict[str, Any]]:
    """查询账号列表，按 id 升序返回。"""
    with _LOCK:
        conn = _get_conn()
        sql = "SELECT * FROM accounts"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        rows = conn.execute(sql).fetchall()
        return [_row_to_account(r) for r in rows]


def get_account(account_id: int) -> dict[str, Any] | None:
    """按 ID 获取单个账号。"""
    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _row_to_account(row) if row else None


def get_account_by_token(token: str) -> dict[str, Any] | None:
    """按原始 Token 查询单个账号。"""
    clean = strip_bearer(token)
    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM accounts WHERE token = ?", (clean,)).fetchone()
        return _row_to_account(row) if row else None


def create_account(
    name: str,
    token: str,
    jwt_sub: str | None = None,
    jwt_exp: int | None = None,
    enabled: bool = True,
    max_concurrency: int | None = None,
    proxy_url: str = "",
    region: str = "global",
    conversation_id: str = "",
) -> dict[str, Any]:
    """创建新账号并自动解析 JWT 元数据。"""
    clean_token = strip_bearer(token)
    if not clean_token:
        raise ValueError("JWT Token 不能为空")

    meta = parse_jwt_meta(clean_token)
    final_sub = jwt_sub if jwt_sub is not None else meta["sub"]
    final_exp = int(jwt_exp) if jwt_exp is not None else int(meta["exp"])
    final_name = (name or "").strip() or (f"user-{final_sub[:8]}" if final_sub else "未命名账号")
    conc = int(max_concurrency) if max_concurrency is not None and int(max_concurrency) > 0 else None
    norm_region = "cn" if str(region or "").strip().lower() == "cn" else "global"
    clean_conv_id = (conversation_id or "").strip()
    now = _now_iso()

    with _LOCK:
        conn = _get_conn()
        cur = conn.execute(
            """
            INSERT INTO accounts (
                name, token, jwt_sub, jwt_exp, enabled, max_concurrency, proxy_url,
                region, conversation_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                final_name,
                clean_token,
                final_sub,
                final_exp,
                1 if enabled else 0,
                conc,
                (proxy_url or "").strip(),
                norm_region,
                clean_conv_id,
                now,
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_account(row)


def update_account(account_id: int, **fields: Any) -> dict[str, Any] | None:
    """更新指定账号字段；若传入新 token 则自动刷新 jwt_sub 与 jwt_exp。"""
    with _LOCK:
        conn = _get_conn()
        existing = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not existing:
            return None

        updates: dict[str, Any] = {}
        if "name" in fields and fields["name"] is not None:
            updates["name"] = str(fields["name"]).strip()
        if "token" in fields and fields["token"] is not None:
            clean_token = strip_bearer(str(fields["token"]))
            if not clean_token:
                raise ValueError("JWT Token 不能为空")
            meta = parse_jwt_meta(clean_token)
            updates["token"] = clean_token
            updates["jwt_sub"] = meta["sub"]
            updates["jwt_exp"] = int(meta["exp"])
            # 若更换为不同用户的 Token 且未显式指定新画布 ID，自动清空旧会话/画布 ID 防止跨账号串用
            if str(meta["sub"] or "") != str(existing["jwt_sub"] or ""):
                if "conversation_id" not in fields:
                    updates["conversation_id"] = ""
                if "canvas_project_id" not in fields:
                    updates["canvas_project_id"] = ""
                    updates["canvas_uuid"] = ""
                    updates["canvas_version"] = 0
                    updates["canvas_use_count"] = 0
        if "enabled" in fields and fields["enabled"] is not None:
            updates["enabled"] = 1 if bool(fields["enabled"]) else 0
            if fields["enabled"]:
                # 重新启用时清零连续失败计数，避免立即被再次封禁
                updates["consecutive_errors"] = 0
        if "max_concurrency" in fields:
            val = fields["max_concurrency"]
            updates["max_concurrency"] = int(val) if val is not None and int(val) > 0 else None
        if "proxy_url" in fields and fields["proxy_url"] is not None:
            updates["proxy_url"] = str(fields["proxy_url"]).strip()
        if "region" in fields and fields["region"] is not None:
            new_region = "cn" if str(fields["region"]).strip().lower() == "cn" else "global"
            updates["region"] = new_region
            old_region = "cn" if str(existing["region"] or "").strip().lower() == "cn" else "global"
            if new_region != old_region:
                if "conversation_id" not in fields:
                    updates["conversation_id"] = ""
                if "conversation_use_count" not in fields:
                    updates["conversation_use_count"] = 0
                if "canvas_project_id" not in fields:
                    updates["canvas_project_id"] = ""
                if "canvas_uuid" not in fields:
                    updates["canvas_uuid"] = ""
                if "canvas_version" not in fields:
                    updates["canvas_version"] = 0
                if "canvas_use_count" not in fields:
                    updates["canvas_use_count"] = 0
        if "conversation_id" in fields and fields["conversation_id"] is not None:
            new_cid = str(fields["conversation_id"]).strip()
            updates["conversation_id"] = new_cid
            if new_cid != str(existing["conversation_id"] or "") and "conversation_use_count" not in fields:
                updates["conversation_use_count"] = 0
        if "conversation_use_count" in fields and fields["conversation_use_count"] is not None:
            updates["conversation_use_count"] = max(0, int(fields["conversation_use_count"]))
        if "token" in fields and updates.get("conversation_id") == "" and "conversation_use_count" not in fields:
            updates["conversation_use_count"] = 0
        if "canvas_project_id" in fields and fields["canvas_project_id"] is not None:
            new_pid = str(fields["canvas_project_id"]).strip()
            updates["canvas_project_id"] = new_pid
            if new_pid != str(existing["canvas_project_id"] or ""):
                if "canvas_uuid" not in fields:
                    updates["canvas_uuid"] = ""
                if "canvas_version" not in fields:
                    updates["canvas_version"] = 0
                if "canvas_use_count" not in fields:
                    updates["canvas_use_count"] = 0
        if "canvas_uuid" in fields and fields["canvas_uuid"] is not None:
            updates["canvas_uuid"] = str(fields["canvas_uuid"]).strip()
        if "canvas_version" in fields and fields["canvas_version"] is not None:
            updates["canvas_version"] = max(0, int(fields["canvas_version"]))
        if "canvas_use_count" in fields and fields["canvas_use_count"] is not None:
            updates["canvas_use_count"] = max(0, int(fields["canvas_use_count"]))
        if "last_error" in fields and fields["last_error"] is not None:
            updates["last_error"] = str(fields["last_error"])

        if not updates:
            return _row_to_account(existing)

        updates["updated_at"] = _now_iso()
        assignments = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [account_id]
        conn.execute(f"UPDATE accounts SET {assignments} WHERE id = ?", params)
        conn.commit()
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _row_to_account(row) if row else None


def delete_account(account_id: int) -> bool:
    """删除指定账号，返回是否存在并删除成功。"""
    with _LOCK:
        conn = _get_conn()
        cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        conn.commit()
        return cur.rowcount > 0


def toggle_account(account_id: int, enabled: bool | None = None) -> dict[str, Any] | None:
    """切换或显式设置账号启用状态；重新启用时重置连续失败计数。"""
    with _LOCK:
        conn = _get_conn()
        existing = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not existing:
            return None
        new_enabled = (not bool(existing["enabled"])) if enabled is None else bool(enabled)
        now = _now_iso()
        if new_enabled:
            conn.execute(
                """
                UPDATE accounts
                SET enabled = 1, consecutive_errors = 0, updated_at = ?
                WHERE id = ?
                """,
                (now, account_id),
            )
        else:
            conn.execute(
                "UPDATE accounts SET enabled = 0, updated_at = ? WHERE id = ?",
                (now, account_id),
            )
        conn.commit()
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _row_to_account(row)


def record_account_success(account_id: int, operation_type: str) -> None:
    """记录账号成功执行一次生图或视频任务，重置连续错误计数。"""
    now = _now_iso()
    is_video = operation_type in ("video", "omni_to_video", "frames_to_video")
    count_col = "video_count" if is_video else "image_count"
    with _LOCK:
        conn = _get_conn()
        conn.execute(
            f"""
            UPDATE accounts
            SET {count_col} = {count_col} + 1,
                consecutive_errors = 0,
                last_error = '',
                last_used_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now, now, account_id),
        )
        conn.commit()


def record_account_error(
    account_id: int,
    error_message: str,
    error_ban_threshold: int = 3,
) -> dict[str, Any] | None:
    """记录账号执行失败；当连续失败次数达到阈值时自动禁用该账号。"""
    now = _now_iso()
    err_text = (error_message or "未知错误")[:500]
    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            return None
        next_consecutive = int(row["consecutive_errors"] or 0) + 1
        should_ban = error_ban_threshold > 0 and next_consecutive >= error_ban_threshold
        next_enabled = 0 if should_ban else int(row["enabled"])
        conn.execute(
            """
            UPDATE accounts
            SET error_count = error_count + 1,
                consecutive_errors = ?,
                enabled = ?,
                last_error = ?,
                last_used_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (next_consecutive, next_enabled, err_text, now, now, account_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _row_to_account(updated) if updated else None


def import_accounts(items: list[dict[str, Any]]) -> dict[str, Any]:
    """批量导入账号，自动跳过重复或空 Token，返回导入统计。"""
    created = 0
    skipped = 0
    errors: list[str] = []
    for idx, item in enumerate(items):
        token = strip_bearer(str(item.get("token") or ""))
        if not token:
            skipped += 1
            errors.append(f"第 {idx + 1} 项 Token 为空")
            continue
        if get_account_by_token(token):
            skipped += 1
            continue
        try:
            create_account(
                name=str(item.get("name") or ""),
                token=token,
                enabled=bool(item.get("enabled", True)),
                max_concurrency=item.get("max_concurrency"),
                proxy_url=str(item.get("proxy_url") or ""),
                region=str(item.get("region") or "global"),
                conversation_id=str(item.get("conversation_id") or ""),
            )
            created += 1
        except sqlite3.IntegrityError:
            skipped += 1
        except Exception as exc:
            errors.append(f"第 {idx + 1} 项导入失败: {exc}")
    return {"created": created, "skipped": skipped, "errors": errors}


# -------------------- 系统配置 CRUD --------------------


def get_all_settings() -> dict[str, str]:
    """读取全部系统配置键值字典。"""
    with _LOCK:
        conn = _get_conn()
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}


def get_setting(key: str, default: str = "") -> str:
    """读取单项系统配置值。"""
    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    """写入或更新单项系统配置。"""
    with _LOCK:
        conn = _get_conn()
        conn.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )
        conn.commit()


def update_settings(updates: dict[str, Any]) -> dict[str, str]:
    """批量更新多项系统配置并返回最新配置字典。"""
    with _LOCK:
        conn = _get_conn()
        for key, value in updates.items():
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(key), str(value)),
            )
        conn.commit()
    return get_all_settings()


# -------------------- 请求日志 CRUD --------------------


def create_log(
    task_id: str,
    operation_type: str,
    model: str,
    account_id: int | None,
    account_name: str,
    status: str,
    progress: int = 100,
    status_code: int = 200,
    summary: str = "",
    elapsed_seconds: float = 0.0,
    request_data: Any = None,
    response_data: Any = None,
    error_message: str = "",
    conversation_id: str = "",
    heartbeats: int = 0,
) -> int:
    """写入一条请求执行日志并返回日志 ID。"""
    req_json = (
        request_data
        if isinstance(request_data, str)
        else json.dumps(request_data or {}, ensure_ascii=False)
    )
    resp_json = (
        response_data
        if isinstance(response_data, str)
        else json.dumps(response_data or {}, ensure_ascii=False)
    )
    now = _now_iso()
    with _LOCK:
        conn = _get_conn()
        cur = conn.execute(
            """
            INSERT INTO request_logs (
                task_id, operation_type, model, account_id, account_name,
                status, progress, status_code, summary, elapsed_seconds,
                request_json, response_json, error_message, conversation_id,
                heartbeats, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                operation_type,
                model,
                account_id,
                account_name or "",
                status,
                int(progress),
                int(status_code),
                summary[:500],
                round(float(elapsed_seconds), 3),
                req_json,
                resp_json,
                error_message[:1000],
                conversation_id,
                int(heartbeats),
                now,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_logs(
    limit: int = 50,
    offset: int = 0,
    status: str | None = None,
    operation_type: str | None = None,
    search: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """分页查询请求日志，返回 (logs, total)。"""
    clauses: list[str] = []
    params: list[Any] = []

    if status:
        clauses.append("status = ?")
        params.append(status.strip())
    if operation_type:
        clauses.append("operation_type = ?")
        params.append(operation_type.strip())
    if search:
        kw = f"%{search.strip()}%"
        clauses.append(
            "(task_id LIKE ? OR summary LIKE ? OR account_name LIKE ? OR error_message LIKE ? OR conversation_id LIKE ?)"
        )
        params.extend([kw, kw, kw, kw, kw])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 200))
    safe_offset = max(0, int(offset))

    with _LOCK:
        conn = _get_conn()
        total_row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM request_logs {where_sql}",
            params,
        ).fetchone()
        total = int(total_row["cnt"]) if total_row else 0

        rows = conn.execute(
            f"""
            SELECT * FROM request_logs
            {where_sql}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            params + [safe_limit, safe_offset],
        ).fetchall()
        return [dict(r) for r in rows], total


def get_log(log_id: int) -> dict[str, Any] | None:
    """按 ID 获取单条请求日志详情。"""
    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM request_logs WHERE id = ?", (log_id,)).fetchone()
        return dict(row) if row else None


def get_log_by_task_id(task_id: str) -> dict[str, Any] | None:
    """按 task_id 获取最新一条请求日志详情。"""
    with _LOCK:
        conn = _get_conn()
        row = conn.execute(
            "SELECT * FROM request_logs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return dict(row) if row else None


def clear_logs() -> int:
    """清空全部请求日志并返回清除的条数。"""
    with _LOCK:
        conn = _get_conn()
        cur = conn.execute("DELETE FROM request_logs")
        conn.commit()
        return cur.rowcount


# -------------------- 管理员会话 CRUD --------------------


def create_session(username: str, ttl_seconds: int = 86400 * 7) -> dict[str, Any]:
    """创建并持久化新的管理员登录会话。"""
    session_id = secrets.token_urlsafe(32)
    expires_at = time.time() + max(60, int(ttl_seconds))
    with _LOCK:
        conn = _get_conn()
        # 顺手清理已过期会话
        conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (time.time(),))
        conn.execute(
            "INSERT INTO admin_sessions (session_id, username, expires_at) VALUES (?, ?, ?)",
            (session_id, username, expires_at),
        )
        conn.commit()
    return {"session_id": session_id, "username": username, "expires_at": expires_at}


def get_session(session_id: str) -> dict[str, Any] | None:
    """查询有效管理员会话；若已过期则自动删除并返回 None。"""
    if not session_id:
        return None
    with _LOCK:
        conn = _get_conn()
        row = conn.execute(
            "SELECT session_id, username, expires_at FROM admin_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            return None
        if float(row["expires_at"]) <= time.time():
            conn.execute("DELETE FROM admin_sessions WHERE session_id = ?", (session_id,))
            conn.commit()
            return None
        return dict(row)


def delete_session(session_id: str) -> None:
    """销毁指定管理员会话。"""
    if not session_id:
        return
    with _LOCK:
        conn = _get_conn()
        conn.execute("DELETE FROM admin_sessions WHERE session_id = ?", (session_id,))
        conn.commit()


def delete_user_sessions(username: str) -> None:
    """销毁指定管理员用户的全部会话（用于修改密码后强制重新登录）。"""
    with _LOCK:
        conn = _get_conn()
        conn.execute("DELETE FROM admin_sessions WHERE username = ?", (username,))
        conn.commit()


# -------------------- 仪表盘统计 --------------------


def get_dashboard_stats() -> dict[str, Any]:
    """聚合返回 Token 数量、活跃/过期状态以及今日与累计图片/视频/错误统计。"""
    now = int(time.time())
    today_like = f"{_today_prefix()}%"
    with _LOCK:
        conn = _get_conn()
        accounts = conn.execute(
            "SELECT enabled, jwt_exp, image_count, video_count, error_count FROM accounts"
        ).fetchall()

        total_tokens = len(accounts)
        active_tokens = 0
        expired_tokens = 0
        disabled_tokens = 0
        total_images = 0
        total_videos = 0
        total_errors = 0

        for acc in accounts:
            exp = int(acc["jwt_exp"] or 0)
            is_expired = exp > 0 and exp <= now
            enabled = bool(acc["enabled"])
            if is_expired:
                expired_tokens += 1
            if not enabled:
                disabled_tokens += 1
            if enabled and not is_expired:
                active_tokens += 1
            total_images += int(acc["image_count"] or 0)
            total_videos += int(acc["video_count"] or 0)
            total_errors += int(acc["error_count"] or 0)

        today_img_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM request_logs
            WHERE created_at LIKE ? AND status = 'completed' AND operation_type = 'image'
            """,
            (today_like,),
        ).fetchone()
        today_vid_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM request_logs
            WHERE created_at LIKE ? AND status = 'completed'
              AND operation_type IN ('video', 'omni_to_video', 'frames_to_video')
            """,
            (today_like,),
        ).fetchone()
        today_err_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM request_logs
            WHERE created_at LIKE ? AND status = 'failed'
            """,
            (today_like,),
        ).fetchone()

        return {
            "total_tokens": total_tokens,
            "active_tokens": active_tokens,
            "expired_tokens": expired_tokens,
            "disabled_tokens": disabled_tokens,
            "total_images": total_images,
            "today_images": int(today_img_row["cnt"]) if today_img_row else 0,
            "total_videos": total_videos,
            "today_videos": int(today_vid_row["cnt"]) if today_vid_row else 0,
            "total_errors": total_errors,
            "today_errors": int(today_err_row["cnt"]) if today_err_row else 0,
        }
