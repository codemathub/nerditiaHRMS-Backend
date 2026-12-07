from datetime import date, datetime, time
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_hr_feature
from app.models.attendance import Attendance
from app.models.missed_punch import MissedPunchLog
from app.models.user import User, UserRole
from app.services.attendance_service import (
    compute_attendance_hours,
    finalize_active_break_for_checkout,
    finalize_expired_break,
    get_local_now,
)
from app.services.missed_punch_service import (
    _month_bounds,
    apply_4th_strike_penalty,
    get_monthly_missed_stats,
    send_missed_punch_warning,
)
from app.services.notification_service import create_notification, notify_admins_and_permitted_hr
from app.services.settings_service import (
    get_company_break_hours,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_target_productive_hours,
)

router = APIRouter(prefix="/missed-punch", tags=["Missed Punch-Out"])


class WarnRequest(BaseModel):
    note: Optional[str] = None


class FixRequestCreate(BaseModel):
    out_time: str  # "HH:MM" or ISO datetime
    reason: str


class FixReviewRequest(BaseModel):
    action: str  # "approve" or "reject"
    review_note: Optional[str] = None


def _parse_out_datetime(att_date: date, raw: str) -> datetime:
    cleaned = (raw or "").strip()
    if "T" in cleaned or " " in cleaned:
        try:
            return datetime.fromisoformat(cleaned.replace("Z", "")).replace(microsecond=0)
        except Exception:
            pass
    try:
        parts = [int(p) for p in cleaned.split(":")[:2]]
        return datetime.combine(att_date, time(parts[0], parts[1], 0))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid OUT time format (use HH:MM)")


async def _serialize_row(
    db: AsyncSession,
    att: Attendance,
    emp_name: str,
    designation: Optional[str],
    log: Optional[MissedPunchLog],
    stats_cache: dict,
    max_free: int,
) -> dict:
    key = (att.employee_id, att.att_date.year, att.att_date.month)
    if key not in stats_cache:
        stats_cache[key] = await get_monthly_missed_stats(db, att.employee_id, att.att_date.year, att.att_date.month)
    st = stats_cache[key]
    return {
        "attendance_id": att.id,
        "log_id": log.id if log else None,
        "employee_id": att.employee_id,
        "user_name": emp_name,
        "designation": designation,
        "att_date": att.att_date.isoformat(),
        "in_time": att.in_time.isoformat() if att.in_time else None,
        "out_time": att.out_time.isoformat() if att.out_time else None,
        "in_location": att.in_location,
        "worked_hours": float(att.worked_hours or 0),
        "warning_count_in_month": log.warning_count_in_month if log else int(att.missed_punch_warning_no or 0),
        "monthly_warnings_count": st["warnings_count"],
        "monthly_approved_fixes": st["approved_fixes_count"],
        "monthly_pending_fixes": st["pending_fixes_count"],
        "monthly_penalties_count": st["penalties_count"],
        "max_free_monthly": max_free,
        "warning_sent_at": log.warning_sent_at.isoformat() if (log and log.warning_sent_at) else None,
        "warning_note": log.warning_note if log else None,
        "acknowledged_at": log.acknowledged_at.isoformat() if (log and log.acknowledged_at) else None,
        "request_status": log.request_status if log else "none",
        "requested_out_time": log.requested_out_time.isoformat() if (log and log.requested_out_time) else None,
        "request_reason": log.request_reason if log else None,
        "review_note": log.review_note if log else None,
        "penalty_applied": bool(log.penalty_applied) if log else (float(att.missed_punch_penalty_hours or 0) > 0),
        "penalty_hours": float(log.penalty_hours if log else (att.missed_punch_penalty_hours or 0)),
    }


