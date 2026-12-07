from datetime import date
from decimal import Decimal
import re
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_hr_feature, require_role, user_has_hr_feature
from app.models.attendance import Attendance
from app.models.department import Department
from app.models.user import User, UserRole
from app.schemas.auth import UserOut
from app.schemas.user import PasswordResetRequest, UserCreate, UserStatusUpdate, UserUpdate
from app.services.attendance_service import compute_attendance_hours
from app.services.auth_service import generate_salt, hash_password, verify_password
from app.services.settings_service import (
    get_company_break_hours,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_target_productive_hours,
    normalize_allowed_breaks,
)

router = APIRouter(prefix="/users", tags=["Users"])


def _redact_financial_fields(u: User) -> UserOut:
    u_dict = UserOut.model_validate(u).model_dump()
    u_dict["salary"] = Decimal("0.00")
    u_dict["bank_name"] = None
    u_dict["account_holder_name"] = None
    u_dict["account_no"] = None
    u_dict["ifsc_code"] = None
    return UserOut(**u_dict)


@router.get("", response_model=List[UserOut])
async def list_users(
    status_filter: Optional[int] = Query(default=None, alias="status"),
    role_filter: Optional[int] = Query(default=None, alias="role"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(User).order_by(User.user_id.desc())
    if current_user.user_type not in (UserRole.MASTER_ADMIN, UserRole.MANAGER, UserRole.HR):
        # Regular employees see ONLY members of their own department / team!
        if current_user.department_id is not None:
            stmt = stmt.where(User.department_id == current_user.department_id)
        elif current_user.designation:
            stmt = stmt.where(User.designation == current_user.designation)
        stmt = stmt.where(User.user_status == 1)
    else:
        if status_filter is not None:
            stmt = stmt.where(User.user_status == status_filter)
        if role_filter is not None:
            stmt = stmt.where(User.user_type == role_filter)

    res = await db.execute(stmt)
    users = res.scalars().all()

    can_see_salary = await user_has_hr_feature(db, current_user, "view_employee_salary_fields")
    if not can_see_salary:
        return [_redact_financial_fields(u) for u in users]

    return [UserOut.model_validate(u) for u in users]


def _derive_dept_code(dept_name: Optional[str], user_type: int) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\s]", " ", (dept_name or "").strip())
    words = [w for w in cleaned.split() if w]
    if words:
        if len(words) == 1:
            w = words[0].upper()
            if w in ("HUMAN", "HR"):
                return "HR"
            if len(w) <= 3:
                return w
            return w[:2]
        # Multi-word department: e.g. "Human Resources" -> "HR", "Web Development" -> "WD"
        initials = "".join(w[0].upper() for w in words[:3])
        return initials[:3] if len(initials) >= 2 else words[0][:2].upper()

    if user_type == UserRole.MASTER_ADMIN:
        return "AD"
    if user_type == UserRole.MANAGER:
        return "MG"
    if user_type == UserRole.HR:
        return "HR"
    return "EMP"


async def generate_next_employee_id(
    db: AsyncSession,
    department_id: Optional[int] = None,
    joining_date: Optional[date] = None,
    user_type: int = 5,
) -> str:
    dept_name: Optional[str] = None
    if department_id is not None:
        dept_res = await db.execute(select(Department.name).where(Department.id == department_id))
        dept_name = dept_res.scalar_one_or_none()
    dept_code = _derive_dept_code(dept_name, user_type)
    ref_date = joining_date or date.today()
    yymm = ref_date.strftime("%y%m")
    prefix = f"ND-{dept_code}{yymm}-"

    res = await db.execute(select(User.employee_id).where(User.employee_id.like(f"{prefix}%")))
    existing_ids = res.scalars().all()
    max_seq = 0
    for eid in existing_ids:
        tail = str(eid or "")[len(prefix):]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))

    seq = max_seq + 1
    while True:
        candidate = f"{prefix}{seq:02d}"
        chk = await db.execute(select(User.user_id).where(User.employee_id == candidate))
        if chk.scalar_one_or_none() is None:
            return candidate
        seq += 1


