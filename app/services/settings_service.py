import json
from typing import Any, Set
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.app_setting import AppSetting


HR_PERMISSION_CATALOG = [
    {
        "key": "view_other_attendance",
        "label": "View Other Employees' Attendance",
        "description": "View team daily/monthly attendance grid and attendance export.",
        "category": "Attendance",
        "default": True,
    },
    {
        "key": "edit_other_attendance",
        "label": "Edit Other Employees' Attendance",
        "description": "Manually insert or modify attendance punches, worked hours, and OT.",
        "category": "Attendance",
        "default": False,
    },
    {
        "key": "view_break_queue",
        "label": "View Team Break Queue",
        "description": "Monitor live break queue of other employees.",
        "category": "Attendance",
        "default": True,
    },
    {
        "key": "manage_missed_punch",
        "label": "Manage Missed Punches & Warnings",
        "description": "View missed punch queue, send warning notices, and approve requests.",
        "category": "Attendance",
        "default": True,
    },
    {
        "key": "view_salary_report",
        "label": "View Salary Report & Payroll Export",
        "description": "Access monthly salary/attendance reports and download payroll CSVs.",
        "category": "Payroll & Users",
        "default": True,
    },
    {
        "key": "view_employee_salary_fields",
        "label": "View Employee Salary & Bank Details",
        "description": "See salary figures, bank account, and IFSC fields in user directory.",
        "category": "Payroll & Users",
        "default": True,
    },
    {
        "key": "manage_users",
        "label": "Manage Employees & Departments",
        "description": "Create/edit employee profiles, activate/deactivate accounts, and manage departments.",
        "category": "Payroll & Users",
        "default": True,
    },
    {
        "key": "manage_user_policies",
        "label": "Manage Individual Employee Shift Policies",
        "description": "Set per-employee Half-Day timings, breaks, and Short Leave OT/cover overrides.",
        "category": "Office & Policies",
        "default": True,
    },
    {
        "key": "manage_leaves",
        "label": "Approve Leaves & Manage Holidays",
        "description": "Review leave requests (Paid/Unpaid/Half-Day/Short Leave) and manage holidays.",
        "category": "Office & Policies",
        "default": True,
    },
    {
        "key": "access_office_settings",
        "label": "Access Office Settings",
        "description": "View and modify global shift timings, Half-Day rules, Short Leave rules, and geofence.",
        "category": "Office & Policies",
        "default": False,
    },
    {
        "key": "view_hr_performance",
        "label": "View Employee Discipline & Performance",
        "description": "Open the Employee Discipline & Performance check page and drill-downs.",
        "category": "Analytics & Operations",
        "default": True,
    },
    {
        "key": "view_eod_reports",
        "label": "View Team EOD Reports",
        "description": "View and export EOD reports submitted by all employees.",
        "category": "Analytics & Operations",
        "default": True,
    },
    {
        "key": "manage_tasks",
        "label": "Manage Team Tasks",
        "description": "Create, assign, inspect, and update tasks across employees.",
        "category": "Analytics & Operations",
        "default": True,
    },
    {
        "key": "manage_petty_cash",
        "label": "Manage Petty Cash",
        "description": "View all team petty cash ledgers and approve/disburse entries.",
        "category": "Analytics & Operations",
        "default": True,
    },
]

DEFAULT_HR_PERMISSIONS: dict[str, bool] = {
    item["key"]: bool(item["default"]) for item in HR_PERMISSION_CATALOG
}


def normalize_hr_permissions(raw: Any) -> dict[str, bool]:
    """Merge partial/JSON HR permissions with defaults, ignoring unknown keys."""
    resolved = dict(DEFAULT_HR_PERMISSIONS)
    if raw is None:
        return resolved
    parsed = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return resolved
        try:
            parsed = json.loads(stripped)
        except Exception:
            return resolved
    if isinstance(parsed, dict):
        for key in DEFAULT_HR_PERMISSIONS:
            if key in parsed:
                resolved[key] = bool(parsed[key])
    return resolved


def get_hr_permissions(app_cfg, role: int | None = None) -> dict[str, bool]:
    """Resolve effective HR feature map (Master Admin always gets all True)."""
    if role == 1:
        return {k: True for k in DEFAULT_HR_PERMISSIONS}
    raw = getattr(app_cfg, "hr_permissions_json", None) if app_cfg is not None else None
    return normalize_hr_permissions(raw)


