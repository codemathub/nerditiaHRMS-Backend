from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.attendance import Attendance
from app.models.leave_request import LeaveRequest
from app.models.user import User, UserRole
from app.schemas.leave import (
    IssuePaidLeaveRequest,
    LeaveRequestCreate,
    LeaveRequestOut,
    TakePaidLeaveRequest,
)
from app.services.email_service import send_email
from app.services.notification_service import create_notification

router = APIRouter(prefix="/leaves", tags=["Leaves"])


@router.post("/request", response_model=LeaveRequestOut, status_code=201)
async def submit_leave_request(
    payload: LeaveRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if payload.to_date < payload.from_date:
        raise HTTPException(status_code=400, detail="to_date cannot be earlier than from_date")

    lr = LeaveRequest(
        employee_id=current_user.employee_id,
        from_date=payload.from_date,
        to_date=payload.to_date,
        reason=payload.reason.strip(),
        status="pending",
        leave_type=payload.leave_type,
        is_paid=payload.is_paid,
    )
    db.add(lr)
    await db.flush()

    # Notify HR and Master Admin
    hr_res = await db.execute(
        select(User).where(User.user_type.in_([UserRole.MASTER_ADMIN, UserRole.HR]), User.user_status == 1)
    )
    for recipient in hr_res.scalars().all():
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=recipient.employee_id,
            notif_type="leave_request",
            title="New Leave Request",
            message=f"{current_user.user_name} requested {payload.leave_type} leave ({payload.from_date} to {payload.to_date})",
            reference_id=lr.id,
        )
        await send_email(
            recipient.user_email,
            f"New Leave Request from {current_user.user_name}",
            f"<p><strong>{current_user.user_name}</strong> requested {payload.leave_type} leave from {payload.from_date} to {payload.to_date}.</p><p>Reason: {lr.reason}</p>",
        )

    await db.commit()
    await db.refresh(lr)
    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = current_user.user_name
    return out


