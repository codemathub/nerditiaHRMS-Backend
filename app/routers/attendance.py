from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role, user_has_hr_feature
from app.models.attendance import Attendance
from app.models.notification import Notification
from app.models.user import User, UserRole
from app.schemas.attendance import AttendanceOut, BreakEndRequest, BreakRequest, MarkInRequest
from app.services.attendance_service import (
    apply_grace_period,
    check_breaks_unlocked,
    compute_attendance_hours,
    compute_break_overage_deduction,
    finalize_active_break_for_checkout,
    finalize_break,
    finalize_expired_break,
    get_allowed_breaks_for_day,
    get_break_carryover_seconds,
    get_break_duration_minutes,
    get_break_remaining_seconds,
    get_break_summary,
    get_local_now,
    get_ot_unlock_time,
    get_slot_used_seconds,
    get_total_break_seconds,
    is_break_used,
)
from app.services.location_service import (
    enforce_office_geofence,
    is_within_office_geofence,
    reverse_geocode,
)
from app.services.notification_service import create_notification
from app.services.settings_service import (
    get_company_break_hours,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_target_productive_hours,
    serialize_effective_settings,
)
from app.services.sync_service import bump_domains

router = APIRouter(prefix="/attendance", tags=["Attendance"])

import asyncio as _asyncio
_emp_mutation_locks: dict[str, _asyncio.Lock] = {}


def _get_emp_lock(employee_id: str) -> _asyncio.Lock:
    lock = _emp_mutation_locks.get(employee_id)
    if lock is None:
        lock = _asyncio.Lock()
        _emp_mutation_locks[employee_id] = lock
    return lock

_BREAK_LABELS = {
    "lunch": "Lunch Break",
    "power1": "Power Break 1",
    "power2": "Power Break 2",
}


async def _recompute_if_checked_out(
    db: AsyncSession,
    att: Optional[Attendance],
    app_cfg=None,
    emp: Optional[User] = None,
) -> None:
    """Recompute worked/productive/buffer/OT whenever breaks are finalized on an already checked-out row."""
    if not att or not att.in_time or not att.out_time or att.is_absent:
        return
    if emp is None:
        emp_res = await db.execute(select(User).where(User.employee_id == att.employee_id))
        emp = emp_res.scalar_one_or_none()
    if app_cfg is None:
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


async def _create_break_notif_once(
    db: AsyncSession,
    *,
    employee_id: str,
    notif_type: str,
    title: str,
    message: str,
    att: Attendance,
) -> bool:
    """Avoid duplicate break_ending_soon / break_auto_closed DB notifications for the same break slot."""
    existing = await db.execute(
        select(Notification.id).where(
            and_(
                Notification.to_employee_id == employee_id,
                Notification.type == notif_type,
                Notification.reference_id == att.id,
                Notification.title == title,
            )
        )
    )
    if existing.scalar_one_or_none() is not None:
        return False
    await create_notification(
        db,
        from_employee_id=employee_id,
        to_employee_id=employee_id,
        notif_type=notif_type,
        title=title,
        message=message,
        reference_id=att.id,
    )
    return True