def get_short_leave_rules(app_cfg) -> dict[str, Any]:
    """Return global Admin-controlled Short Leave validation parameters."""
    max_h = getattr(app_cfg, "short_leave_max_hours", None) if app_cfg is not None else None
    first_h = getattr(app_cfg, "short_leave_first_window_hours", None) if app_cfg is not None else None
    last_h = getattr(app_cfg, "short_leave_last_window_hours", None) if app_cfg is not None else None
    mid = getattr(app_cfg, "short_leave_allow_mid_shift", None) if app_cfg is not None else None
    monthly = getattr(app_cfg, "short_leave_monthly_limit", None) if app_cfg is not None else None
    return {
        "short_leave_max_hours": float(max_h) if max_h is not None and float(max_h) > 0 else 2.0,
        "short_leave_first_window_hours": float(first_h) if first_h is not None and float(first_h) >= 0 else 2.0,
        "short_leave_last_window_hours": float(last_h) if last_h is not None and float(last_h) >= 0 else 2.0,
        "short_leave_allow_mid_shift": bool(int(mid) == 1) if mid is not None else False,
        "short_leave_monthly_limit": max(0, int(monthly)) if monthly is not None else 0,
    }


def parse_week_off_weekdays(raw: str | None) -> Set[int]:
    """
    Parse configured week-off weekday indices (0=Mon .. 6=Sun).
    None/empty defaults to {5, 6} (Saturday & Sunday); 'none' means no recurring week offs.
    """
    if raw is None:
        return {5, 6}
    cleaned = str(raw).strip().lower()
    if cleaned in ("none", "off", "-1"):
        return set()
    if not cleaned:
        return {5, 6}
    days: Set[int] = set()
    for part in cleaned.split(","):
        p = part.strip()
        if p.isdigit():
            val = int(p)
            if 0 <= val <= 6:
                days.add(val)
    return days if days else {5, 6}


def normalize_week_off_days(raw: str | None) -> str:
    """Canonicalize comma-separated weekday indices or 'none'."""
    if raw is None:
        return "5,6"
    cleaned = str(raw).strip().lower()
    if cleaned in ("none", "off", "-1"):
        return "none"
    parsed = sorted(parse_week_off_weekdays(cleaned))
    return ",".join(str(d) for d in parsed) if parsed else "5,6"


def get_target_productive_hours(app_cfg, emp=None) -> float:
    """
    Use Admin Settings' Target Productive Hours (`total_productive_hours`) as the primary
    daily productive shift target, falling back to employee `productive_time` or 8.0.
    """
    cfg_val = getattr(app_cfg, "total_productive_hours", None) if app_cfg is not None else None
    if cfg_val is not None and float(cfg_val) > 0:
        return float(cfg_val)
    emp_val = getattr(emp, "productive_time", None) if emp is not None else None
    if emp_val is not None and float(emp_val) > 0:
        return float(emp_val)
    return 8.0


def get_ot_buffer_hours(app_cfg) -> float:
    """Read Admin Settings' unpaid OT buffer hours cleanly (allowing 0.0)."""
    val = getattr(app_cfg, "ot_buffer_hours", None) if app_cfg is not None else None
    return float(val) if val is not None else 1.0


ALLOWED_BREAK_ORDER = ("lunch", "power1", "power2")


def parse_allowed_breaks(raw: str | list | tuple | None) -> tuple[str, ...]:
    """Parse Admin-configured allowed break slots (lunch, power1, power2) in canonical order."""
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(x).strip().lower() for x in raw]
    else:
        tokens = [p.strip().lower() for p in str(raw).split(",")]
    selected = {t for t in tokens if t in ALLOWED_BREAK_ORDER}
    return tuple(b for b in ALLOWED_BREAK_ORDER if b in selected)


def normalize_allowed_breaks(raw: str | list | tuple | None) -> str:
    """Serialize break allow-list cleanly as CSV (e.g. 'power2', 'lunch,power2', or '')."""
    return ",".join(parse_allowed_breaks(raw))


