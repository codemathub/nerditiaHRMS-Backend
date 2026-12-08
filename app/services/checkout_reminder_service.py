import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.attendance import Attendance
from app.models.notification import Notification
from app.models.user import User
from app.services.attendance_service import (
    get_local_now,
    get_short_leave_can_cover,
    has_approved_half_day,
)
from app.services.notification_service import create_notification
from app.services.settings_service import get_or_create_settings

logger = logging.getLogger(__name__)


def _get_checkout_grace_minutes(app_cfg) -> int:
    raw = getattr(app_cfg, "grace_minutes", None) if app_cfg is not None else None
    if raw is None:
        return 10
    return max(0, int(raw))


def compute_checkout_reminder_time(att: Optional[Attendance], app_cfg, emp=None) -> Optional[datetime]:
    """
    Compute the exact datetime when a check-out reminder should fire for `att`:
    - Suppress if not marked in, already marked out, on approved Half-Day leave, or on full-day leave.
    - Base shift duration = total_productive_hours + total break pool (from Admin settings).
    - Short leave (unless unpaid with can_cover=True) reduces required stay by short_leave_hours.
    - Reminder fires Admin `grace_minutes` after shift completion.
    """
    if not att or not att.in_time:
        return None
    if att.out_time is not None:
        return None
    if has_approved_half_day(att):
        return None

    has_leave = bool(
        getattr(att, "leave_status", None) == "approved"
        or getattr(att, "is_paid_leave", 0)
        or getattr(att, "leave_type", None) in ("paid", "unpaid")
    )
    dur = (getattr(att, "leave_duration", None) or "full").lower()
    if has_leave and dur == "full" and getattr(att, "is_absent", 0) == 1:
        return None

    productive_h = float(getattr(app_cfg, "total_productive_hours", 8.0) or 8.0)
    lunch_m = int(getattr(app_cfg, "lunch_minutes", 30) or 0)
    p1_m = int(getattr(app_cfg, "power1_minutes", 15) or 0)
    p2_m = int(getattr(app_cfg, "power2_minutes", 15) or 0)
    break_h = max(0.0, (lunch_m + p1_m + p2_m) / 60.0)
    shift_hours = productive_h + break_h

    if has_leave and dur == "short":
        short_hrs = max(0.0, float(getattr(att, "short_leave_hours", 0.0) or 0.0))
        is_paid_sl = bool(getattr(att, "is_paid_leave", 0))
        can_cover = get_short_leave_can_cover(app_cfg, emp=emp)
        if not (can_cover and not is_paid_sl):
            shift_hours = max(0.0, shift_hours - short_hrs)

    grace_m = _get_checkout_grace_minutes(app_cfg)
    return att.in_time + timedelta(hours=shift_hours, minutes=grace_m)


def should_send_checkout_reminder(
    att: Optional[Attendance],
    app_cfg,
    emp,
    now: datetime,
    already_sent: bool = False,
) -> bool:
    """Return True strictly when a real-time check-out reminder should fire right now."""
    if already_sent or not att:
        return False
    if att.att_date != now.date():
        return False
    rem_dt = compute_checkout_reminder_time(att, app_cfg, emp=emp)
    if rem_dt is None:
        return False
    return now >= rem_dt


async def process_due_checkout_reminders(
    db: AsyncSession,
    now: Optional[datetime] = None,
) -> int:
    """Check today's open attendances and send at most one check-out reminder per employee."""
    current = now or get_local_now()
    today: date = current.date()

    att_res = await db.execute(
        select(Attendance).where(
            Attendance.att_date == today,
            Attendance.in_time.isnot(None),
            Attendance.out_time.is_(None),
        )
    )
    open_atts = att_res.scalars().all()
    if not open_atts:
        return 0

    emp_ids = [a.employee_id for a in open_atts]

    sent_res = await db.execute(
        select(Notification.to_employee_id).where(
            Notification.type == "checkout_reminder",
            Notification.to_employee_id.in_(emp_ids),
            Notification.created_at >= datetime.combine(today, datetime.min.time()),
        )
    )
    already_sent_ids = {row[0] for row in sent_res.all()}

    users_res = await db.execute(
        select(User).where(User.employee_id.in_(emp_ids))
    )
    user_map = {u.employee_id: u for u in users_res.scalars().all()}

    app_cfg = await get_or_create_settings(db)
    sent_count = 0

    for att in open_atts:
        emp = user_map.get(att.employee_id)
        if not emp or getattr(emp, "user_status", 1) == 0:
            continue
        if not should_send_checkout_reminder(
            att,
            app_cfg,
            emp,
            current,
            already_sent=(att.employee_id in already_sent_ids),
        ):
            continue

        in_str = att.in_time.strftime("%I:%M %p").lstrip("0")
        grace_m = _get_checkout_grace_minutes(app_cfg)
        grace_desc = f"over {grace_m} minute(s) ago" if grace_m > 0 else "just now"
        await create_notification(
            db,
            from_employee_id="SYSTEM",
            to_employee_id=att.employee_id,
            notif_type="checkout_reminder",
            title="⏰ Check-Out Reminder",
            message=(
                f"You marked IN at {in_str} and your shift ended {grace_desc}. "
                "Please Mark OUT now to record your attendance accurately."
            ),
            reference_id=att.id,
        )
        already_sent_ids.add(att.employee_id)
        sent_count += 1

    if sent_count:
        await db.commit()
    return sent_count


async def process_expired_breaks(db: AsyncSession) -> int:
    """Auto-close any active break whose cap has expired and push buzzer alert immediately."""
    from app.routers.attendance import _auto_close_expired_break

    now = get_local_now()
    today = now.date()
    res = await db.execute(
        select(Attendance).where(
            Attendance.att_date == today,
            Attendance.in_time.isnot(None),
            Attendance.out_time.is_(None),
            Attendance.active_break_type.isnot(None),
        )
    )
    active_rows = res.scalars().all()
    if not active_rows:
        return 0

    app_cfg = await get_or_create_settings(db)
    emp_ids = list({a.employee_id for a in active_rows})
    u_res = await db.execute(select(User).where(User.employee_id.in_(emp_ids)))
    emp_map = {u.employee_id: u for u in u_res.scalars().all()}

    closed_count = 0
    for att in active_rows:
        closed = await _auto_close_expired_break(
            db, att, now, app_cfg=app_cfg, emp=emp_map.get(att.employee_id), notify=True
        )
        if closed:
            closed_count += 1

    if closed_count:
        await db.commit()
    return closed_count


async def run_checkout_reminder_loop(poll_seconds: int = 20) -> None:
    """Background loop checking every 20s for expired breaks and due check-out reminders."""
    tick = 0
    while True:
        try:
            async with AsyncSessionLocal() as db:
                await process_expired_breaks(db)
                if tick % 3 == 0:
                    await process_due_checkout_reminders(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Checkout/break reminder loop error: %s", exc)
        tick += 1
        await asyncio.sleep(poll_seconds)
