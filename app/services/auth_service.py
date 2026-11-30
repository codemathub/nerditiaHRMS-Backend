import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
from jose import JWTError, jwt

from app.config import settings


def verify_password(plain_password: str, salt: str, hashed_password: str) -> bool:
    """Verify legacy PHP password_hash($pass . $salt, PASSWORD_DEFAULT) ($2y$) or $2b$ hashes."""
    if not hashed_password:
        return False
    combined = (plain_password + (salt or "")).encode("utf-8")
    normalized_hash = hashed_password.encode("utf-8")
    if normalized_hash.startswith(b"$2y$"):
        normalized_hash = b"$2b$" + normalized_hash[4:]
    try:
        return bcrypt.checkpw(combined, normalized_hash)
    except Exception:
        return False


def generate_salt() -> str:
    """Generate a 32-char hex salt matching PHP bin2hex(random_bytes(16))."""
    return secrets.token_hex(16)


def hash_password(plain_password: str, salt: str) -> str:
    combined = (plain_password + salt).encode("utf-8")
    return bcrypt.hashpw(combined, bcrypt.gensalt()).decode("utf-8")


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        return None