@router.get("")
async def list_leaves(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    scope: str = Query(default="all"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(LeaveRequest, User.user_name).join(
        User, User.employee_id == LeaveRequest.employee_id
    )
    is_hr_admin = current_user.user_type in (UserRole.MASTER_ADMIN, UserRole.HR)
    if scope == "my" or not is_hr_admin:
        stmt = stmt.where(LeaveRequest.employee_id == current_user.employee_id)
    if status_filter:
        stmt = stmt.where(LeaveRequest.status == status_filter)
    stmt = stmt.order_by(LeaveRequest.id.desc())

    res = await db.execute(stmt)
    items = []
    for lr, emp_name in res.all():
        out = LeaveRequestOut.model_validate(lr)
        out.employee_name = emp_name
        items.append(out)
    return items


@router.get("/{leave_id}", response_model=LeaveRequestOut)
async def get_leave(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(LeaveRequest, User.user_name)
        .join(User, User.employee_id == LeaveRequest.employee_id)
        .where(LeaveRequest.id == leave_id)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="Leave request not found")
    lr, emp_name = row

    if lr.employee_id != current_user.employee_id and current_user.user_type not in (
        UserRole.MASTER_ADMIN,
        UserRole.HR,
    ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = emp_name
    return out


@router.post("/{leave_id}/approve", response_model=LeaveRequestOut)
async def approve_leave(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if lr.status == "approved":
        raise HTTPException(status_code=400, detail="Leave request is already approved")

    emp_res = await db.execute(select(User).where(User.employee_id == lr.employee_id))
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    num_days = (lr.to_date - lr.from_date).days + 1
    deduct_per_day = Decimal("0.5") if lr.leave_type == "half" else Decimal("1.0")
    total_deduct = deduct_per_day * num_days

    if lr.is_paid:
        emp.paid_leave_balance = max(Decimal("0.00"), Decimal(emp.paid_leave_balance) - total_deduct)

    # Create or update attendance rows for each date in range
    cur_date = lr.from_date
    while cur_date <= lr.to_date:
        att_res = await db.execute(
            select(Attendance).where(
                Attendance.employee_id == lr.employee_id,
                Attendance.att_date == cur_date,
            )
        )
        att = att_res.scalar_one_or_none()
        if not att:
            att = Attendance(employee_id=lr.employee_id, att_date=cur_date)
            db.add(att)
        att.is_paid_leave = 1 if lr.is_paid else 0
        att.leave_duration = lr.leave_type or "full"
        att.leave_type = "paid" if lr.is_paid else "unpaid"
        att.leave_reason = lr.reason[:255]
        att.worked_hours = 0.0
        att.productive_hours = 0.0
        if not lr.is_paid:
            att.is_absent = 1
        cur_date += timedelta(days=1)

    lr.status = "approved"
    lr.hr_employee_id = current_user.employee_id
    lr.processed_at = datetime.now()

    await create_notification(
        db,
        from_employee_id=current_user.employee_id,
        to_employee_id=lr.employee_id,
        notif_type="leave_approved",
        title="Leave Approved",
        message=f"Your leave ({lr.from_date} to {lr.to_date}) has been approved.",
        reference_id=lr.id,
    )
    await send_email(
        emp.user_email,
        "Your Leave Request Was Approved",
        f"<p>Hi {emp.user_name},</p><p>Your leave request from <strong>{lr.from_date}</strong> to <strong>{lr.to_date}</strong> has been approved.</p>",
    )

    await db.commit()
    await db.refresh(lr)
    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = emp.user_name
    return out


@router.post("/{leave_id}/reject", response_model=LeaveRequestOut)
async def reject_leave(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")

    lr.status = "rejected"
    lr.hr_employee_id = current_user.employee_id
    lr.processed_at = datetime.now()

    await create_notification(
        db,
        from_employee_id=current_user.employee_id,
        to_employee_id=lr.employee_id,
        notif_type="leave_rejected",
        title="Leave Rejected",
        message=f"Your leave ({lr.from_date} to {lr.to_date}) was rejected.",
        reference_id=lr.id,
    )

    await db.commit()
    await db.refresh(lr)
    return LeaveRequestOut.model_validate(lr)


@router.post("/{leave_id}/cancel", response_model=LeaveRequestOut)
async def cancel_leave(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")

    if lr.status == "approved":
        emp_res = await db.execute(select(User).where(User.employee_id == lr.employee_id))
        emp = emp_res.scalar_one_or_none()
        num_days = (lr.to_date - lr.from_date).days + 1
        restore_per_day = Decimal("0.5") if lr.leave_type == "half" else Decimal("1.0")
        if emp and lr.is_paid:
            emp.paid_leave_balance = Decimal(emp.paid_leave_balance) + (restore_per_day * num_days)

        cur_date = lr.from_date
        while cur_date <= lr.to_date:
            att_res = await db.execute(
                select(Attendance).where(
                    Attendance.employee_id == lr.employee_id,
                    Attendance.att_date == cur_date,
                )
            )
            att = att_res.scalar_one_or_none()
            if att:
                att.is_paid_leave = 0
                att.leave_type = None
                att.leave_reason = None
                att.is_absent = 0
            cur_date += timedelta(days=1)

    lr.status = "cancelled"
    lr.hr_employee_id = current_user.employee_id
    lr.processed_at = datetime.now()

    await create_notification(
        db,
        from_employee_id=current_user.employee_id,
        to_employee_id=lr.employee_id,
        notif_type="leave_cancelled",
        title="Leave Cancelled",
        message=f"Your leave ({lr.from_date} to {lr.to_date}) has been cancelled.",
        reference_id=lr.id,
    )

    await db.commit()
    await db.refresh(lr)
    return LeaveRequestOut.model_validate(lr)


@router.post("/issue-paid")
async def issue_paid_leave(
    payload: IssuePaidLeaveRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    emp_res = await db.execute(select(User).where(User.employee_id == payload.employee_id))
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    deduct = Decimal("0.5") if payload.leave_duration == "half" else Decimal("1.0")
    emp.paid_leave_balance = max(Decimal("0.00"), Decimal(emp.paid_leave_balance) - deduct)

    att_res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == payload.employee_id,
            Attendance.att_date == payload.leave_date,
        )
    )
    att = att_res.scalar_one_or_none()
    if not att:
        att = Attendance(employee_id=payload.employee_id, att_date=payload.leave_date)
        db.add(att)
    att.is_paid_leave = 1
    att.leave_duration = payload.leave_duration
    att.leave_type = "paid"
    att.leave_reason = (payload.reason or "HR Issued Paid Leave")[:255]

    await db.commit()
    return {"message": "Paid leave issued successfully", "paid_leave_balance": float(emp.paid_leave_balance)}


@router.post("/take-paid")
async def take_paid_leave(
    payload: TakePaidLeaveRequest = TakePaidLeaveRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target_date = payload.leave_date or date.today()
    deduct = Decimal("0.5") if payload.leave_duration == "half" else Decimal("1.0")
    if Decimal(current_user.paid_leave_balance) < deduct:
        raise HTTPException(status_code=400, detail="Insufficient paid leave balance")

    # Max 1 paid leave per month (self-service rule from dashboard.php L198)
    month_start = date(target_date.year, target_date.month, 1)
    next_month = date(target_date.year + (1 if target_date.month == 12 else 0), (target_date.month % 12) + 1, 1)
    existing_paid = await db.execute(
        select(Attendance).where(
            and_(
                Attendance.employee_id == current_user.employee_id,
                Attendance.att_date >= month_start,
                Attendance.att_date < next_month,
                Attendance.is_paid_leave == 1,
            )
        )
    )
    if existing_paid.scalars().first():
        raise HTTPException(status_code=400, detail="Maximum 1 self-service paid leave allowed per month")

    current_user.paid_leave_balance = Decimal(current_user.paid_leave_balance) - deduct
    att_res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == target_date,
        )
    )
    att = att_res.scalar_one_or_none()
    if not att:
        att = Attendance(employee_id=current_user.employee_id, att_date=target_date)
        db.add(att)
    att.is_paid_leave = 1
    att.leave_duration = payload.leave_duration
    att.leave_type = "paid"
    att.leave_reason = (payload.reason or "Self Paid Leave")[:255]

    await db.commit()
    return {
        "message": "Paid leave applied successfully",
        "paid_leave_balance": float(current_user.paid_leave_balance),
    }