@router.get("/queue")
async def get_missed_punch_queue(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    employee_id: Optional[str] = Query(default=None),
    include_today: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_missed_punch")),
):
    """HR & Master Admin queue of employees who forgot to punch OUT, with monthly counts & employee filter."""
    today = date.today()
    app_cfg = await get_or_create_settings(db)
    max_free = int(getattr(app_cfg, "missed_punch_max_free", 3) or 3)

    if month:
        y, m = map(int, month.split("-"))
        start_d, end_d = _month_bounds(date(y, m, 1))
    else:
        start_d, end_d = _month_bounds(today)

    max_date = end_d if include_today else min(end_d, date.fromordinal(today.toordinal() - 1))

    stmt = (
        select(Attendance, User.user_name, User.designation, MissedPunchLog)
        .join(User, User.employee_id == Attendance.employee_id)
        .outerjoin(MissedPunchLog, MissedPunchLog.attendance_id == Attendance.id)
        .where(
            User.user_type != UserRole.MASTER_ADMIN,
            Attendance.in_time.is_not(None),
            Attendance.is_absent == 0,
            Attendance.att_date >= start_d,
            Attendance.att_date <= end_d,
        )
    )
    if employee_id:
        stmt = stmt.where(Attendance.employee_id == employee_id)

    res = await db.execute(stmt.order_by(Attendance.att_date.desc(), Attendance.id.desc()))
    items = []
    stats_cache: dict = {}
    for att, uname, desig, log in res.all():
        # Include if currently missing OUT time (past days or include_today) OR has an existing missed-punch log/request/penalty
        is_open_missed = att.out_time is None and att.att_date <= max_date
        if not is_open_missed and not log:
            continue
        items.append(await _serialize_row(db, att, uname, desig, log, stats_cache, max_free))

    return {
        "month": f"{start_d.year:04d}-{start_d.month:02d}",
        "max_free_monthly": max_free,
        "penalty_hours": float(getattr(app_cfg, "missed_punch_penalty_hours", 4.0) or 4.0),
        "default_check_out_time": getattr(app_cfg, "check_out_time", "18:30") or "18:30",
        "items": items,
    }


