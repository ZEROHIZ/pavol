"""
Pavo2API 认证与安全工具模块。
核心职责：
1. 提供 PBKDF2-HMAC-SHA256 密码哈希生成与恒定时间校验；
2. 提供 JWT Token 剥离 Bearer、载荷 base64url 解析（sub/exp/过期判定）与脱敏展示；
3. 提供 FastAPI 依赖注入鉴权：require_admin（Cookie/Header 会话校验）与 require_api_key（Bearer/X-API-Key 校验）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from fastapi import HTTPException, Request, status

PBKDF2_ALGORITHM = "sha256"
PBKDF2_ITERATIONS = 200_000
ADMIN_SESSION_COOKIE = "pavo_admin_session"
ADMIN_SESSION_HEADER = "X-Admin-Session"


def hash_password(password: str, salt: str | None = None) -> str:
    """使用 PBKDF2-HMAC-SHA256 对明文密码进行加盐哈希。"""
    if not password:
        raise ValueError("密码不能为空")
    salt_hex = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        PBKDF2_ALGORITHM,
        password.encode("utf-8"),
        salt_hex.encode("utf-8"),
        PBKDF2_ITERATIONS,
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_hex}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """校验明文密码是否与存储的 PBKDF2-HMAC-SHA256 哈希匹配。"""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    salt_hex = parts[2]
    expected_hex = parts[3]
    dk = hashlib.pbkdf2_hmac(
        PBKDF2_ALGORITHM,
        password.encode("utf-8"),
        salt_hex.encode("utf-8"),
        iterations,
    )
    return hmac.compare_digest(dk.hex(), expected_hex)


def strip_bearer(token: str) -> str:
    """剥离 Token 前缀的 Bearer（不区分大小写）及首尾空白。"""
    raw = (token or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def parse_jwt_meta(token: str) -> dict[str, Any]:
    """解析 JWT 载荷中的 sub、exp、iat 与是否过期，不校验签名。"""
    clean = strip_bearer(token)
    result: dict[str, Any] = {
        "token": clean,
        "sub": "",
        "exp": 0,
        "iat": 0,
        "is_expired": False,
        "valid_format": False,
    }
    if not clean:
        return result

    parts = clean.split(".")
    if len(parts) < 2:
        return result

    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        payload = json.loads(decoded.decode("utf-8"))
    except Exception:
        return result

    if not isinstance(payload, dict):
        return result

    sub = str(payload.get("sub") or "")
    try:
        exp = int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        exp = 0
    try:
        iat = int(payload.get("iat") or 0)
    except (TypeError, ValueError):
        iat = 0

    now = int(time.time())
    result.update(
        {
            "sub": sub,
            "exp": exp,
            "iat": iat,
            "is_expired": bool(exp > 0 and exp <= now),
            "valid_format": True,
        }
    )
    return result


def mask_token(token: str) -> str:
    """对 JWT Token 进行中间打码脱敏，仅保留前 12 位与后 6 位。"""
    clean = strip_bearer(token)
    if not clean:
        return ""
    if len(clean) <= 20:
        return clean[:4] + "..." + clean[-2:] if len(clean) > 8 else "***"
    return f"{clean[:12]}...{clean[-6:]}"


def _extract_session_id(request: Request) -> str:
    """从 Cookie 或 X-Admin-Session 请求头提取管理员会话 ID。"""
    header_sid = request.headers.get(ADMIN_SESSION_HEADER, "").strip()
    if header_sid:
        return header_sid
    cookie_sid = request.cookies.get(ADMIN_SESSION_COOKIE, "").strip()
    return cookie_sid


async def require_admin(request: Request) -> dict[str, Any]:
    """FastAPI 依赖：验证管理员会话有效性，失败抛出 401。"""
    from app import db

    session_id = _extract_session_id(request)
    if not session_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录或管理员会话已失效",
        )
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="管理员会话无效或已过期",
        )
    return session


async def require_api_key(request: Request) -> str:
    """FastAPI 依赖：校验公开 API 请求的 Authorization Bearer 或 X-API-Key。"""
    from app import db

    auth_header = request.headers.get("Authorization", "").strip()
    api_key_header = request.headers.get("X-API-Key", "").strip()

    provided = ""
    if auth_header:
        provided = strip_bearer(auth_header)
    elif api_key_header:
        provided = api_key_header

    configured = db.get_setting("api_key", "")
    if not provided or not configured or not hmac.compare_digest(provided, configured):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API Key 无效或缺失",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return provided
