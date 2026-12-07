import math
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Dict, Optional, Tuple
from app.models.attendance import Attendance
from app.services.settings_service import (
    get_half_day_allowed_breaks,
    get_half_day_ot_buffer_hours,
    get_half_day_work_hours,
    get_short_leave_can_cover,
    get_short_leave_ot_buffer_hours,
)


def get_local_now() -> datetime:
    """Return current local naive datetime (matching server time)."""
    return datetime.now().replace(microsecond=0)


def apply_grace_period(
    now: datetime, check_in_time_str: str = "09:30", grace_minutes: int = 10
) -> datetime:
    """Configurable morning grace period: punch within grace window snaps to scheduled check-in time."""
    try:
        parts = [int(p) for p in (check_in_time_str or "09:30").split(":")]
        target_time = time(parts[0], parts[1], 0)
        target_dt = datetime.combine(now.date(), target_time)
        grace_limit = target_dt + timedelta(minutes=int(grace_minutes or 0))
        # Within early window (up to 30 min before) or within grace limit
        if now <= grace_limit and now >= target_dt - timedelta(minutes=30):
            return target_dt
    except Exception:
        pass
    return now.replace(microsecond=0)


def has_approved_half_day(att: Optional[Attendance]) -> bool:
    if not att:
        return False
    dur = (getattr(att, "leave_duration", None) or "full").lower()
    if dur != "half":
        return False
    return bool(
        getattr(att, "leave_status", None) == "approved"
        or getattr(att, "is_paid_leave", 0)
        or getattr(att, "leave_type", None) in ("paid", "unpaid")
    )


def get_allowed_breaks_for_day(att: Optional[Attendance], app_cfg=None, emp=None) -> Tuple[str, ...]:
    """
    Allowed break slots for the day (employee override -> global Admin -> default):
    - Half-Day 1st Half working (`half_slot == 'second_half'`): `half_first_allowed_breaks`
    - Half-Day 2nd Half working (`half_slot == 'first_half'`): `half_second_allowed_breaks`
    - Full / Short Leave / normal day: all 3 breaks allowed.
    """
    if has_approved_half_day(att):
        return get_half_day_allowed_breaks(app_cfg, getattr(att, "half_slot", None), emp=emp)
    return ("lunch", "power1", "power2")


def get_actual_break_deduction_hours(att: Optional[Attendance], app_cfg=None, emp=None) -> float:
    """
    Real elapsed break hours to subtract from IN->OUT stay to get dedicated productive work:
    - Full / Short Leave days: real total break seconds taken (`lunch + power1 + power2`).
    - Half-Day leaves: allowed breaks (e.g. 15m Power 2 on 2nd half) are NOT deducted; only unallowed break time is deducted.
    """
    if not att:
        return 0.0
    if has_approved_half_day(att):
        allowed = set(get_allowed_breaks_for_day(att, app_cfg, emp=emp))
        unallowed_sec = sum(
            get_slot_used_seconds(att, b)
            for b in ("lunch", "power1", "power2")
            if b not in allowed
        )
        return round(unallowed_sec / 3600.0, 4)
    return round(get_total_break_seconds(att) / 3600.0, 4)


def get_effective_shift_params(
    att: Optional[Attendance],
    target_productive_hours: float,
    company_break_hours: float = 1.0,
    app_cfg=None,
    emp=None,
    ot_buffer_hours: float = 1.0,
) -> Tuple[float, float, float]:
    """
    Return (effective_productive_target, actual_break_deduction_hours, ot_tail_window_hours):
    - Normal day: regular cap = target_productive (8h); OT unlocks after target + company_break (1h) + ot_buffer (1h) = 10h stay.
    - Short Leave: regular cap = full target (if Unpaid & can_cover=True) else (target - short_hours);
      OT unlocks after cap + company_break (1h) + short_leave_ot_buffer.
    - Half Day (paid or unpaid): regular cap = Admin/Employee half-day hours; OT unlocks after cap + half_day_ot_buffer.
    """
    target = float(target_productive_hours)
    brk = max(0.0, float(company_break_hours if company_break_hours is not None else 1.0))
    fallback_buf = float(ot_buffer_hours if ot_buffer_hours is not None else 1.0)
    actual_brk = get_actual_break_deduction_hours(att, app_cfg=app_cfg, emp=emp)
    if att:
        has_leave = bool(
            getattr(att, "leave_status", None) == "approved"
            or getattr(att, "is_paid_leave", 0)
            or getattr(att, "leave_type", None) in ("paid", "unpaid")
        )
        dur = (getattr(att, "leave_duration", None) or "full").lower()
        if has_leave and dur == "half":
            half_hrs = get_half_day_work_hours(app_cfg, getattr(att, "half_slot", None), target, emp=emp)
            half_buf = get_half_day_ot_buffer_hours(app_cfg, emp=emp, fallback=fallback_buf)
            return max(0.0, half_hrs), actual_brk, half_buf
        if has_leave and dur == "short":
            short_hrs = min(target, float(getattr(att, "short_leave_hours", 0.0) or 0.0))
            is_paid_sl = bool(getattr(att, "is_paid_leave", 0))
            can_cover = get_short_leave_can_cover(app_cfg, emp=emp)
            sl_buf = get_short_leave_ot_buffer_hours(app_cfg, emp=emp, fallback=fallback_buf)
            eff_target = target if (can_cover and not is_paid_sl) else max(0.0, target - short_hrs)
            return eff_target, actual_brk, brk + sl_buf
    return target, actual_brk, brk + fallback_buf


