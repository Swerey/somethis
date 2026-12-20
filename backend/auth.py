"""认证模块：注册/登录/JWT 签发与鉴权依赖"""
import hashlib
import os
import secrets
import time
from datetime import datetime

import jwt
from fastapi import Depends, HTTPException, Header

from db import db_cursor, DATA_DIR

JWT_ALGORITHM = "HS256"
JWT_EXPIRE_SECONDS = 7 * 24 * 3600  # 7 天

_SECRET_FILE = os.path.join(DATA_DIR, "jwt_secret.txt")


def _load_secret() -> str:
    """读取或生成持久化 JWT 密钥（重启不失效）"""
    os.makedirs(os.path.dirname(_SECRET_FILE), exist_ok=True)
    if os.path.exists(_SECRET_FILE):
        with open(_SECRET_FILE, "r", encoding="utf-8") as f:
            s = f.read().strip()
            if s:
                return s
    s = secrets.token_hex(32)
    with open(_SECRET_FILE, "w", encoding="utf-8") as f:
        f.write(s)
    return s


JWT_SECRET = _load_secret()


def hash_password(password: str, salt: str = None) -> str:
    """PBKDF2-SHA256 密码哈希（标准库，无 bcrypt 依赖）"""
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except Exception:
        return False
    return secrets.compare_digest(hash_password(password, salt), stored)


def create_token(user_id: int, username: str, role: str) -> str:
    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role,
        "exp": int(time.time()) + JWT_EXPIRE_SECONDS,
        "iat": int(time.time()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    """解码 JWT，失败抛 HTTPException 401"""
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    except Exception:
        raise HTTPException(status_code=401, detail="无效的登录凭证")


def _ban_expired(banned_until: str) -> bool:
    """限时封禁是否已到期；banned_until 为空视为永久封禁"""
    until = (banned_until or "").strip()
    if not until:
        return False
    try:
        deadline = datetime.strptime(until[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return False
    return datetime.now() >= deadline


def get_current_user(authorization: str = Header(default="")):
    """FastAPI 依赖：从 Authorization: Bearer xxx 解析当前用户"""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")
    token = authorization[7:].strip()
    payload = decode_token(token)
    uid = int(payload.get("sub", 0))
    with db_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE id=?", (uid,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="用户不存在")
    user = dict(row)
    if user.get("status") == "banned":
        # 限时封禁到期自动解封，避免被封用户在封禁期满后仍需人工处理
        if _ban_expired(user.get("banned_until")):
            with db_cursor() as cur:
                cur.execute("UPDATE users SET status='active', banned_until=NULL WHERE id=?",
                            (uid,))
            user["status"] = "active"
            user["banned_until"] = None
        else:
            raise HTTPException(status_code=403, detail="账号已被封禁")
    return user


def get_current_user_even_banned(authorization: str = Header(default="")):
    """FastAPI 依赖：解析当前用户，不因封禁拒绝（用于申诉等封禁期仍可用的只读/申诉能力）"""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")
    token = authorization[7:].strip()
    payload = decode_token(token)
    uid = int(payload.get("sub", 0))
    with db_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE id=?", (uid,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="用户不存在")
    return dict(row)


def get_optional_user(authorization: str = Header(default="")):
    """FastAPI 依赖：可选登录用户（供匿名可访问的只读接口使用）

    与 get_current_user 的区别是不阻断请求：
    - 未携带 Authorization 头或 token 为空：返回 None，按匿名处理；
    - token 无效、过期或对应用户不存在：返回 None，不抛 401；
    - 解析成功：返回用户 dict；处于封禁期（未到期）的账号按匿名处理，不抛 403。
    """
    if not authorization.startswith("Bearer "):
        return None
    token = authorization[7:].strip()
    if not token:
        return None
    try:
        payload = decode_token(token)
    except HTTPException:
        return None
    try:
        uid = int(payload.get("sub", 0))
    except (TypeError, ValueError):
        return None
    with db_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE id=?", (uid,))
        row = cur.fetchone()
    if row is None:
        return None
    user = dict(row)
    if user.get("status") == "banned":
        # 限时封禁到期自动解封（与 get_current_user 行为一致）；未到期则按匿名处理
        if _ban_expired(user.get("banned_until")):
            with db_cursor() as cur:
                cur.execute("UPDATE users SET status='active', banned_until=NULL WHERE id=?",
                            (uid,))
            user["status"] = "active"
            user["banned_until"] = None
        else:
            return None
    return user


def require_admin(user=Depends(get_current_user)):
    """FastAPI 依赖：仅管理员可访问"""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
