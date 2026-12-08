import calendar
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import require_hr_feature
from app.models.attendance import Attendance
from app.models.department import Department
from app.models.holiday import Holiday
from app.models.leave_request import LeaveRequest
from app.models.missed_punch import MissedPunchLog
from app.models.user import User, UserRole
from app.schemas.attendance import AdminAttendanceUpdate, AttendanceOut
from app.services.attendance_service import (
    compute_attendance_hours,
    get_break_remaining_seconds,
    get_local_now,
)
from app.services.audit_service import log_activity
from app.services.notification_service import create_notification
from app.services.salary_service import classify_day_status, load_month_context
from app.services.settings_service import (
    get_company_break_hours,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_target_productive_hours,
    parse_week_off_weekdays,
)

router = APIRouter(prefix="/admin/attendance", tags=["Admin Attendance"])


@router.get("/daily-summary")
async def get_daily_attendance_summary(
    target_date: Optional[date] = Query(default=None, alias="date"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("view_other_attendance")),
):
    """Real-time daily attendance summary for Today or any historical date."""
    d = target_date or date.today()
    today = date.today()
    now = get_local_now()
    app_cfg = await get_or_create_settings(db)
    weekoff_weekdays = parse_week_off_weekdays(getattr(app_cfg, "week_off_days", None))
    ot_buf = get_ot_buffer_hours(app_cfg)
    comp_brk = get_company_break_hours(app_cfg)

    users_res = await db.execute(
        select(User)
        .where(User.user_status == 1, User.user_type != UserRole.MASTER_ADMIN)
        .order_by(User.user_name.asc())
    )
    employees = users_res.scalars().all()
    emp_ids = [u.employee_id for u in employees]

    dept_res = await db.execute(select(Department))
    dept_map = {dep.id: dep.name for dep in dept_res.scalars().all()}

    hol_res = await db.execute(select(Holiday).where(Holiday.holiday_date == d))
    hol = hol_res.scalar_one_or_none()

    att_map = {}
    leave_map = {}
    mp_map = {}
    if emp_ids:
        att_res = await db.execute(
            select(Attendance).where(
                Attendance.employee_id.in_(emp_ids),
                Attendance.att_date == d,
            )
        )
        att_map = {a.employee_id: a for a in att_res.scalars().all()}

        lr_res = await db.execute(
            select(LeaveRequest).where(
                LeaveRequest.employee_id.in_(emp_ids),
                LeaveRequest.status == "approved",
                LeaveRequest.from_date <= d,
                LeaveRequest.to_date >= d,
            )
        )
        for lr in lr_res.scalars().all():
            leave_map[lr.employee_id] = lr

        mp_res = await db.execute(
            select(MissedPunchLog).where(
                MissedPunchLog.employee_id.in_(emp_ids),
                MissedPunchLog.att_date == d,
            )
        )
        mp_map = {m.employee_id: m for m in mp_res.scalars().all()}

    counts = {
        "total_staff": len(employees),
        "present": 0,
        "on_break": 0,
        "half_day": 0,
        "short_leave": 0,
        "on_leave": 0,
        "absent": 0,
        "missed_punch_out": 0,
        "not_marked": 0,
        "yesterday_missed_out": 0,
        "pending_missed_fix_requests": 0,
    }
    if emp_ids:
        yday = today - timedelta(days=1)
        y_res = await db.execute(
            select(Attendance).where(
                Attendance.employee_id.in_(emp_ids),
                Attendance.att_date == yday,
                Attendance.in_time.is_not(None),
                Attendance.out_time.is_(None),
                Attendance.is_absent == 0,
            )
        )
        counts["yesterday_missed_out"] = len(y_res.scalars().all())
        pend_res = await db.execute(
            select(MissedPunchLog).where(
                MissedPunchLog.employee_id.in_(emp_ids),
                MissedPunchLog.request_status == "pending",
            )
        )
        counts["pending_missed_fix_requests"] = len(pend_res.scalars().all())
    rows = []

    for emp in employees:
        att = att_map.get(emp.employee_id)
        lr = leave_map.get(emp.employee_id)
        mp_log = mp_map.get(emp.employee_id)
        target_prod = get_target_productive_hours(app_cfg, emp)
        classified = classify_day_status(
            cur=d,
            today=today,
            emp=emp,
            att=att,
            hol=hol,
            mp_log=mp_log,
            leave_req=lr,
            weekoff_weekdays=weekoff_weekdays,
            target_productive_override=target_prod,
            ot_buffer_override=ot_buf,
            company_break_override=comp_brk,
            app_cfg=app_cfg,
        )
        day_info = classified["day"]
        code = day_info["status_code"]
        active_break = getattr(att, "active_break_type", None) if (att and d == today) else None
        brk_rem = get_break_remaining_seconds(att, now) if (att and active_break) else 0
        if active_break and brk_rem <= 0:
            active_break = None

        is_missed_out = bool(
            (mp_log is not None and not (att and att.out_time))
            or (att and att.in_time and not att.out_time and d < today and not att.is_absent)
        )

        if att and att.in_time and not att.is_absent:
            counts["present"] += 1
        elif code == "leave":
            counts["on_leave"] += 1
        elif code == "absent":
            counts["absent"] += 1
        elif code in ("upcoming", "not_marked") or (d == today and not att):
            counts["not_marked"] += 1

        if active_break:
            counts["on_break"] += 1
        if code == "half_leave":
            counts["half_day"] += 1
        if code == "short_leave":
            counts["short_leave"] += 1
        if is_missed_out:
            counts["missed_punch_out"] += 1

        rows.append(
            {
                "employee_id": emp.employee_id,
                "user_name": emp.user_name,
                "designation": emp.designation,
                "department_name": dept_map.get(emp.department_id) if emp.department_id else None,
                "status_code": "not_marked" if (d == today and code in ("upcoming", "absent") and not att and not hol and d.weekday() not in weekoff_weekdays) else code,
                "status_label": "Not Marked" if (d == today and code in ("upcoming", "absent") and not att and not hol and d.weekday() not in weekoff_weekdays) else day_info["status_label"],
                "in_time": day_info.get("in_time"),
                "out_time": day_info.get("out_time"),
                "worked_hours": day_info.get("worked_hours", 0.0),
                "active_break_type": active_break,
                "break_remaining_seconds": brk_rem,
                "missed_punch_out": is_missed_out,
                "leave_duration": day_info.get("leave_duration"),
                "leave_type": day_info.get("leave_type"),
            }
        )

    return {
        "date": d.isoformat(),
        "is_today": d == today,
        "is_week_off": d.weekday() in weekoff_weekdays,
        "holiday_name": hol.holiday_name if hol else None,
        "counts": counts,
        "employees": rows,
    }


