from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.attendance import Attendance
from app.models.user import User, UserRole
from app.schemas.attendance import AttendanceOut, BreakRequest, MarkInRequest
from app.services.attendance_service import (
    BREAK_DURATIONS_MINUTES,
    apply_grace_period,
    compute_attendance_hours,
    get_break_remaining_seconds,
    get_local_now,
    get_ot_unlock_time,
)
from app.services.location_service import enforce_office_geofence, reverse_geocode
from app.services.settings_service import get_or_create_settings

router = APIRouter(prefix="/attendance", tags=["Attendance"])


@router.get("/today")
async def get_today_attendance(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    att = res.scalar_one_or_none()
    now = get_local_now()
    ot_unlock_at = get_ot_unlock_time(att, float(current_user.productive_time)) if att else None
    break_remaining = get_break_remaining_seconds(att, now) if att else 0

    app_cfg = await get_or_create_settings(db)
    break_unlock_parts = [int(p) for p in (app_cfg.break_unlock_time or "13:45").split(":")]
    break_unlock_time = time(break_unlock_parts[0], break_unlock_parts[1], 0)

    return {
        "attendance": AttendanceOut.model_validate(att) if att else None,
        "server_time": now.isoformat(),
        "breaks_unlocked": now.time() >= break_unlock_time,
        "break_remaining_seconds": break_remaining,
        "ot_unlock_at": ot_unlock_at.isoformat() if ot_unlock_at else None,
        "ot_unlocked": bool(ot_unlock_at and now >= ot_unlock_at),
        "settings": {
            "check_in_time": app_cfg.check_in_time,
            "check_out_time": app_cfg.check_out_time,
            "office_name": app_cfg.office_name,
            "office_latitude": app_cfg.office_latitude,
            "office_longitude": app_cfg.office_longitude,
            "office_radius_meters": app_cfg.office_radius_meters,
        },
    }


@router.get("/break-queue")
async def get_break_queue(
    scope: str = Query(default="all"),
    target_date: Optional[date] = Query(default=None, alias="date"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Used by BreakQueue (roles 1,2,3) and EmpBreakQueue (roles 2-7)."""
    q_date = target_date or date.today()
    stmt = (
        select(Attendance, User.user_name, User.designation)
        .join(User, User.employee_id == Attendance.employee_id)
        .where(Attendance.att_date == q_date)
    )
    if scope == "my" or current_user.user_type not in (UserRole.MASTER_ADMIN, UserRole.MANAGER, UserRole.HR):
        stmt = stmt.where(Attendance.employee_id == current_user.employee_id)

    res = await db.execute(stmt.order_by(Attendance.in_time.asc()))
    now = get_local_now()
    rows = []
    for att, user_name, designation in res.all():
        rem = get_break_remaining_seconds(att, now)
        rows.append(
            {
                "id": att.id,
                "employee_id": att.employee_id,
                "user_name": user_name,
                "designation": designation,
                "att_date": att.att_date,
                "in_time": att.in_time,
                "out_time": att.out_time,
                "lunch_minutes": att.lunch_minutes or 0,
                "power1_minutes": att.power1_minutes or 0,
                "power2_minutes": att.power2_minutes or 0,
                "break_started_at": att.break_started_at,
                "break_ended_at": att.break_ended_at,
                "break_total_seconds": att.break_total_seconds or 0,
                "break_remaining_seconds": rem,
                "on_break_now": rem > 0,
                "in_location": att.in_location,
                "out_location": att.out_location,
            }
        )
    return rows


@router.post("/mark-in", response_model=AttendanceOut)
async def mark_in(
    payload: MarkInRequest = MarkInRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    existing = res.scalar_one_or_none()
    if existing and (existing.in_time or existing.is_absent or existing.is_paid_leave):
        raise HTTPException(status_code=400, detail="Attendance already marked for today")

    app_cfg = await get_or_create_settings(db)
    enforce_office_geofence(
        payload.latitude,
        payload.longitude,
        office_lat=app_cfg.office_latitude,
        office_lon=app_cfg.office_longitude,
        office_radius=app_cfg.office_radius_meters,
    )
    friendly_loc = await reverse_geocode(payload.latitude, payload.longitude)

    now = get_local_now()
    in_time = apply_grace_period(
        now,
        check_in_time_str=app_cfg.check_in_time or "09:30",
        grace_minutes=app_cfg.grace_minutes if app_cfg.grace_minutes is not None else 10,
    )

    if existing:
        existing.in_time = in_time
        existing.in_latitude = payload.latitude
        existing.in_longitude = payload.longitude
        existing.in_location = friendly_loc
        att = existing
    else:
        att = Attendance(
            employee_id=current_user.employee_id,
            att_date=today,
            in_time=in_time,
            in_latitude=payload.latitude,
            in_longitude=payload.longitude,
            in_location=friendly_loc,
        )
        db.add(att)

    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)


@router.post("/mark-out", response_model=AttendanceOut)
async def mark_out(
    payload: MarkInRequest = MarkInRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    att = res.scalar_one_or_none()
    if not att or not att.in_time:
        raise HTTPException(status_code=400, detail="You must Mark IN before Marking OUT")
    if att.out_time:
        raise HTTPException(status_code=400, detail="Already Marked OUT today")

    friendly_out_loc = await reverse_geocode(payload.latitude, payload.longitude)
    att.out_latitude = payload.latitude
    att.out_longitude = payload.longitude
    att.out_location = friendly_out_loc

    now = get_local_now()
    compute_attendance_hours(att, now, float(current_user.productive_time))
    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)


@router.post("/mark-absent", response_model=AttendanceOut)
async def mark_absent(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    if res.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Attendance record already exists for today")

    att = Attendance(
        employee_id=current_user.employee_id,
        att_date=today,
        is_absent=1,
        worked_hours=0.0,
        productive_hours=0.0,
        additional_hours=0.0,
    )
    db.add(att)
    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)


@router.post("/break", response_model=AttendanceOut)
async def take_break(
    payload: BreakRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    btype = payload.break_type.lower().strip()
    if btype not in BREAK_DURATIONS_MINUTES:
        raise HTTPException(status_code=400, detail="Invalid break type (use lunch, power1, power2)")

    now = get_local_now()
    if now.time() < time(13, 45, 0):
        raise HTTPException(status_code=400, detail="Breaks are disabled before 1:45 PM")

    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    att = res.scalar_one_or_none()
    if not att or not att.in_time:
        raise HTTPException(status_code=400, detail="Mark IN first before taking a break")
    if att.out_time:
        raise HTTPException(status_code=400, detail="Cannot take a break after Marking OUT")

    col_name = f"{btype}_minutes"
    if (getattr(att, col_name) or 0) > 0:
        raise HTTPException(status_code=400, detail=f"{btype.title()} break already used today")

    mins = BREAK_DURATIONS_MINUTES[btype]
    setattr(att, col_name, mins)
    att.break_started_at = now
    att.break_ended_at = now + timedelta(minutes=mins)
    att.break_total_seconds = (att.break_total_seconds or 0) + mins * 60

    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)


@router.get("/break-remaining")
async def break_remaining(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    att = res.scalar_one_or_none()
    rem = get_break_remaining_seconds(att) if att else 0
    return {"remaining_seconds": rem}


@router.post("/ot-in", response_model=AttendanceOut)
async def ot_in(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    att = res.scalar_one_or_none()
    if not att or not att.in_time:
        raise HTTPException(status_code=400, detail="Mark IN first")
    if att.ot_in:
        raise HTTPException(status_code=400, detail="OT already started today")

    now = get_local_now()
    unlock_at = get_ot_unlock_time(att, float(current_user.productive_time))
    if unlock_at and now < unlock_at:
        raise HTTPException(
            status_code=400,
            detail=f"OT unlocks at {unlock_at.strftime('%I:%M %p')} (1 hour buffer after shift)",
        )

    att.ot_in = now
    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)


@router.post("/ot-out", response_model=AttendanceOut)
async def ot_out(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    att = res.scalar_one_or_none()
    if not att or not att.ot_in:
        raise HTTPException(status_code=400, detail="OT IN has not been marked")
    if att.ot_out:
        raise HTTPException(status_code=400, detail="OT OUT already marked today")

    now = get_local_now()
    manual_ot = max(0.0, (now - att.ot_in).total_seconds() / 3600.0)
    att.ot_out = now
    att.manual_ot_hours = Decimal(f"{manual_ot:.2f}")
    auto_ot = float(att.auto_ot_hours or 0)
    att.total_ot_hours = Decimal(f"{(auto_ot + manual_ot):.2f}")

    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)
