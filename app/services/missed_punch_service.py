import calendar
from datetime import date, datetime, time, timedelta
from typing import Dict, Optional
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_setting import AppSetting
from app.models.attendance import Attendance
from app.models.missed_punch import MissedPunchLog
from app.models.user import User
from app.services.attendance_service import (
    compute_attendance_hours,
    finalize_active_break_for_checkout,
    get_local_now,
)
from app.services.notification_service import create_notification
from app.services.settings_service import (
    get_company_break_hours,
    get_ot_buffer_hours,
    get_target_productive_hours,
)


def _month_bounds(d: date) -> tuple[date, date]:
    last_day = calendar.monthrange(d.year, d.month)[1]
    return date(d.year, d.month, 1), date(d.year, d.month, last_day)


async def get_monthly_missed_stats(
    db: AsyncSession, employee_id: str, year: int, month: int
) -> Dict[str, int]:
    """Count monthly warnings, approved fixes, pending requests, and penalties for an employee."""
    last_day = calendar.monthrange(year, month)[1]
    start_d = date(year, month, 1)
    end_d = date(year, month, last_day)
    res = await db.execute(
        select(MissedPunchLog).where(
            and_(
                MissedPunchLog.employee_id == employee_id,
                MissedPunchLog.att_date >= start_d,
                MissedPunchLog.att_date <= end_d,
            )
        )
    )
    logs = res.scalars().all()
    return {
        "warnings_count": len({l.att_date for l in logs if (l.warning_count_in_month or 0) > 0 or l.warning_sent_at}),
        "approved_fixes_count": len({l.att_date for l in logs if l.request_status == "approved"}),
        "pending_fixes_count": len({l.att_date for l in logs if l.request_status == "pending"}),
        "penalties_count": len({l.att_date for l in logs if l.penalty_applied}),
    }


def apply_4th_strike_penalty(
    att: Attendance,
    log: MissedPunchLog,
    emp: User,
    app_cfg: AppSetting,
) -> float:
    """
    Deduct configured penalty hours (default Half Day = 4.0h, configurable 3-4h)
    when missed punch-outs exceed the monthly 3-warning allowance.
    If OUT time is still missing, settles shift baseline to scheduled check-out (or +target_prod)
    before applying the penalty deduction so final net pay reflects Half Day / deducted hours.
    """
    target_prod = get_target_productive_hours(app_cfg, emp)
    penalty_hrs = float(getattr(app_cfg, "missed_punch_penalty_hours", 4.0) or (target_prod / 2.0))

    if att.in_time and not att.out_time:
        co_str = getattr(app_cfg, "check_out_time", "18:30") or "18:30"
        try:
            parts = [int(p) for p in co_str.split(":")[:2]]
            shift_out = datetime.combine(att.att_date, time(parts[0], parts[1], 0))
        except Exception:
            shift_out = att.in_time + timedelta(hours=target_prod)

        if shift_out <= att.in_time:
            shift_out = att.in_time + timedelta(hours=target_prod)

        finalize_active_break_for_checkout(att, shift_out)
        compute_attendance_hours(
            att,
            shift_out,
            target_prod,
            ot_buffer_hours=get_ot_buffer_hours(app_cfg),
            company_break_hours=get_company_break_hours(app_cfg),
            app_cfg=app_cfg,
            emp=emp,
        )
        # Never credit extra bonus/OT hours beyond daily target when OUT punch was forgotten
        if float(att.worked_hours or 0) > target_prod:
            att.worked_hours = round(target_prod, 2)
        att.productive_hours = min(float(att.worked_hours or 0), target_prod)
        att.additional_hours = 0.0
        att.auto_ot_hours = 0
        att.total_ot_hours = 0.0
        att.total_deficit_hours = round(max(0.0, target_prod - float(att.worked_hours or 0)), 2)

    att.missed_punch_penalty_hours = round(penalty_hrs, 2)
    log.penalty_applied = 1
    log.penalty_hours = round(penalty_hrs, 2)
    return round(penalty_hrs, 2)


async def send_missed_punch_warning(
    db: AsyncSession,
    att: Attendance,
    emp: User,
    sender_employee_id: str,
    app_cfg: AppSetting,
    note: Optional[str] = None,
) -> MissedPunchLog:
    """Send 1st/2nd/3rd warning popup+notification or trigger 4th-strike deduction."""
    res = await db.execute(
        select(MissedPunchLog).where(
            and_(
                MissedPunchLog.employee_id == att.employee_id,
                MissedPunchLog.att_date == att.att_date,
            )
        )
    )
    log = res.scalars().first()
    if log and (log.warning_sent_at is not None or (log.warning_count_in_month or 0) > 0 or log.penalty_applied):
        raise ValueError(f"Warning already sent for {att.att_date.isoformat()}")
    if not log:
        log = MissedPunchLog(
            attendance_id=att.id,
            employee_id=att.employee_id,
            att_date=att.att_date,
        )
        db.add(log)
        await db.flush()

    max_free = int(getattr(app_cfg, "missed_punch_max_free", 3) or 3)
    stats = await get_monthly_missed_stats(db, att.employee_id, att.att_date.year, att.att_date.month)
    warn_no = stats["warnings_count"] + 1

    now = get_local_now()
    log.warning_count_in_month = warn_no
    log.warning_sent_by = sender_employee_id
    log.warning_sent_at = now
    log.acknowledged_at = None
    if note and note.strip():
        log.warning_note = note.strip()

    att.missed_punch_warning_no = warn_no

    in_str = att.in_time.strftime("%I:%M %p") if att.in_time else "--"
    if warn_no > max_free:
        deducted = apply_4th_strike_penalty(att, log, emp, app_cfg)
        title = f"Penalty Applied (#{warn_no} Missed Punch-Out)"
        msg = (
            f"You forgot to Mark OUT on {att.att_date.isoformat()} (IN: {in_str}). "
            f"Monthly free limit ({max_free}) exceeded — {deducted:.1f}h salary deduction applied."
        )
    else:
        title = f"Warning {warn_no} of {max_free}: Missed Punch-Out"
        msg = (
            f"Warning #{warn_no}/{max_free}: You forgot to Mark OUT on {att.att_date.isoformat()} "
            f"(IN: {in_str}). Submit a Punch-Out Fix Request with reason."
        )
    if note and note.strip():
        msg += f" Note: {note.strip()}"

    await db.flush()
    await create_notification(
        db,
        from_employee_id=sender_employee_id,
        to_employee_id=att.employee_id,
        notif_type="missed_punch_warning",
        title=title,
        message=msg,
        reference_id=log.id,
    )
    return log
