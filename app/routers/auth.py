from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import COOKIE_NAME, get_current_user
from app.models.user import User, UserRole
from app.schemas.auth import LoginRequest, LoginResponse, ProfileUpdateRequest, UserOut
from app.services.auth_service import create_access_token, verify_password
from app.services.file_service import save_upload_file
from app.services.settings_service import get_hr_permissions, get_or_create_settings

router = APIRouter(prefix="/auth", tags=["Authentication"])


async def _serialize_user_out(db: AsyncSession, user: User) -> UserOut:
    out = UserOut.model_validate(user)
    if user.user_type in (UserRole.MASTER_ADMIN, UserRole.HR):
        cfg = await get_or_create_settings(db)
        out.hr_permissions = get_hr_permissions(cfg, role=user.user_type)
    else:
        out.hr_permissions = None
    return out


@router.post("/login", response_model=LoginResponse)
async def login(
    payload: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    uname = payload.login_user_name.strip()
    uname_low = uname.lower()
    result = await db.execute(
        select(User).where(
            User.user_status == 1,
            or_(
                func.lower(User.login_user_name) == uname_low,
                func.lower(User.employee_id) == uname_low,
                func.lower(User.user_email) == uname_low,
            ),
        )
    )
    candidates = result.scalars().all()
    user = next(
        (u for u in candidates if verify_password(payload.password, u.user_salt, u.user_pass)),
        None,
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username, employee ID, email, or password!",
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

    user_out = await _serialize_user_out(db, user)
    return LoginResponse(message="Login successful", access_token=token, user=user_out)


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"message": "Logged out successfully"}


@router.get("/me", response_model=UserOut)
async def me(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _serialize_user_out(db, current_user)


@router.put("/profile", response_model=UserOut)
async def update_profile(
    payload: ProfileUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Allows any authenticated user to update their own name, email, and phone number."""
    if payload.user_name is not None and payload.user_name.strip():
        current_user.user_name = payload.user_name.strip()
    if payload.user_email is not None and payload.user_email.strip():
        current_user.user_email = payload.user_email.strip()
    if payload.phone_no is not None:
        current_user.phone_no = payload.phone_no.strip()
    if payload.profile_image is not None:
        current_user.profile_image = payload.profile_image.strip() or None
    await db.commit()
    await db.refresh(current_user)
    return await _serialize_user_out(db, current_user)


@router.post("/profile/upload-image", response_model=UserOut)
async def upload_profile_image(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload and save a profile image for the authenticated user."""
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files are allowed for profile photo.")
    saved_path = await save_upload_file(file, "profiles")
    current_user.profile_image = saved_path
    await db.commit()
    await db.refresh(current_user)
    return await _serialize_user_out(db, current_user)
