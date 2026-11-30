from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import COOKIE_NAME, get_current_user
from app.models.user import User
from app.schemas.auth import LoginRequest, LoginResponse, UserOut
from app.services.auth_service import create_access_token, verify_password

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post("/login", response_model=LoginResponse)
async def login(
    payload: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    uname = payload.login_user_name.strip()
    result = await db.execute(
        select(User).where(User.login_user_name == uname, User.user_status == 1)
    )
    user = result.scalar_one_or_none()
    if not user or not verify_password(payload.password, user.user_salt, user.user_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password!",
        )

    if payload.client_type == "web" and user.user_type not in (1, 3):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Web Admin Panel is restricted to Admin & HR. Please use the Nerditia HRMS mobile app.",
        )

    token = create_access_token(
        {
            "user_id": user.user_id,
            "employee_id": user.employee_id,
            "user_type": user.user_type,
        }
    )

    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )

    return LoginResponse(message="Login successful", access_token=token, user=UserOut.model_validate(user))


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"message": "Logged out successfully"}


@router.get("/me", response_model=UserOut)
async def me(current_user: User = Depends(get_current_user)):
    return UserOut.model_validate(current_user)
