from typing import Callable
from fastapi import Cookie, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User, UserRole
from app.services.auth_service import decode_access_token
from app.services.settings_service import get_hr_permissions, get_or_create_settings


COOKIE_NAME = "nerditia_access_token"


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    nerditia_access_token: str | None = Cookie(default=None),
) -> User:
    token = nerditia_access_token
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    payload = decode_access_token(token)
    if not payload or "user_id" not in payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
        )

    result = await db.execute(
        select(User).where(User.user_id == int(payload["user_id"]), User.user_status == 1)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )
    return user


def require_role(*allowed_roles: int) -> Callable:
    async def role_checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.user_type not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return current_user

    return role_checker


async def user_has_hr_feature(
    db: AsyncSession,
    current_user: User,
    feature_key: str,
    *,
    allow_manager: bool = False,
) -> bool:
    """Return True if current_user is Master Admin, optional Manager, or HR with feature enabled."""
    if current_user.user_type == UserRole.MASTER_ADMIN:
        return True
    if allow_manager and current_user.user_type == UserRole.MANAGER:
        return True
    if current_user.user_type == UserRole.HR:
        cfg = await get_or_create_settings(db)
        return bool(get_hr_permissions(cfg).get(feature_key, False))
    return False


def require_hr_feature(feature_key: str, *, allow_manager: bool = False) -> Callable:
    """FastAPI dependency enforcing Master Admin, optional Manager, or toggled HR feature permission."""

    async def feature_checker(
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ) -> User:
        if not await user_has_hr_feature(db, current_user, feature_key, allow_manager=allow_manager):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions for this feature",
            )
        return current_user

    return feature_checker