async def _auto_close_expired_break(
    db: AsyncSession,
    att: Optional[Attendance],
    now: datetime,
    app_cfg=None,
    emp: Optional[User] = None,
    notify: bool = True,
) -> Optional[str]:
    """Auto-close an expired break at its allowed cap, recalculate checkout hours if set, and notify user."""
    if not att or not getattr(att, "active_break_type", None):
        return None
    prev_type = att.active_break_type
    if not finalize_expired_break(att, now):
        return None
    await _recompute_if_checked_out(db, att, app_cfg=app_cfg, emp=emp)
    if notify:
        label = _BREAK_LABELS.get(prev_type, "Break")
        used_sec = get_slot_used_seconds(att, prev_type)
        mins_lbl = f"{max(1, int(round(used_sec / 60.0)))}m" if used_sec > 0 else "allowed time"
        await _create_break_notif_once(
            db,
            employee_id=att.employee_id,
            notif_type="break_auto_closed",
            title=f"{label} Auto-Closed",
            message=f"Your {label} reached its {mins_lbl} limit and was automatically closed. Shift time resumed.",
            att=att,
        )
    bump_domains("attendance", "reports", "notifications")
    return prev_type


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
    app_cfg = await get_or_create_settings(db)
    auto_closed_type = None

    target_prod = get_target_productive_hours(app_cfg, current_user)
    ot_buf = get_ot_buffer_hours(app_cfg)
    company_brk = get_company_break_hours(app_cfg)
    ot_unlock_at = (
        get_ot_unlock_time(
            att,
            target_prod,
            ot_buffer_hours=ot_buf,
            company_break_hours=company_brk,
            app_cfg=app_cfg,
            emp=current_user,
        )
        if att
        else None
    )
    break_remaining = get_break_remaining_seconds(att, now) if att else 0
    breaks_unlocked, unlock_reason = check_breaks_unlocked(att, now, app_cfg, emp=current_user)
    break_summary = get_break_summary(att, app_cfg, emp=current_user)
    from app.services.checkout_reminder_service import compute_checkout_reminder_time
    checkout_rem_at = compute_checkout_reminder_time(att, app_cfg, emp=current_user) if att else None
    grace_m = int(getattr(app_cfg, "grace_minutes", 10) if getattr(app_cfg, "grace_minutes", None) is not None else 10)

    return {
        "attendance": AttendanceOut.model_validate(att) if att else None,
        "server_time": now.isoformat(),
        "auto_closed_break": auto_closed_type,
        "breaks_unlocked": breaks_unlocked,
        "break_unlock_reason": unlock_reason,
        "break_remaining_seconds": break_remaining,
        "break_summary": break_summary,
        "ot_unlock_at": ot_unlock_at.isoformat() if ot_unlock_at else None,
        "ot_unlocked": bool(ot_unlock_at and now >= ot_unlock_at),
        "expected_checkout_reminder_at": checkout_rem_at.isoformat() if checkout_rem_at else None,
        "checkout_reminder_grace_minutes": max(0, grace_m),
        "settings": serialize_effective_settings(app_cfg, emp=current_user),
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
        select(Attendance, User)
        .join(User, User.employee_id == Attendance.employee_id)
        .where(Attendance.att_date == q_date)
    )
    if scope != "my" and current_user.user_type == UserRole.HR:
        if not await user_has_hr_feature(db, current_user, "view_break_queue"):
            raise HTTPException(status_code=403, detail="Insufficient permissions for team Break Queue")
    if scope == "my" or current_user.user_type not in (UserRole.MASTER_ADMIN, UserRole.MANAGER, UserRole.HR):
        stmt = stmt.where(Attendance.employee_id == current_user.employee_id)

    res = await db.execute(stmt.order_by(Attendance.in_time.asc()))
    now = get_local_now()
    app_cfg = await get_or_create_settings(db)
    rows = []
    dirty = False
    for att, emp_u in res.all():
        user_name = emp_u.user_name
        designation = emp_u.designation
        if await _auto_close_expired_break(db, att, now, app_cfg=app_cfg, emp=emp_u, notify=True):
            dirty = True
        rem = get_break_remaining_seconds(att, now)
        lunch_sec = get_slot_used_seconds(att, "lunch")
        p1_sec = get_slot_used_seconds(att, "power1")
        p2_sec = get_slot_used_seconds(att, "power2")
        total_sec = get_total_break_seconds(att)
        carryover_sec = get_break_carryover_seconds(att, app_cfg, emp=emp_u)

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
                "lunch_seconds": lunch_sec,
                "power1_seconds": p1_sec,
                "power2_seconds": p2_sec,
                "lunch_used": is_break_used(att, "lunch"),
                "power1_used": is_break_used(att, "power1"),
                "power2_used": is_break_used(att, "power2"),
                "active_break_type": getattr(att, "active_break_type", None),
                "break_started_at": att.break_started_at,
                "break_ended_at": att.break_ended_at,
                "break_total_seconds": total_sec,
                "break_carryover_seconds": carryover_sec,
                "break_remaining_seconds": rem,
                "on_break_now": rem > 0,
                "worked_hours": att.worked_hours or 0.0,
                "is_paid_leave": att.is_paid_leave or 0,
                "is_absent": att.is_absent or 0,
                "leave_type": getattr(att, "leave_type", None),
                "leave_duration": att.leave_duration,
                "half_slot": getattr(att, "half_slot", None),
                "short_start_time": getattr(att, "short_start_time", None),
                "short_end_time": getattr(att, "short_end_time", None),
                "short_leave_hours": float(getattr(att, "short_leave_hours", 0.0) or 0.0),
                "leave_status": getattr(att, "leave_status", None),
                "in_location": att.in_location,
                "out_location": att.out_location,
            }
        )
    if dirty:
        await db.commit()
    return rows


async def _get_clean_english_location(
    location_name: Optional[str],
    lat: Optional[Decimal],
    lon: Optional[Decimal],
) -> Optional[str]:
    """Ensure attendance locations are strictly in clean English. If Hindi/Devanagari is detected, resolve via Nominatim."""
    if location_name and location_name.strip():
        val = location_name.strip()
        if not any("\u0900" <= c <= "\u097F" for c in val):
            return val[:250]
    return await reverse_geocode(lat, lon)