@router.get("/next-employee-id")
async def preview_next_employee_id(
    department_id: Optional[int] = Query(default=None),
    joining_date: Optional[date] = Query(default=None),
    user_type: int = Query(default=5),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_users", allow_manager=True)),
):
    emp_id = await generate_next_employee_id(
        db,
        department_id=department_id,
        joining_date=joining_date,
        user_type=user_type,
    )
    return {"employee_id": emp_id}


@router.get("/check-duplicate")
async def check_duplicate(
    field: str = Query(..., pattern="^(employee_id|login_user_name|user_email)$"),
    value: str = Query(...),
    exclude_user_id: Optional[int] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_users", allow_manager=True)),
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
    current_user: User = Depends(require_hr_feature("manage_users", allow_manager=True)),
):
    if payload.user_type == UserRole.MASTER_ADMIN and current_user.user_type != UserRole.MASTER_ADMIN:
        raise HTTPException(status_code=403, detail="Only Master Admin can create a Master Admin account")
    if len(payload.password.strip()) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")

    emp_id = (payload.employee_id or "").strip()
    if not emp_id:
        emp_id = await generate_next_employee_id(
            db,
            department_id=payload.department_id,
            joining_date=payload.joining_date,
            user_type=payload.user_type,
        )

    dup = await db.execute(
        select(User).where(
            or_(
                User.employee_id == emp_id,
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
        employee_id=emp_id,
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
        half_first_work_hours=payload.half_first_work_hours,
        half_first_start_time=payload.half_first_start_time,
        half_first_end_time=payload.half_first_end_time,
        half_first_allowed_breaks=(
            normalize_allowed_breaks(payload.half_first_allowed_breaks)
            if payload.half_first_allowed_breaks is not None
            else None
        ),
        half_second_work_hours=payload.half_second_work_hours,
        half_second_start_time=payload.half_second_start_time,
        half_second_end_time=payload.half_second_end_time,
        half_second_allowed_breaks=(
            normalize_allowed_breaks(payload.half_second_allowed_breaks)
            if payload.half_second_allowed_breaks is not None
            else None
        ),
        half_day_ot_buffer_hours=payload.half_day_ot_buffer_hours,
        short_leave_ot_buffer_hours=payload.short_leave_ot_buffer_hours,
        short_leave_can_cover=payload.short_leave_can_cover,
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
    if current_user.user_id != user_id and not await user_has_hr_feature(db, current_user, "view_employee_salary_fields"):
        return _redact_financial_fields(user)
    return UserOut.model_validate(user)


@router.put("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    payload: UserUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    can_manage_users = await user_has_hr_feature(db, current_user, "manage_users", allow_manager=True)
    can_manage_policies = await user_has_hr_feature(db, current_user, "manage_user_policies")
    can_view_salary = await user_has_hr_feature(db, current_user, "view_employee_salary_fields")
    is_admin = can_manage_users or can_manage_policies
    if current_user.user_id != user_id and not is_admin:
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    res = await db.execute(select(User).where(User.user_id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.user_type == UserRole.MASTER_ADMIN and current_user.user_type != UserRole.MASTER_ADMIN:
        raise HTTPException(status_code=403, detail="Only Master Admin can modify a Master Admin account")

    data = payload.model_dump(exclude_unset=True)
    if (
        "user_type" in data
        and data["user_type"] == UserRole.MASTER_ADMIN
        and current_user.user_type != UserRole.MASTER_ADMIN
    ):
        raise HTTPException(status_code=403, detail="Only Master Admin can assign the Master Admin role")

    # Non-admins (and Manager/HR editing their own record) cannot alter role/salary/balance/status/policies
    policy_fields = (
        "half_first_work_hours",
        "half_first_start_time",
        "half_first_end_time",
        "half_first_allowed_breaks",
        "half_second_work_hours",
        "half_second_start_time",
        "half_second_end_time",
        "half_second_allowed_breaks",
        "half_day_ot_buffer_hours",
        "short_leave_ot_buffer_hours",
        "short_leave_can_cover",
    )
    restricted_fields = ("salary", "productive_time", "user_type", "user_status", "paid_leave_balance") + policy_fields
    if not is_admin or (current_user.user_id == user_id and current_user.user_type != UserRole.MASTER_ADMIN):
        for restricted in restricted_fields:
            data.pop(restricted, None)
    else:
        if any(f in data for f in policy_fields) and not can_manage_policies:
            raise HTTPException(
                status_code=403,
                detail="Insufficient permissions to modify employee Half-Day or Short Leave policies",
            )
        if not can_manage_users and any(k not in policy_fields for k in data.keys()):
            raise HTTPException(status_code=403, detail="Insufficient permissions to edit employee profile details")
        financial_fields = ("salary", "bank_name", "account_holder_name", "account_no", "ifsc_code")
        if any(f in data for f in financial_fields) and not can_view_salary:
            raise HTTPException(status_code=403, detail="Insufficient permissions to edit salary or bank details")

    for bf in ("half_first_allowed_breaks", "half_second_allowed_breaks"):
        if bf in data and data[bf] is not None:
            data[bf] = normalize_allowed_breaks(data[bf])

    for hf in ("half_first_work_hours", "half_second_work_hours"):
        if hf in data and data[hf] is not None:
            if float(data[hf]) < 0.5 or float(data[hf]) > 12.0:
                raise HTTPException(status_code=400, detail="Half-Day work hours override must be between 0.5 and 12.0 hours.")

    for buf_f in ("half_day_ot_buffer_hours", "short_leave_ot_buffer_hours"):
        if buf_f in data and data[buf_f] is not None and float(data[buf_f]) < 0:
            raise HTTPException(status_code=400, detail="OT buffer hours cannot be negative.")

    policy_changed = any(f in data for f in (("productive_time",) + policy_fields))

    for k, v in data.items():
        setattr(user, k, v)

    if policy_changed:
        app_cfg = await get_or_create_settings(db)
        month_start = date.today().replace(day=1)
        rows_res = await db.execute(
            select(Attendance).where(
                and_(
                    Attendance.employee_id == user.employee_id,
                    Attendance.att_date >= month_start,
                    Attendance.in_time.isnot(None),
                    Attendance.out_time.isnot(None),
                    Attendance.is_absent == 0,
                    Attendance.missed_punch_penalty_hours == 0,
                )
            )
        )
        t_prod = get_target_productive_hours(app_cfg, user)
        ot_buf = get_ot_buffer_hours(app_cfg)
        comp_brk = get_company_break_hours(app_cfg)
        for att in rows_res.scalars().all():
            compute_attendance_hours(
                att,
                att.out_time,
                t_prod,
                ot_buffer_hours=ot_buf,
                company_break_hours=comp_brk,
                app_cfg=app_cfg,
                emp=user,
            )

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
    current_user: User = Depends(require_hr_feature("manage_users", allow_manager=True)),
):
    res = await db.execute(select(User).where(User.user_id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.user_type == UserRole.MASTER_ADMIN and current_user.user_type != UserRole.MASTER_ADMIN:
        raise HTTPException(status_code=403, detail="Only Master Admin can change Master Admin status")
    if current_user.user_id == user_id and not payload.user_status:
        raise HTTPException(status_code=400, detail="You cannot deactivate your own account")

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

    if len(payload.new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")

    new_salt = generate_salt()
    user.user_salt = new_salt
    user.user_pass = hash_password(payload.new_password, new_salt)
    await db.commit()
    return {"message": "Password updated successfully"}