def get_half_day_work_hours(
    app_cfg,
    half_slot: str | None,
    target_productive_hours: float | None = None,
    emp=None,
) -> float:
    """
    Return effective working hours required for a Half-Day shift (per-employee override -> global Admin -> target/2):
    - half_slot == 'second_half' (2nd Half off -> working 1st Half): `half_first_work_hours`
    - half_slot == 'first_half' (1st Half off -> working 2nd Half): `half_second_work_hours`
    """
    slot = (half_slot or "first_half").lower().strip()
    emp_raw = (
        getattr(emp, "half_second_work_hours", None)
        if slot == "first_half"
        else getattr(emp, "half_first_work_hours", None)
    ) if emp is not None else None
    if emp_raw is not None and float(emp_raw) > 0:
        return float(emp_raw)
    if app_cfg is not None:
        raw = (
            getattr(app_cfg, "half_second_work_hours", None)
            if slot == "first_half"
            else getattr(app_cfg, "half_first_work_hours", None)
        )
        if raw is not None and float(raw) > 0:
            return float(raw)
    base = (
        float(target_productive_hours)
        if (target_productive_hours is not None and float(target_productive_hours) > 0)
        else 8.0
    )
    return round(base / 2.0, 2)


def get_half_day_allowed_breaks(app_cfg, half_slot: str | None, emp=None) -> tuple[str, ...]:
    """Return allowed break slots for a Half-Day shift (employee override -> global Admin -> default)."""
    slot = (half_slot or "first_half").lower().strip()
    if slot == "first_half":
        emp_raw = getattr(emp, "half_second_allowed_breaks", None) if emp is not None else None
        if emp_raw is not None:
            return parse_allowed_breaks(emp_raw)
        cfg_raw = getattr(app_cfg, "half_second_allowed_breaks", None) if app_cfg is not None else "power2"
        return parse_allowed_breaks("power2" if cfg_raw is None else cfg_raw)

    emp_raw = getattr(emp, "half_first_allowed_breaks", None) if emp is not None else None
    if emp_raw is not None:
        return parse_allowed_breaks(emp_raw)
    cfg_raw = getattr(app_cfg, "half_first_allowed_breaks", None) if app_cfg is not None else ""
    return parse_allowed_breaks("" if cfg_raw is None else cfg_raw)


def get_half_day_ot_buffer_hours(app_cfg, emp=None, fallback: float | None = None) -> float:
    """Half-Day OT buffer hours (employee override -> global Half-Day buffer -> full-day buffer)."""
    if emp is not None:
        emp_val = getattr(emp, "half_day_ot_buffer_hours", None)
        if emp_val is not None:
            return max(0.0, float(emp_val))
    if app_cfg is not None:
        cfg_val = getattr(app_cfg, "half_day_ot_buffer_hours", None)
        if cfg_val is not None:
            return max(0.0, float(cfg_val))
    return float(fallback) if fallback is not None else get_ot_buffer_hours(app_cfg)


def get_short_leave_ot_buffer_hours(app_cfg, emp=None, fallback: float | None = None) -> float:
    """Short Leave OT buffer hours (employee override -> global Short Leave buffer -> full-day buffer)."""
    if emp is not None:
        emp_val = getattr(emp, "short_leave_ot_buffer_hours", None)
        if emp_val is not None:
            return max(0.0, float(emp_val))
    if app_cfg is not None:
        cfg_val = getattr(app_cfg, "short_leave_ot_buffer_hours", None)
        if cfg_val is not None:
            return max(0.0, float(cfg_val))
    return float(fallback) if fallback is not None else get_ot_buffer_hours(app_cfg)


def get_short_leave_can_cover(app_cfg, emp=None) -> bool:
    """Whether employee can cover Unpaid Short Leave hours by working longer up to full daily target."""
    if emp is not None:
        emp_val = getattr(emp, "short_leave_can_cover", None)
        if emp_val is not None:
            return int(emp_val) == 1
    if app_cfg is not None:
        return bool(int(getattr(app_cfg, "short_leave_can_cover", 0) or 0) == 1)
    return False