@router.post("/mark-in", response_model=AttendanceOut)
async def mark_in(
    payload: MarkInRequest = MarkInRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
  async with _get_emp_lock(current_user.employee_id):
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    existing = res.scalar_one_or_none()
    # Allow punching IN when employee has an approved Half Day or Short Leave (not a Full Day leave)
    is_full_leave = bool(
        existing and existing.is_paid_leave and (existing.leave_duration or "full").lower() == "full"
    )
    if existing and (existing.in_time or existing.is_absent or is_full_leave):
        raise HTTPException(status_code=400, detail="Attendance already marked for today")

    app_cfg = await get_or_create_settings(db)
    enforce_office_geofence(
        payload.latitude,
        payload.longitude,
        office_lat=app_cfg.office_latitude,
        office_lon=app_cfg.office_longitude,
        office_radius=app_cfg.office_radius_meters,
        geofence_enabled=bool(getattr(app_cfg, "geofence_enabled", 1)),
        accuracy=payload.accuracy,
    )
    friendly_loc = await _get_clean_english_location(
        payload.location_name,
        payload.latitude,
        payload.longitude,
    )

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

    app_cfg = await get_or_create_settings(db)
    enforce_office_geofence(
        payload.latitude,
        payload.longitude,
        office_lat=app_cfg.office_latitude,
        office_lon=app_cfg.office_longitude,
        office_radius=app_cfg.office_radius_meters,
        geofence_enabled=bool(getattr(app_cfg, "geofence_enabled", 1)),
        accuracy=payload.accuracy,
    )
    friendly_out_loc = await _get_clean_english_location(
        payload.location_name,
        payload.latitude,
        payload.longitude,
    )
    att.out_latitude = payload.latitude
    att.out_longitude = payload.longitude
    att.out_location = friendly_out_loc

    now = get_local_now()
    # Finalize active break (expired or ongoing) before calculating hours
    if getattr(att, "active_break_type", None):
        finalize_active_break_for_checkout(att, now)
    elif att.break_started_at and (not att.break_ended_at or att.break_ended_at > now):
        att.break_ended_at = now

    app_cfg = await get_or_create_settings(db)
    compute_attendance_hours(
        att,
        now,
        get_target_productive_hours(app_cfg, current_user),
        ot_buffer_hours=get_ot_buffer_hours(app_cfg),
        company_break_hours=get_company_break_hours(app_cfg),
        app_cfg=app_cfg,
        emp=current_user,
    )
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
    if btype not in ("lunch", "power1", "power2"):
        raise HTTPException(status_code=400, detail="Invalid break type (use lunch, power1, power2)")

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

    now = get_local_now()
    app_cfg = await get_or_create_settings(db)
    enforce_office_geofence(
        payload.latitude,
        payload.longitude,
        office_lat=app_cfg.office_latitude,
        office_lon=app_cfg.office_longitude,
        office_radius=app_cfg.office_radius_meters,
        geofence_enabled=bool(getattr(app_cfg, "geofence_enabled", 1)),
        accuracy=payload.accuracy,
    )
    if getattr(att, "active_break_type", None):
        raise HTTPException(status_code=400, detail="End your active break first before starting another")

    allowed_breaks = get_allowed_breaks_for_day(att, app_cfg, emp=current_user)
    if not allowed_breaks:
        raise HTTPException(
            status_code=400,
            detail="No breaks are allowed on this Half-Day shift per Admin settings.",
        )
    if btype not in allowed_breaks:
        allowed_labels = ", ".join(_BREAK_LABELS.get(b, b.title()) for b in allowed_breaks)
        raise HTTPException(
            status_code=400,
            detail=f"Only {allowed_labels} break(s) allowed on this Half-Day shift per Admin settings.",
        )

    unlocked, reason = check_breaks_unlocked(att, now, app_cfg, emp=current_user)
    if not unlocked:
        raise HTTPException(status_code=400, detail=reason)

    if is_break_used(att, btype):
        raise HTTPException(status_code=400, detail=f"{btype.title()} break already used today")

    # Real break duration = base allowance + carryover - any earlier overage deductions today
    break_summary = get_break_summary(att, app_cfg, emp=current_user)
    base_sec = get_break_duration_minutes(btype, app_cfg) * 60
    carryover_sec = int(break_summary.get("carryover_seconds") or 0)
    if carryover_sec > 0:
        allowed_sec = base_sec + carryover_sec
    else:
        allowed_sec = int(break_summary["slots"][btype]["available_seconds"])
    if allowed_sec <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"{_BREAK_LABELS.get(btype, btype.title())} time was already used up by extra break time taken earlier today.",
        )

    att.active_break_type = btype
    att.break_started_at = now
    att.break_ended_at = now + timedelta(seconds=allowed_sec)

    await db.commit()
    await db.refresh(att)
    return AttendanceOut.model_validate(att)


