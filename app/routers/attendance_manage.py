import calendar
from datetime import date, datetime
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import require_role
from app.models.attendance import Attendance
from app.models.user import User, UserRole
from app.schemas.attendance import AdminAttendanceUpdate, AttendanceOut
from app.services.attendance_service import compute_attendance_hours

router = APIRouter(prefix="/admin/attendance", tags=["Admin Attendance"])


@router.get("")
async def get_employee_month_grid(
    employee_id: str = Query(...),
    month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    user_res = await db.execute(select(User).where(User.employee_id == employee_id))
    emp = user_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    year, mon = map(int, month.split("-"))
    days_in_month = calendar.monthrange(year, mon)[1]
    start_date = date(year, mon, 1)
    end_date = date(year, mon, days_in_month)

    att_res = await db.execute(
        select(Attendance).where(
            and_(
                Attendance.employee_id == employee_id,
                Attendance.att_date >= start_date,
                Attendance.att_date <= end_date,
            )
        )
    )
    att_map = {a.att_date: a for a in att_res.scalars().all()}

    grid = []
    for d in range(1, days_in_month + 1):
        cur_date = date(year, mon, d)
        att = att_map.get(cur_date)
        grid.append(
            {
                "date": cur_date.isoformat(),
                "day_name": cur_date.strftime("%a"),
                "attendance": AttendanceOut.model_validate(att) if att else None,
            }
        )

    return {
        "employee": {
            "user_id": emp.user_id,
            "employee_id": emp.employee_id,
            "user_name": emp.user_name,
            "productive_time": float(emp.productive_time),
        },
        "month": month,
        "days": grid,
    }


@router.put("/{att_date}", response_model=AttendanceOut)
async def upsert_attendance_day(
    att_date: date,
    payload: AdminAttendanceUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    user_res = await db.execute(select(User).where(User.employee_id == payload.employee_id))
    emp = user_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == payload.employee_id,
            Attendance.att_date == att_date,
        )
    )
    att = res.scalar_one_or_none()
    if not att:
        att = Attendance(employee_id=payload.employee_id, att_date=att_date)
        db.add(att)

    att.in_time = payload.in_time
    att.out_time = payload.out_time
    att.lunch_minutes = payload.lunch_minutes
    att.power1_minutes = payload.power1_minutes
    att.power2_minutes = payload.power2_minutes
    att.ot_in = payload.ot_in
    att.ot_out = payload.ot_out
    att.is_paid_leave = payload.is_paid_leave
    att.leave_duration = payload.leave_duration
    att.leave_type = payload.leave_type
    att.leave_reason = payload.leave_reason
    att.is_absent = payload.is_absent

    # Recompute OT & worked hours
    if att.ot_in and att.ot_out:
        manual_ot = max(0.0, (att.ot_out - att.ot_in).total_seconds() / 3600.0)
        att.manual_ot_hours = Decimal(f"{manual_ot:.2f}")
    else:
        att.manual_ot_hours = Decimal("0.00")

    if att.in_time and att.out_time and not att.is_absent:
        compute_attendance_hours(att, att.out_time, float(emp.productive_time))
    else:
        att.worked_hours = 0.0
        att.productive_hours = 0.0
        att.additional_hours = 0.0
        att.auto_ot_hours = Decimal("0.00")
        att.total_ot_hours = att.manual_ot_hours

    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)