@router.get("")
async def get_employee_month_grid(
    employee_id: str = Query(...),
    month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("view_other_attendance")),
):
    user_res = await db.execute(select(User).where(User.employee_id == employee_id))
    emp = user_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    year, mon = map(int, month.split("-"))
    ctx = await load_month_context(db, employee_id, year, mon)
    days_in_month = ctx["days_in_month"]
    target_prod = get_target_productive_hours(ctx["app_cfg"], emp)
    ot_buf = get_ot_buffer_hours(ctx["app_cfg"])
    comp_brk = get_company_break_hours(ctx["app_cfg"])
    today = date.today()

    grid = []
    for d in range(1, days_in_month + 1):
        cur_date = date(year, mon, d)
        att = ctx["att_map"].get(cur_date)
        classified = classify_day_status(
            cur=cur_date,
            today=today,
            emp=emp,
            att=att,
            hol=ctx["hol_map"].get(cur_date),
            mp_log=ctx["mp_map"].get(cur_date),
            leave_req=ctx["leave_req_map"].get(cur_date),
            weekoff_weekdays=ctx["weekoff_weekdays"],
            target_productive_override=target_prod,
            ot_buffer_override=ot_buf,
            company_break_override=comp_brk,
            app_cfg=ctx["app_cfg"],
        )["day"]
        grid.append(
            {
                **classified,
                "attendance": AttendanceOut.model_validate(att) if att else None,
            }
        )

    return {
        "employee": {
            "user_id": emp.user_id,
            "employee_id": emp.employee_id,
            "user_name": emp.user_name,
            "productive_time": target_prod,
        },
        "month": month,
        "days": grid,
    }


