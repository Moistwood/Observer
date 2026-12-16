"""密码哈希与初始管理员账号。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import User

logger = logging.getLogger("observer.security")

_ALGORITHM = "pbkdf2_sha256"
_ITERATIONS = 260_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)
    return "$".join(
        [
            _ALGORITHM,
            str(_ITERATIONS),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        ]
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt_b64, digest_b64 = stored.split("$", 3)
        if algorithm != _ALGORITHM:
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(iterations)
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def ensure_admin(session: Session, settings) -> None:
    """首次启动时按环境变量创建管理员；没配密码就随机生成并打印一次。"""
    existing = session.scalar(
        select(User).where(User.username == settings.admin_username)
    )
    if existing is not None:
        return
    password = settings.admin_password
    generated = False
    if not password:
        password = secrets.token_urlsafe(12)
        generated = True
    user = User(
        username=settings.admin_username,
        password_hash=hash_password(password),
    )
    session.add(user)
    session.commit()
    if generated:
        logger.warning(
            "未设置 ADMIN_PASSWORD，已生成初始管理员账号 %s 的随机密码: %s （请登录后尽快修改）",
            settings.admin_username,
            password,
        )
        print(f"[Observer] 初始管理员 {settings.admin_username} 的随机密码: {password}")