@router.post("/break/start", response_model=AttendanceOut)
async def start_break(
    payload: BreakRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await take_break(payload=payload, db=db, current_user=current_user)


@router.post("/break/warn-ending")
async def warn_break_ending(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Persist one in-app notification + push alert when an active break enters its final countdown."""
    today = date.today()
    res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == today,
        )
    )
    att = res.scalar_one_or_none()
    if not att or not getattr(att, "active_break_type", None):
        return {"notified": False}
    rem = get_break_remaining_seconds(att, get_local_now())
    if rem <= 0 or rem > 135:
        return {"notified": False, "remaining_seconds": rem}
    label = _BREAK_LABELS.get(att.active_break_type, "Break")
    created = await _create_break_notif_once(
        db,
        employee_id=current_user.employee_id,
        notif_type="break_ending_soon",
        title=f"{label} Ending Soon",
        message=f"Your {label} has {rem}s left. Please end your break when you return to work.",
        att=att,
    )
    if created:
        await db.commit()
    return {"notified": created, "remaining_seconds": rem}


@router.post("/break/end", response_model=AttendanceOut)
async def end_break(
    auto: bool = Query(default=False),
    payload: Optional[BreakEndRequest] = None,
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
        raise HTTPException(status_code=400, detail="No active attendance record")

    is_auto = auto is True
    app_cfg = await get_or_create_settings(db)
    geofence_on = bool(getattr(app_cfg, "geofence_enabled", 1))
    if is_auto:
        # Auto-end ONLY when geofence is enabled AND device GPS is inside admin-set office location
        inside_office = is_within_office_geofence(
            payload.latitude if payload else None,
            payload.longitude if payload else None,
            office_lat=app_cfg.office_latitude,
            office_lon=app_cfg.office_longitude,
            office_radius=app_cfg.office_radius_meters,
            geofence_enabled=geofence_on,
            accuracy=payload.accuracy if payload else None,
        )
        if not inside_office:
            return AttendanceOut.model_validate(att)
    else:
        enforce_office_geofence(
            payload.latitude if payload else None,
            payload.longitude if payload else None,
            office_lat=app_cfg.office_latitude,
            office_lon=app_cfg.office_longitude,
            office_radius=app_cfg.office_radius_meters,
            geofence_enabled=geofence_on,
            accuracy=payload.accuracy if payload else None,
        )

    now = get_local_now()
    prev_type = getattr(att, "active_break_type", None)
    if prev_type:
        finalize_break(att, now, cap_at_scheduled=is_auto)
        deduct_hrs, deduct_reason = compute_break_overage_deduction(att, app_cfg=app_cfg, emp=current_user)
        att.break_deduction_hours = deduct_hrs
        att.break_deduction_reason = deduct_reason
        await _recompute_if_checked_out(db, att, app_cfg=app_cfg, emp=current_user)
        if is_auto:
            label = _BREAK_LABELS.get(prev_type, "Break")
            used_sec = get_slot_used_seconds(att, prev_type)
            mins_lbl = f"{max(1, int(round(used_sec / 60.0)))}m" if used_sec > 0 else "allowed time"
            await _create_break_notif_once(
                db,
                employee_id=current_user.employee_id,
                notif_type="break_auto_closed",
                title=f"{label} Auto-Closed",
                message=f"Your {label} reached its {mins_lbl} limit and was automatically closed. Work time resumed.",
                att=att,
            )
    elif is_auto:
        # Idempotent return when auto-close is triggered concurrently by another tab or device
        return AttendanceOut.model_validate(att)
    else:
        att.break_ended_at = now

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
    now = get_local_now()
    rem = get_break_remaining_seconds(att, now) if att else 0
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
    app_cfg = await get_or_create_settings(db)
    await _auto_close_expired_break(db, att, now, app_cfg=app_cfg, emp=current_user, notify=True)
    ot_buf = get_ot_buffer_hours(app_cfg)
    unlock_at = get_ot_unlock_time(
        att,
        get_target_productive_hours(app_cfg, current_user),
        ot_buffer_hours=ot_buf,
        company_break_hours=get_company_break_hours(app_cfg),
        app_cfg=app_cfg,
        emp=current_user,
    )
    if unlock_at and now < unlock_at:
        raise HTTPException(
            status_code=400,
            detail=f"OT unlocks at {unlock_at.strftime('%I:%M %p')} ({ot_buf}h buffer after shift)",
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