@router.get("/my")
async def get_my_missed_punches(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Employee view of their missed punch-out days, monthly warning/fix counters, and requests."""
    today = date.today()
    app_cfg = await get_or_create_settings(db)
    max_free = int(getattr(app_cfg, "missed_punch_max_free", 3) or 3)

    if month:
        y, m = map(int, month.split("-"))
        start_d, end_d = _month_bounds(date(y, m, 1))
    else:
        start_d, end_d = _month_bounds(today)

    stmt = (
        select(Attendance, MissedPunchLog)
        .outerjoin(MissedPunchLog, MissedPunchLog.attendance_id == Attendance.id)
        .where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.in_time.is_not(None),
            Attendance.is_absent == 0,
            Attendance.att_date >= start_d,
            Attendance.att_date <= end_d,
        )
        .order_by(Attendance.att_date.desc())
    )
    res = await db.execute(stmt)
    stats_cache: dict = {}
    items = []
    for att, log in res.all():
        is_open_missed = att.out_time is None and att.att_date < today
        if not is_open_missed and not log:
            continue
        items.append(
            await _serialize_row(
                db, att, current_user.user_name, current_user.designation, log, stats_cache, max_free
            )
        )

    st = await get_monthly_missed_stats(db, current_user.employee_id, start_d.year, start_d.month)
    return {
        "month": f"{start_d.year:04d}-{start_d.month:02d}",
        "max_free_monthly": max_free,
        "warnings_count": st["warnings_count"],
        "approved_fixes_count": st["approved_fixes_count"],
        "remaining_fixes": max(0, max_free - st["approved_fixes_count"]),
        "penalties_count": st["penalties_count"],
        "default_check_out_time": getattr(app_cfg, "check_out_time", "18:30") or "18:30",
        "items": items,
    }


@router.get("/my-alerts")
async def get_my_unacknowledged_alerts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Unacknowledged missed punch-out warnings shown as global popup alerts in Web & Mobile."""
    if current_user.user_type == UserRole.MASTER_ADMIN:
        return {"alerts": [], "warnings_this_month": 0, "remaining_fixes": 3, "max_free_monthly": 3}

    today = date.today()
    app_cfg = await get_or_create_settings(db)
    max_free = int(getattr(app_cfg, "missed_punch_max_free", 3) or 3)

    res = await db.execute(
        select(MissedPunchLog, Attendance)
        .join(Attendance, Attendance.id == MissedPunchLog.attendance_id)
        .where(
            MissedPunchLog.employee_id == current_user.employee_id,
            MissedPunchLog.warning_sent_at.is_not(None),
            MissedPunchLog.acknowledged_at.is_(None),
        )
        .order_by(MissedPunchLog.warning_sent_at.desc())
    )
    rows = res.all()
    st = await get_monthly_missed_stats(db, current_user.employee_id, today.year, today.month)

    alerts = [
        {
            "log_id": log.id,
            "attendance_id": att.id,
            "att_date": log.att_date.isoformat(),
            "in_time": att.in_time.isoformat() if att.in_time else None,
            "out_time": att.out_time.isoformat() if att.out_time else None,
            "warning_number": log.warning_count_in_month,
            "max_free_monthly": max_free,
            "warning_note": log.warning_note,
            "warning_sent_at": log.warning_sent_at.isoformat() if log.warning_sent_at else None,
            "request_status": log.request_status,
            "requested_out_time": log.requested_out_time.isoformat() if log.requested_out_time else None,
            "request_reason": log.request_reason,
            "penalty_applied": bool(log.penalty_applied),
            "penalty_hours": float(log.penalty_hours or 0),
        }
        for log, att in rows
    ]
    return {
        "alerts": alerts,
        "warnings_this_month": st["warnings_count"],
        "approved_fixes_this_month": st["approved_fixes_count"],
        "remaining_fixes": max(0, max_free - st["approved_fixes_count"]),
        "max_free_monthly": max_free,
        "default_check_out_time": getattr(app_cfg, "check_out_time", "18:30") or "18:30",
    }


@router.post("/{attendance_id}/warn")
async def warn_employee_missed_punch(
    attendance_id: int,
    payload: WarnRequest = WarnRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_missed_punch")),
):
    att_res = await db.execute(select(Attendance).where(Attendance.id == attendance_id))
    att = att_res.scalar_one_or_none()
    if not att:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    if not att.in_time:
        raise HTTPException(status_code=400, detail="Employee did not Mark IN on this date")
    if att.out_time:
        raise HTTPException(status_code=400, detail="Employee already has Punch-OUT recorded for this date")

    existing_res = await db.execute(
        select(MissedPunchLog).where(
            and_(
                MissedPunchLog.employee_id == att.employee_id,
                MissedPunchLog.att_date == att.att_date,
            )
        )
    )
    existing_log = existing_res.scalars().first()
    if existing_log and (
        existing_log.warning_sent_at is not None
        or (existing_log.warning_count_in_month or 0) > 0
        or existing_log.penalty_applied
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Warning already sent for {att.att_date}. You cannot send another warning for the same day.",
        )

    emp_res = await db.execute(select(User).where(User.employee_id == att.employee_id))
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    app_cfg = await get_or_create_settings(db)
    log = await send_missed_punch_warning(
        db, att, emp, current_user.employee_id, app_cfg, note=payload.note
    )
    await db.commit()
    await db.refresh(log)
    return {
        "message": (
            f"4th+ missed punch-out in month — {log.penalty_hours}h penalty applied automatically"
            if log.penalty_applied
            else f"Warning #{log.warning_count_in_month} sent to {emp.user_name}"
        ),
        "log_id": log.id,
        "warning_count_in_month": log.warning_count_in_month,
        "penalty_applied": bool(log.penalty_applied),
        "penalty_hours": log.penalty_hours,
    }


@router.post("/{log_id}/acknowledge")
async def acknowledge_warning(
    log_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(select(MissedPunchLog).where(MissedPunchLog.id == log_id))
    log = res.scalar_one_or_none()
    if not log or log.employee_id != current_user.employee_id:
        raise HTTPException(status_code=404, detail="Warning alert not found")

    log.acknowledged_at = get_local_now()
    await db.commit()
    return {"message": "Warning acknowledged"}


@router.post("/{attendance_id}/request-fix")
async def request_punch_out_fix(
    attendance_id: int,
    payload: FixRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    att_res = await db.execute(select(Attendance).where(Attendance.id == attendance_id))
    att = att_res.scalar_one_or_none()
    if not att or att.employee_id != current_user.employee_id:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    if not att.in_time:
        raise HTTPException(status_code=400, detail="Cannot fix punch-out without a Punch-IN time")
    if att.out_time and not float(att.missed_punch_penalty_hours or 0):
        raise HTTPException(status_code=400, detail="OUT time is already recorded for this day")
    if not payload.reason or not payload.reason.strip():
        raise HTTPException(status_code=400, detail="Please provide a valid reason")

    out_dt = _parse_out_datetime(att.att_date, payload.out_time)
    if out_dt <= att.in_time:
        raise HTTPException(status_code=400, detail="Requested OUT time must be after IN time")

    app_cfg = await get_or_create_settings(db)
    max_free = int(getattr(app_cfg, "missed_punch_max_free", 3) or 3)
    st = await get_monthly_missed_stats(db, current_user.employee_id, att.att_date.year, att.att_date.month)

    res = await db.execute(select(MissedPunchLog).where(MissedPunchLog.attendance_id == att.id))
    log = res.scalar_one_or_none()
    if not log:
        same_day_res = await db.execute(
            select(MissedPunchLog).where(
                and_(
                    MissedPunchLog.employee_id == current_user.employee_id,
                    MissedPunchLog.att_date == att.att_date,
                )
            )
        )
        same_day_log = same_day_res.scalars().first()
        if same_day_log and same_day_log.request_status != "none":
            log = same_day_log

    if log and log.request_status != "none":
        if log.request_status == "pending":
            raise HTTPException(
                status_code=400,
                detail="A fix request is already pending for this date. Please edit your existing request instead.",
            )
        if log.request_status == "approved":
            raise HTTPException(
                status_code=400,
                detail="Fix request for this date has already been approved.",
            )
        raise HTTPException(
            status_code=400,
            detail="A fix request for this date was already reviewed and rejected. You cannot submit another request for the same day.",
        )

    if not log:
        log = MissedPunchLog(
            attendance_id=att.id,
            employee_id=current_user.employee_id,
            att_date=att.att_date,
        )
        db.add(log)

    if st["approved_fixes_count"] >= max_free or log.penalty_applied:
        apply_4th_strike_penalty(att, log, current_user, app_cfg)
        await db.commit()
        raise HTTPException(
            status_code=400,
            detail=f"Monthly limit of {max_free} missed punch-out fixes exceeded — automatic {log.penalty_hours}h salary deduction applied.",
        )

    log.requested_out_time = out_dt
    log.request_reason = payload.reason.strip()
    log.request_status = "pending"
    log.acknowledged_at = get_local_now()
    await db.flush()

    await notify_admins_and_permitted_hr(
        db,
        from_employee_id=current_user.employee_id,
        notif_type="missed_punch_request",
        title="Punch-Out Fix Request",
        message=f"{current_user.user_name} requested OUT fix for {att.att_date} ({out_dt.strftime('%H:%M')})",
        reference_id=log.id,
        hr_permission_key="manage_missed_punch",
    )

    await db.commit()
    return {"message": "Punch-out fix request submitted for HR approval", "log_id": log.id}


@router.put("/{attendance_id}/request-fix")
async def edit_punch_out_fix_request(
    attendance_id: int,
    payload: FixRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    att_res = await db.execute(select(Attendance).where(Attendance.id == attendance_id))
    att = att_res.scalar_one_or_none()
    if not att or att.employee_id != current_user.employee_id:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    if not att.in_time:
        raise HTTPException(status_code=400, detail="Cannot fix punch-out without a Punch-IN time")
    if att.out_time and not float(att.missed_punch_penalty_hours or 0):
        raise HTTPException(status_code=400, detail="OUT time is already recorded for this day")
    if not payload.reason or not payload.reason.strip():
        raise HTTPException(status_code=400, detail="Please provide a valid reason")

    out_dt = _parse_out_datetime(att.att_date, payload.out_time)
    if out_dt <= att.in_time:
        raise HTTPException(status_code=400, detail="Requested OUT time must be after IN time")

    res = await db.execute(select(MissedPunchLog).where(MissedPunchLog.attendance_id == att.id))
    log = res.scalar_one_or_none()
    if not log or log.request_status == "none":
        raise HTTPException(status_code=404, detail="No existing fix request found to edit")
    if log.penalty_applied:
        raise HTTPException(status_code=400, detail="Cannot edit request after penalty is applied")
    if log.request_status != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot edit a fix request that is already {log.request_status}",
        )

    log.requested_out_time = out_dt
    log.request_reason = payload.reason.strip()
    log.acknowledged_at = get_local_now()
    await db.commit()
    return {"message": "Punch-out fix request updated", "log_id": log.id}


@router.post("/requests/{log_id}/review")
async def review_fix_request(
    log_id: int,
    payload: FixReviewRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_missed_punch")),
):
    act = (payload.action or "").lower().strip()
    if act not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="Action must be 'approve' or 'reject'")

    res = await db.execute(select(MissedPunchLog).where(MissedPunchLog.id == log_id))
    log = res.scalar_one_or_none()
    if not log:
        raise HTTPException(status_code=404, detail="Missed punch request not found")

    att_res = await db.execute(select(Attendance).where(Attendance.id == log.attendance_id))
    att = att_res.scalar_one_or_none()
    emp_res = await db.execute(select(User).where(User.employee_id == log.employee_id))
    emp = emp_res.scalar_one_or_none()
    if not att or not emp:
        raise HTTPException(status_code=404, detail="Attendance or employee not found")

    app_cfg = await get_or_create_settings(db)
    max_free = int(getattr(app_cfg, "missed_punch_max_free", 3) or 3)
    st = await get_monthly_missed_stats(db, log.employee_id, log.att_date.year, log.att_date.month)

    if act == "approve":
        if st["approved_fixes_count"] >= max_free:
            apply_4th_strike_penalty(att, log, emp, app_cfg)
            log.request_status = "rejected"
            log.reviewed_by = current_user.employee_id
            log.reviewed_at = get_local_now()
            log.review_note = f"Auto-penalized: {max_free}/{max_free} monthly fixes used"
            await db.commit()
            raise HTTPException(
                status_code=400,
                detail=f"Employee already used {max_free} free fixes this month — {log.penalty_hours}h penalty applied.",
            )
        if not log.requested_out_time:
            raise HTTPException(status_code=400, detail="No requested OUT time found on this request")

        att.out_time = log.requested_out_time
        att.missed_punch_penalty_hours = 0.0
        finalize_expired_break(att, log.requested_out_time) or finalize_active_break_for_checkout(
            att, log.requested_out_time
        )
        compute_attendance_hours(
            att,
            log.requested_out_time,
            get_target_productive_hours(app_cfg, emp),
            ot_buffer_hours=get_ot_buffer_hours(app_cfg),
            company_break_hours=get_company_break_hours(app_cfg),
            app_cfg=app_cfg,
            emp=emp,
        )
        log.request_status = "approved"
        log.penalty_applied = 0
        log.penalty_hours = 0.0
        log.reviewed_by = current_user.employee_id
        log.reviewed_at = get_local_now()
        log.review_note = (payload.review_note or "").strip() or None

        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=log.employee_id,
            notif_type="missed_punch_approved",
            title="Punch-Out Fix Approved",
            message=f"Your OUT fix for {log.att_date} ({log.requested_out_time.strftime('%I:%M %p')}) was approved ({st['approved_fixes_count'] + 1}/{max_free} used).",
            reference_id=log.id,
        )
    else:
        log.request_status = "rejected"
        log.reviewed_by = current_user.employee_id
        log.reviewed_at = get_local_now()
        log.review_note = (payload.review_note or "").strip() or None
        if st["warnings_count"] > max_free or st["approved_fixes_count"] >= max_free:
            apply_4th_strike_penalty(att, log, emp, app_cfg)

        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=log.employee_id,
            notif_type="missed_punch_rejected",
            title="Punch-Out Fix Rejected",
            message=f"Your punch-out fix request for {log.att_date} was rejected.",
            reference_id=log.id,
        )

    await db.commit()
    return {
        "message": f"Request {log.request_status}",
        "request_status": log.request_status,
        "worked_hours": float(att.worked_hours or 0),
        "penalty_hours": float(att.missed_punch_penalty_hours or 0),
    }