@router.put("/{att_date}", response_model=AttendanceOut)
async def upsert_attendance_day(
    att_date: date,
    payload: AdminAttendanceUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("edit_other_attendance")),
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
    for slot, new_min in (
        ("lunch", payload.lunch_minutes or 0),
        ("power1", payload.power1_minutes or 0),
        ("power2", payload.power2_minutes or 0),
    ):
        prev_min = getattr(att, f"{slot}_minutes", 0) or 0
        prev_sec = getattr(att, f"{slot}_seconds", 0) or 0
        setattr(att, f"{slot}_minutes", new_min)
        if new_min != prev_min or prev_sec <= 0:
            setattr(att, f"{slot}_seconds", new_min * 60)
    att.break_total_seconds = (
        (att.lunch_seconds or 0) + (att.power1_seconds or 0) + (att.power2_seconds or 0)
    )
    att.break_used_seconds = att.break_total_seconds
    att.active_break_type = None
    att.is_paid_leave = payload.is_paid_leave
    att.leave_duration = payload.leave_duration
    att.half_slot = payload.half_slot
    att.short_start_time = payload.short_start_time
    att.short_end_time = payload.short_end_time
    att.short_leave_hours = float(payload.short_leave_hours or 0.0)
    att.leave_type = payload.leave_type
    att.leave_reason = payload.leave_reason
    att.leave_status = payload.leave_status
    att.is_absent = payload.is_absent

    # Recompute OT & worked hours
    if att.ot_in and att.ot_out:
        manual_ot = max(0.0, (att.ot_out - att.ot_in).total_seconds() / 3600.0)
        att.manual_ot_hours = Decimal(f"{manual_ot:.2f}")
    else:
        att.manual_ot_hours = Decimal("0.00")

    if att.in_time and att.out_time and not att.is_absent:
        app_cfg = await get_or_create_settings(db)
        compute_attendance_hours(
            att,
            att.out_time,
            get_target_productive_hours(app_cfg, emp),
            ot_buffer_hours=get_ot_buffer_hours(app_cfg),
            company_break_hours=get_company_break_hours(app_cfg),
            app_cfg=app_cfg,
            emp=emp,
        )
    else:
        att.worked_hours = 0.0
        att.productive_hours = 0.0
        att.additional_hours = 0.0
        att.auto_ot_hours = Decimal("0.00")
        att.total_ot_hours = att.manual_ot_hours

    in_lbl = att.in_time.strftime("%I:%M %p").lstrip("0") if att.in_time else "Not set"
    out_lbl = att.out_time.strftime("%I:%M %p").lstrip("0") if att.out_time else "Not set"
    summary_txt = (
        f"Marked {emp.user_name} absent on {att_date}."
        if att.is_absent
        else f"Updated {emp.user_name}'s attendance for {att_date} (IN {in_lbl}, OUT {out_lbl})."
    )
    await log_activity(db, current_user, "Attendance", summary_txt)
    await db.flush()
    if emp.employee_id and emp.employee_id != current_user.employee_id:
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=emp.employee_id,
            notif_type="attendance_updated",
            title="Attendance Updated",
            message=(
                f"Your attendance for {att_date.strftime('%d %b %Y')} was marked absent."
                if att.is_absent
                else f"Your attendance for {att_date.strftime('%d %b %Y')} was updated (IN {in_lbl}, OUT {out_lbl})."
            ),
            reference_id=att.id,
        )
    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)
