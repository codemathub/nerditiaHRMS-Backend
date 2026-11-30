from datetime import datetime, time, timedelta
from decimal import Decimal
from app.models.attendance import Attendance


BREAK_DURATIONS_MINUTES = {
    "lunch": 30,
    "power1": 15,
    "power2": 15,
}


def get_local_now() -> datetime:
    """Return current local naive datetime (matching legacy PHP server time)."""
    return datetime.now().replace(microsecond=0)


def apply_grace_period(now: datetime, check_in_time_str: str = "09:30", grace_minutes: int = 10) -> datetime:
    """Configurable morning grace period: punch within grace window snaps to scheduled check-in time."""
    try:
        parts = [int(p) for p in check_in_time_str.split(":")]
        target_time = time(parts[0], parts[1], 0)
        target_dt = datetime.combine(now.date(), target_time)
        grace_limit = target_dt + timedelta(minutes=grace_minutes)
        if now <= grace_limit and now >= target_dt - timedelta(minutes=15):
            return target_dt
    except Exception:
        if now.time() <= time(9, 40, 0):
            return datetime.combine(now.date(), time(9, 30, 0))
    return now.replace(microsecond=0)


def compute_attendance_hours(att: Attendance, out_time: datetime, target_productive_hours: float) -> None:
    """Compute worked, productive, additional, and auto OT hours on mark-out or admin edit."""
    if not att.in_time or not out_time:
        return
    gross_hours = max(0.0, (out_time - att.in_time).total_seconds() / 3600.0)
    break_minutes = (att.lunch_minutes or 0) + (att.power1_minutes or 0) + (att.power2_minutes or 0)
    net_hours = max(0.0, gross_hours - (break_minutes / 60.0))

    productive = min(net_hours, float(target_productive_hours))
    remaining = max(0.0, net_hours - productive)
    additional = min(remaining, 1.0)
    auto_ot = max(remaining - 1.0, 0.0)

    att.out_time = out_time.replace(microsecond=0)
    att.worked_hours = round(net_hours, 2)
    att.productive_hours = round(productive, 2)
    att.additional_hours = round(additional, 2)
    att.auto_ot_hours = Decimal(f"{auto_ot:.2f}")
    manual_ot = float(att.manual_ot_hours or 0)
    att.total_ot_hours = Decimal(f"{(auto_ot + manual_ot):.2f}")


def get_ot_unlock_time(att: Attendance, target_productive_hours: float) -> datetime | None:
    """Fixed bug from dashboard.php L445: uses power2_minutes instead of power1_minutes twice."""
    if not att.in_time:
        return None
    break_seconds = ((att.lunch_minutes or 0) + (att.power1_minutes or 0) + (att.power2_minutes or 0)) * 60
    productive_seconds = int(float(target_productive_hours) * 3600)
    return att.in_time + timedelta(seconds=productive_seconds + break_seconds + 3600)


def get_break_remaining_seconds(att: Attendance, now: datetime | None = None) -> int:
    if not att or not att.break_started_at or not att.break_ended_at:
        return 0
    current = now or get_local_now()
    rem = int((att.break_ended_at - current).total_seconds())
    return max(0, rem)