def serialize_effective_settings(app_cfg, emp=None) -> dict:
    """
    Serialize office settings resolved with any employee-level overrides cleanly
    for `/admin/settings/current` and `/attendance/today`.
    """
    full_t = get_target_productive_hours(app_cfg, emp)
    h1_breaks = get_half_day_allowed_breaks(app_cfg, "second_half", emp=emp)
    h2_breaks = get_half_day_allowed_breaks(app_cfg, "first_half", emp=emp)
    h1_start = (
        getattr(emp, "half_first_start_time", None) if emp is not None else None
    ) or getattr(app_cfg, "half_first_start_time", None) or "09:30"
    h1_end = (
        getattr(emp, "half_first_end_time", None) if emp is not None else None
    ) or getattr(app_cfg, "half_first_end_time", None) or "13:30"
    h2_start = (
        getattr(emp, "half_second_start_time", None) if emp is not None else None
    ) or getattr(app_cfg, "half_second_start_time", None) or "14:00"
    h2_end = (
        getattr(emp, "half_second_end_time", None) if emp is not None else None
    ) or getattr(app_cfg, "half_second_end_time", None) or "18:30"
    h1_hrs = get_half_day_work_hours(app_cfg, "second_half", full_t, emp=emp)
    h2_hrs = get_half_day_work_hours(app_cfg, "first_half", full_t, emp=emp)
    return {
        "check_in_time": app_cfg.check_in_time,
        "check_out_time": app_cfg.check_out_time,
        "grace_minutes": app_cfg.grace_minutes,
        "total_productive_hours": app_cfg.total_productive_hours,
        "break_unlock_mode": getattr(app_cfg, "break_unlock_mode", "after_hours") or "after_hours",
        "break_min_worked_hours": getattr(app_cfg, "break_min_worked_hours", 4.0) or 4.0,
        "break_unlock_time": app_cfg.break_unlock_time,
        "lunch_minutes": app_cfg.lunch_minutes,
        "power1_minutes": app_cfg.power1_minutes,
        "power2_minutes": app_cfg.power2_minutes,
        "ot_buffer_hours": app_cfg.ot_buffer_hours,
        "geofence_enabled": bool(getattr(app_cfg, "geofence_enabled", 1)),
        "office_name": app_cfg.office_name,
        "office_latitude": app_cfg.office_latitude,
        "office_longitude": app_cfg.office_longitude,
        "office_radius_meters": app_cfg.office_radius_meters,
        "missed_punch_max_free": getattr(app_cfg, "missed_punch_max_free", 3) or 3,
        "missed_punch_penalty_hours": float(getattr(app_cfg, "missed_punch_penalty_hours", 4.0) or 4.0),
        "week_off_days": normalize_week_off_days(getattr(app_cfg, "week_off_days", "5,6")),
        "half_first_work_hours": h1_hrs,
        "half_first_start_time": h1_start,
        "half_first_end_time": h1_end,
        "half_first_allowed_breaks": ",".join(h1_breaks),
        "half_first_allowed_breaks_list": list(h1_breaks),
        "half_second_work_hours": h2_hrs,
        "half_second_start_time": h2_start,
        "half_second_end_time": h2_end,
        "half_second_allowed_breaks": ",".join(h2_breaks),
        "half_second_allowed_breaks_list": list(h2_breaks),
        "half_day_ot_buffer_hours": get_half_day_ot_buffer_hours(app_cfg, emp=emp),
        "short_leave_ot_buffer_hours": get_short_leave_ot_buffer_hours(app_cfg, emp=emp),
        "short_leave_can_cover": get_short_leave_can_cover(app_cfg, emp=emp),
        **get_short_leave_rules(app_cfg),
        **(
            {"hr_permissions": get_hr_permissions(app_cfg, role=getattr(emp, "user_type", None))}
            if (emp is None or getattr(emp, "user_type", None) in (1, 3))
            else {}
        ),
    }


def get_company_break_hours(app_cfg) -> float:
    """Total company-allotted break hours across Lunch + Power 1 + Power 2 (default 60m = 1.0h)."""
    if app_cfg is None:
        return 1.0
    lunch = int(getattr(app_cfg, "lunch_minutes", 30) if getattr(app_cfg, "lunch_minutes", None) is not None else 30)
    p1 = int(getattr(app_cfg, "power1_minutes", 15) if getattr(app_cfg, "power1_minutes", None) is not None else 15)
    p2 = int(getattr(app_cfg, "power2_minutes", 15) if getattr(app_cfg, "power2_minutes", None) is not None else 15)
    total_mins = max(0, lunch + p1 + p2)
    return round(total_mins / 60.0, 4) if total_mins > 0 else 1.0


async def get_or_create_settings(db: AsyncSession) -> AppSetting:
    res = await db.execute(select(AppSetting).where(AppSetting.id == 1))
    setting = res.scalar_one_or_none()
    if not setting:
        setting = AppSetting(id=1)
        db.add(setting)
        await db.commit()
        await db.refresh(setting)
    return setting
