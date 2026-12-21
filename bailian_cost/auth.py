# -*- coding: utf-8 -*-
"""管理员账户与会话认证（纯标准库实现，不引入额外依赖）。

口令使用 PBKDF2-HMAC-SHA256 + 随机盐存储；会话使用随机 token，
数据库只保存 token 的 SHA-256 摘要，Cookie 里放原始 token。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

PBKDF2_ITERATIONS = 200_000
SESSION_COOKIE = "costhub_session"
SESSION_TTL_HOURS = 24 * 7
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-一-鿿]{3,32}$")


class AuthError(Exception):
    """账户 / 认证校验失败。"""


# --------------------------------------------------------------------------- #
# 口令
# --------------------------------------------------------------------------- #
def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def hash_password(password: str, salt_hex: Optional[str] = None) -> Tuple[str, str]:
    """返回 (salt_hex, hash_hex)。"""
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return salt.hex(), dk.hex()


def verify_password(password: str, salt_hex: str, expected_hash: str) -> bool:
    try:
        _, dk = hash_password(password, salt_hex)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk, expected_hash)


def validate_username(username: str) -> str:
    name = (username or "").strip()
    if not USERNAME_RE.match(name):
        raise AuthError(
            "用户名需为 3~32 位字母、数字、下划线、点、短横线或中文"
        )
    return name


def validate_password(password: str) -> str:
    pw = password or ""
    if len(pw) < MIN_PASSWORD_LEN:
        raise AuthError(f"密码至少 {MIN_PASSWORD_LEN} 位")
    if len(pw) > MAX_PASSWORD_LEN:
        raise AuthError(f"密码不能超过 {MAX_PASSWORD_LEN} 位")
    if pw.strip() != pw or not pw.strip():
        raise AuthError("密码首尾不能为空白")
    if len(set(pw)) < 2:
        raise AuthError("密码过于简单，请包含更多不同字符")
    return pw


# --------------------------------------------------------------------------- #
# 用户
# --------------------------------------------------------------------------- #
def count_users(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]


def get_user_by_username(conn: sqlite3.Connection, username: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    return dict(row) if row else None


def get_user_by_id(conn: sqlite3.Connection, user_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def create_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    role: str = "admin",
) -> Dict[str, Any]:
    username = validate_username(username)
    password = validate_password(password)
    if get_user_by_username(conn, username):
        raise AuthError(f"用户名已存在：{username}")
    salt, pwd_hash = hash_password(password)
    now = _iso(_utcnow())
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, password_salt, role, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (username, pwd_hash, salt, role, now, now),
    )
    conn.commit()
    return get_user_by_id(conn, cur.lastrowid)


def change_password(conn: sqlite3.Connection, user_id: int, new_password: str) -> None:
    salt, pwd_hash = hash_password(validate_password(new_password))
    conn.execute(
        "UPDATE users SET password_hash = ?, password_salt = ?, updated_at = ? WHERE id = ?",
        (pwd_hash, salt, _iso(_utcnow()), user_id),
    )
    conn.commit()


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #
def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(
    conn: sqlite3.Connection,
    user_id: int, user_agent: str = "", ttl_hours: int = SESSION_TTL_HOURS
) -> Tuple[str, datetime]:
    token = secrets.token_urlsafe(32)
    now = _utcnow()
    expires = now + timedelta(hours=ttl_hours)
    conn.execute(
        "INSERT INTO auth_sessions (token_hash, user_id, created_at, expires_at, user_agent) "
        "VALUES (?,?,?,?,?)",
        (_hash_token(token), user_id, _iso(now), _iso(expires), (user_agent or "")[:255]),
    )
    conn.execute(
        "UPDATE users SET last_login_at = ? WHERE id = ?", (_iso(now), user_id)
    )
    conn.commit()
    return token, expires


def get_session_user(conn: sqlite3.Connection, token: Optional[str]) -> Optional[Dict[str, Any]]:
    """根据 Cookie 里的 token 取当前用户；过期会自动清理。"""
    if not token:
        return None
    row = conn.execute(
        "SELECT s.expires_at, u.id, u.username, u.role, u.created_at, u.last_login_at "
        "FROM auth_sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
        (_hash_token(token),),
    ).fetchone()
    if not row:
        return None
    try:
        expires = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        delete_session(conn, token)
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= _utcnow():
        delete_session(conn, token)
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
        "expires_at": row["expires_at"],
    }


def delete_session(conn: sqlite3.Connection, token: Optional[str]) -> None:
    if not token:
        return
    conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_hash_token(token),))
    conn.commit()


def delete_user_sessions(
    conn: sqlite3.Connection,
    user_id: int,
    keep_token: Optional[str] = None,
) -> None:
    if keep_token:
        conn.execute(
            "DELETE FROM auth_sessions WHERE user_id = ? AND token_hash <> ?",
            (user_id, _hash_token(keep_token)),
        )
    else:
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
    conn.commit()


def purge_expired_sessions(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (_iso(_utcnow()),))
    conn.commit()


def public_user(user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not user:
        return None
    return {
        "username": user.get("username"),
        "role": user.get("role", "admin"),
        "created_at": user.get("created_at"),
        "last_login_at": user.get("last_login_at"),
    }
