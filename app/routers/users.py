from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.user import User, UserRole
from app.schemas.auth import UserOut
from app.schemas.user import PasswordResetRequest, UserCreate, UserStatusUpdate, UserUpdate
from app.services.auth_service import generate_salt, hash_password, verify_password

router = APIRouter(prefix="/users", tags=["Users"])


@router.get("", response_model=List[UserOut])
async def list_users(
    status_filter: Optional[int] = Query(default=None, alias="status"),
    role_filter: Optional[int] = Query(default=None, alias="role"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER, UserRole.HR)),
):
    stmt = select(User).order_by(User.user_id.desc())
    if status_filter is not None:
        stmt = stmt.where(User.user_status == status_filter)
    if role_filter is not None:
        stmt = stmt.where(User.user_type == role_filter)
    res = await db.execute(stmt)
    return [UserOut.model_validate(u) for u in res.scalars().all()]


@router.get("/check-duplicate")
async def check_duplicate(
    field: str = Query(..., pattern="^(employee_id|login_user_name|user_email)$"),
    value: str = Query(...),
    exclude_user_id: Optional[int] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER)),
):
    col = getattr(User, field)
    stmt = select(User).where(col == value.strip())
    if exclude_user_id is not None:
        stmt = stmt.where(User.user_id != exclude_user_id)
    res = await db.execute(stmt)
    exists = res.scalar_one_or_none() is not None
    return {"exists": exists, "field": field, "value": value}


@router.post("", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER)),
):
    dup = await db.execute(
        select(User).where(
            or_(
                User.employee_id == payload.employee_id.strip(),
                User.login_user_name == payload.login_user_name.strip(),
                User.user_email == payload.user_email.strip(),
            )
        )
    )
    if dup.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="Employee ID, username, or email already exists",
        )

    salt = generate_salt()
    hashed = hash_password(payload.password, salt)

    user = User(
        employee_id=payload.employee_id.strip(),
        login_user_name=payload.login_user_name.strip(),
        user_name=payload.user_name.strip(),
        user_email=payload.user_email.strip(),
        phone_no=payload.phone_no,
        salary=payload.salary,
        productive_time=payload.productive_time,
        shift_id=payload.shift_id,
        user_pass=hashed,
        user_salt=salt,
        user_type=payload.user_type,
        user_status=payload.user_status,
        department_id=payload.department_id,
        designation_id=payload.designation_id,
        designation=payload.designation,
        joining_date=payload.joining_date,
        bank_name=payload.bank_name,
        account_holder_name=payload.account_holder_name,
        account_no=payload.account_no,
        ifsc_code=payload.ifsc_code,
        create_by=current_user.user_id,
        paid_leave_balance=payload.paid_leave_balance,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return UserOut.model_validate(user)


@router.get("/{user_id}", response_model=UserOut)
async def get_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.user_id != user_id and current_user.user_type not in (
        UserRole.MASTER_ADMIN,
        UserRole.MANAGER,
        UserRole.HR,
    ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    res = await db.execute(select(User).where(User.user_id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return UserOut.model_validate(user)


@router.put("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    payload: UserUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    is_admin = current_user.user_type in (UserRole.MASTER_ADMIN, UserRole.MANAGER)
    if current_user.user_id != user_id and not is_admin:
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    res = await db.execute(select(User).where(User.user_id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    data = payload.model_dump(exclude_unset=True)
    # Non-admins can only edit personal contact/bank info, not role/salary/status
    if not is_admin:
        for restricted in ("salary", "productive_time", "user_type", "user_status", "paid_leave_balance"):
            data.pop(restricted, None)

    for k, v in data.items():
        setattr(user, k, v)

    await db.commit()
    await db.refresh(user)
    return UserOut.model_validate(user)


@router.delete("/{user_id}")
async def delete_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    if current_user.user_id == user_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")

    res = await db.execute(select(User).where(User.user_id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    await db.delete(user)
    await db.commit()
    return {"message": "User deleted successfully"}


@router.patch("/{user_id}/status", response_model=UserOut)
async def update_user_status(
    user_id: int,
    payload: UserStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.MANAGER)),
):
    res = await db.execute(select(User).where(User.user_id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.user_status = 1 if payload.user_status else 0
    await db.commit()
    await db.refresh(user)
    return UserOut.model_validate(user)


@router.post("/{user_id}/reset-password")
async def reset_password(
    user_id: int,
    payload: PasswordResetRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fixed IDOR: only Master Admin can reset another user's password; users can reset their own."""
    if current_user.user_id != user_id and current_user.user_type != UserRole.MASTER_ADMIN:
        raise HTTPException(status_code=403, detail="Only Master Admin can reset another user's password")

    res = await db.execute(select(User).where(User.user_id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if current_user.user_id == user_id and current_user.user_type != UserRole.MASTER_ADMIN:
        if not payload.current_password or not verify_password(
            payload.current_password, user.user_salt, user.user_pass
        ):
            raise HTTPException(status_code=400, detail="Current password is incorrect")

    if len(payload.new_password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters")

    new_salt = generate_salt()
    user.user_salt = new_salt
    user.user_pass = hash_password(payload.new_password, new_salt)
    await db.commit()
    return {"message": "Password updated successfully"}