def check_breaks_unlocked(att: Optional[Attendance], now: datetime, app_cfg, emp=None) -> Tuple[bool, str]:
    """
    Check if breaks are unlocked based on admin settings and half-day leave status.
    """
    if not att or not att.in_time:
        return False, "Mark IN first before taking a break"

    allowed = get_allowed_breaks_for_day(att, app_cfg, emp=emp)
    if not allowed:
        return False, "No breaks are allowed for this Half-Day shift"

    mode = getattr(app_cfg, "break_unlock_mode", "after_hours") or "after_hours"
    if mode == "anytime":
        return True, "Breaks unlocked"

    is_half = has_approved_half_day(att)

    if mode == "after_hours":
        min_hours = float(getattr(app_cfg, "break_min_worked_hours", 4.0) or 4.0)
        if is_half:
            full_t = float(getattr(app_cfg, "total_productive_hours", 8.0) or 8.0)
            half_req = get_half_day_work_hours(app_cfg, getattr(att, "half_slot", None), full_t, emp=emp)
            ratio = min(1.0, max(0.25, half_req / full_t)) if full_t > 0 else 0.5
            min_hours = round(min_hours * ratio, 2)
        gross_seconds = (now - att.in_time).total_seconds()
        required_seconds = min_hours * 3600.0
        if gross_seconds >= required_seconds:
            return True, f"Breaks unlocked after {min_hours:.1f} hours of work"
        rem_seconds = int(math.ceil(required_seconds - gross_seconds))
        rem_min = max(1, rem_seconds // 60)
        return False, f"Breaks unlock after {min_hours:.1f} hours of shift ({rem_min} min remaining)"

    if is_half:
        return True, "Break available for this Half-Day shift"
    target_str = getattr(app_cfg, "break_unlock_time", "13:45") or "13:45"
    try:
        parts = [int(p) for p in target_str.split(":")]
        target_time = time(parts[0], parts[1], 0)
        if now.time() >= target_time:
            return True, f"Breaks unlocked after {target_str}"
        return False, f"Breaks unlock at {target_time.strftime('%I:%M %p')}"
    except Exception:
        return True, "Breaks unlocked"


def get_break_duration_minutes(btype: str, app_cfg) -> int:
    """Read break duration dynamically from admin settings."""
    b = btype.lower().strip()
    if b == "lunch":
        return int(getattr(app_cfg, "lunch_minutes", 30) or 30)
    if b == "power1":
        return int(getattr(app_cfg, "power1_minutes", 15) or 15)
    if b == "power2":
        return int(getattr(app_cfg, "power2_minutes", 15) or 15)
    return 15


def is_break_used(att: Optional[Attendance], btype: str) -> bool:
    """Whether a break slot has already been completed or is currently active today."""
    if not att:
        return False
    b = btype.lower().strip()
    if getattr(att, "active_break_type", None) == b:
        return True
    sec = getattr(att, f"{b}_seconds", 0) or 0
    mins = getattr(att, f"{b}_minutes", 0) or 0
    return sec > 0 or mins > 0


def get_slot_used_seconds(att: Optional[Attendance], btype: str) -> int:
    """Exact real seconds consumed in a break slot (falls back to minutes * 60 for legacy/edited rows)."""
    if not att:
        return 0
    b = btype.lower().strip()
    sec = getattr(att, f"{b}_seconds", 0) or 0
    if sec > 0:
        return int(sec)
    mins = getattr(att, f"{b}_minutes", 0) or 0
    return int(mins) * 60


def get_total_break_seconds(att: Optional[Attendance]) -> int:
    """Real total break seconds used across lunch, power1, power2 (safe fallback to legacy columns)."""
    if not att:
        return 0
    sec_sum = (
        (getattr(att, "lunch_seconds", 0) or 0)
        + (getattr(att, "power1_seconds", 0) or 0)
        + (getattr(att, "power2_seconds", 0) or 0)
    )
    if sec_sum > 0:
        return int(sec_sum)
    # Check minute fields if seconds weren't recorded (e.g. unit tests or legacy records)
    min_sum = ((att.lunch_minutes or 0) + (att.power1_minutes or 0) + (att.power2_minutes or 0)) * 60
    if min_sum > 0:
        return int(min_sum)
    return int(getattr(att, "break_total_seconds", 0) or 0)


def finalize_break(att: Optional[Attendance], end_at: datetime, cap_at_scheduled: bool = True) -> bool:
    """
    Finalize an active break cleanly using real elapsed seconds between break_started_at and end_at.
    Returns True if an active break was finalized.
    """
    if not att:
        return False
    btype = getattr(att, "active_break_type", None)
    if not btype or not att.break_started_at:
        return False

    effective_end = end_at
    if cap_at_scheduled and att.break_ended_at and effective_end > att.break_ended_at:
        effective_end = att.break_ended_at

    elapsed_sec = max(1, int((effective_end - att.break_started_at).total_seconds()))
    b = btype.lower().strip()
    if b in ("lunch", "power1", "power2"):
        setattr(att, f"{b}_seconds", elapsed_sec)
        setattr(att, f"{b}_minutes", int(round(elapsed_sec / 60.0)))

    att.break_ended_at = effective_end.replace(microsecond=0)
    att.active_break_type = None
    total_sec = (
        get_slot_used_seconds(att, "lunch")
        + get_slot_used_seconds(att, "power1")
        + get_slot_used_seconds(att, "power2")
    )
    att.break_total_seconds = total_sec
    att.break_used_seconds = total_sec
    return True


def finalize_expired_break(att: Optional[Attendance], now: Optional[datetime] = None) -> bool:
    """If an active break's countdown has already expired, lock in its exact scheduled duration."""
    if not att or not getattr(att, "active_break_type", None):
        return False
    current = now or get_local_now()
    if att.break_ended_at and current >= att.break_ended_at:
        return finalize_break(att, att.break_ended_at, cap_at_scheduled=True)
    return False


def finalize_active_break_for_checkout(att: Optional[Attendance], checkout_at: datetime) -> bool:
    """Finalize any open break on checkout using real elapsed duration (no forced cap)."""
    if not att or not getattr(att, "active_break_type", None):
        return False
    return finalize_break(att, checkout_at, cap_at_scheduled=False)


def get_break_carryover_seconds(att: Optional[Attendance], app_cfg, emp=None) -> int:
    """
    Same-day-only shifting ('only day shifting'):
    Sum of unused seconds from COMPLETED allowed breaks today becomes available bonus time
    for the remaining unused allowed breaks on THIS SAME DAY ONLY (none on Half Days).
    """
    if not att:
        return 0
    allowed = get_allowed_breaks_for_day(att, app_cfg, emp=emp)
    if len(allowed) <= 1:
        return 0
    active_b = getattr(att, "active_break_type", None)
    completed_quota_sec = 0
    completed_used_sec = 0

    for b in allowed:
        if active_b == b:
            continue
        used_sec = get_slot_used_seconds(att, b)
        if used_sec > 0 or ((getattr(att, f"{b}_minutes", 0) or 0) > 0):
            quota_sec = get_break_duration_minutes(b, app_cfg) * 60
            completed_quota_sec += quota_sec
            completed_used_sec += used_sec

    return max(0, completed_quota_sec - completed_used_sec)


def compute_break_overage_deduction(
    att: Optional[Attendance],
    app_cfg,
    emp=None,
) -> Tuple[float, Optional[str]]:
    """
    Calculate extra break time beyond the day's total allowed break pool.
    Extra time on any break is first absorbed by remaining unused breaks;
    any excess beyond all allowed breaks is deducted from productive hours.
    """
    if not att:
        return 0.0, None
    allowed = get_allowed_breaks_for_day(att, app_cfg, emp=emp)
    if not allowed:
        return 0.0, None

    labels = {"lunch": "Lunch", "power1": "Power 1", "power2": "Power 2"}
    total_quota_sec = sum(get_break_duration_minutes(b, app_cfg) * 60 for b in allowed)
    total_used_sec = sum(get_slot_used_seconds(att, b) for b in allowed)
    excess_sec = max(0, total_used_sec - total_quota_sec)
    if excess_sec <= 0:
        return 0.0, None

    deduct_hrs = round(excess_sec / 3600.0, 2)
    if deduct_hrs <= 0:
        return 0.0, None

    exceeded_parts = []
    total_slot_overage_sec = 0
    for b in allowed:
        base_sec = get_break_duration_minutes(b, app_cfg) * 60
        used_sec = get_slot_used_seconds(att, b)
        if used_sec > base_sec:
            extra_sec = used_sec - base_sec
            total_slot_overage_sec += extra_sec
            extra_m = max(1, int(round(extra_sec / 60.0)))
            exceeded_parts.append(f"{labels.get(b, b)} +{extra_m}m")

    absorbed_sec = max(0, total_slot_overage_sec - excess_sec)
    excess_m = max(1, int(round(excess_sec / 60.0)))
    detail = ", ".join(exceeded_parts) if exceeded_parts else "Break limit exceeded"
    if absorbed_sec > 0:
        absorbed_m = int(round(absorbed_sec / 60.0))
        reason = (
            f"Break overage ({detail}): {absorbed_m}m deducted from remaining breaks, "
            f"{excess_m}m (-{deduct_hrs}h) deducted from productive hours."
        )
    else:
        reason = (
            f"Break overage ({detail}): all breaks used, "
            f"{excess_m}m (-{deduct_hrs}h) deducted from productive hours."
        )
    return deduct_hrs, reason


def get_break_summary(att: Optional[Attendance], app_cfg, emp=None) -> Dict:
    """Build detailed per-break usage, carryover, and overage deduction summary for UI display."""
    allowed = get_allowed_breaks_for_day(att, app_cfg, emp=emp)
    active_b = getattr(att, "active_break_type", None) if att else None

    completed_quota_sec = 0
    completed_used_sec = 0
    for b in allowed:
        if active_b == b:
            continue
        used_sec = get_slot_used_seconds(att, b)
        if used_sec > 0 or ((getattr(att, f"{b}_minutes", 0) or 0) > 0):
            completed_quota_sec += get_break_duration_minutes(b, app_cfg) * 60
            completed_used_sec += used_sec

    net_balance_sec = completed_quota_sec - completed_used_sec
    carryover_sec = max(0, net_balance_sec)
    overage_to_absorb = max(0, -net_balance_sec)

    slots = {}
    carryover_target = None
    if carryover_sec > 0:
        if active_b and active_b in allowed and not is_break_used(att, active_b):
            carryover_target = active_b
        else:
            for candidate in ("lunch", "power1", "power2"):
                if candidate in allowed and not is_break_used(att, candidate):
                    carryover_target = candidate
                    break

    for b in ("lunch", "power1", "power2"):
        is_allowed = b in allowed
        base_min = get_break_duration_minutes(b, app_cfg)
        base_sec = base_min * 60
        used_sec = get_slot_used_seconds(att, b)
        used = is_break_used(att, b)

        deducted_sec = 0
        if is_allowed and not used and active_b != b and overage_to_absorb > 0:
            deducted_sec = min(base_sec, overage_to_absorb)
            overage_to_absorb -= deducted_sec

        bonus = carryover_sec if (carryover_target == b and not used and is_allowed) else 0
        avail_sec = 0 if (used or not is_allowed) else max(0, base_sec - deducted_sec + bonus)
        slots[b] = {
            "allowed": is_allowed,
            "base_minutes": base_min,
            "used": used,
            "active": active_b == b,
            "used_seconds": used_sec,
            "used_minutes": round(used_sec / 60.0, 1) if used_sec > 0 else 0,
            "deducted_seconds": deducted_sec,
            "available_seconds": avail_sec,
            "available_minutes": round(avail_sec / 60.0, 1),
        }
    half_mode = None
    if has_approved_half_day(att):
        half_mode = (getattr(att, "half_slot", None) or "first_half").lower()
    deduct_hrs, deduct_reason = compute_break_overage_deduction(att, app_cfg, emp=emp)
    return {
        "active_break_type": active_b,
        "allowed_breaks": list(allowed),
        "half_day_mode": half_mode,
        "carryover_seconds": carryover_sec,
        "carryover_minutes": round(carryover_sec / 60.0, 1),
        "break_deduction_hours": deduct_hrs,
        "break_deduction_reason": deduct_reason,
        "total_used_seconds": get_total_break_seconds(att),
        "slots": slots,
    }


def compute_attendance_hours(
    att: Attendance,
    out_time: datetime,
    target_productive_hours: float,
    ot_buffer_hours: float = 1.0,
    company_break_hours: float = 1.0,
    app_cfg=None,
    emp=None,
) -> None:
    """
    Compute dedicated worked, productive, additional (buffer), and auto OT hours:
    - Dedicated worked hours = (OUT - IN) - real actual break hours taken (allowed half-day breaks not subtracted).
    - Regular productive pay caps at effective_target (e.g. 8.0h), so 8h dedicated + 1h break = 8h full day,
      and 7h dedicated + 1h break = 7h pay.
    - Full-day / Short-leave OT only starts after target + company_break (1h) + ot_buffer (1h) = 10h stay.
    """
    if not att.in_time or not out_time:
        return
    gross_hours = max(0.0, (out_time - att.in_time).total_seconds() / 3600.0)
    effective_target, actual_break_h, tail_window = get_effective_shift_params(
        att,
        target_productive_hours,
        company_break_hours=company_break_hours,
        app_cfg=app_cfg,
        emp=emp,
        ot_buffer_hours=ot_buffer_hours,
    )
    dedicated_hours = max(0.0, gross_hours - actual_break_h)
    deduct_hrs, deduct_reason = compute_break_overage_deduction(att, app_cfg=app_cfg, emp=emp)
    productive = max(0.0, min(dedicated_hours, effective_target) - deduct_hrs)

    if has_approved_half_day(att):
        auto_ot = max(0.0, dedicated_hours - effective_target - tail_window)
    else:
        comp_brk = max(0.0, float(company_break_hours if company_break_hours is not None else 1.0))
        ot_buf_only = max(0.0, tail_window - comp_brk)
        effective_ot_elapsed = max(0.0, gross_hours - max(actual_break_h, comp_brk))
        auto_ot = max(0.0, effective_ot_elapsed - effective_target - ot_buf_only)

    additional = max(0.0, dedicated_hours - min(dedicated_hours, effective_target) - auto_ot)

    att.out_time = out_time.replace(microsecond=0)
    att.worked_hours = round(dedicated_hours, 2)
    att.productive_hours = round(productive, 2)
    att.additional_hours = round(additional, 2)
    att.break_deduction_hours = deduct_hrs
    att.break_deduction_reason = deduct_reason
    att.auto_ot_hours = Decimal(f"{auto_ot:.2f}")
    manual_ot = float(att.manual_ot_hours or 0)
    att.total_ot_hours = Decimal(f"{(auto_ot + manual_ot):.2f}")


def get_ot_unlock_time(
    att: Attendance,
    target_productive_hours: float,
    ot_buffer_hours: float = 1.0,
    company_break_hours: float = 1.0,
    app_cfg=None,
    emp=None,
) -> datetime | None:
    """Unlock time for Overtime (in_time + effective target + fixed shift break pool + OT buffer)."""
    if not att.in_time:
        return None
    effective_target, _, tail_window = get_effective_shift_params(
        att,
        target_productive_hours,
        company_break_hours=company_break_hours,
        app_cfg=app_cfg,
        emp=emp,
        ot_buffer_hours=ot_buffer_hours,
    )
    total_seconds = int(round((effective_target + tail_window) * 3600))
    return att.in_time + timedelta(seconds=total_seconds)


def get_break_remaining_seconds(att: Optional[Attendance], now: datetime | None = None) -> int:
    if not att or not att.break_started_at or not att.break_ended_at:
        return 0
    current = now or get_local_now()
    rem = int((att.break_ended_at - current).total_seconds())
    return max(0, rem)
