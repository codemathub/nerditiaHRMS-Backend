import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Optional
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import Attendance
from app.models.department import Department
from app.models.eod_report import EODReport
from app.models.holiday import Holiday
from app.models.leave_request import LeaveRequest
from app.models.missed_punch import MissedPunchLog
from app.models.task import Task
from app.models.user import User, UserRole
from app.services.attendance_service import get_slot_used_seconds, get_total_break_seconds
from app.services.salary_service import classify_day_status
from app.services.settings_service import (
    get_company_break_hours,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_target_productive_hours,
    parse_week_off_weekdays,
)


def _hhmm_to_minutes(hhmm: Optional[str], fallback: int = 9 * 60 + 30) -> int:
    if not hhmm:
        return fallback
    try:
        parts = [int(x) for x in str(hhmm).strip().split(":")[:2]]
        return parts[0] * 60 + parts[1]
    except Exception:
        return fallback


def _expected_start_minutes(app_cfg, emp: User, att: Attendance) -> int:
    """Resolve the fair expected punch-in minute for punctuality on normal, half, or short-leave days."""
    base_start = _hhmm_to_minutes(getattr(app_cfg, "check_in_time", None), 9 * 60 + 30)
    leave_status = getattr(att, "leave_status", None)
    is_paid = bool(getattr(att, "is_paid_leave", 0))
    ltype = getattr(att, "leave_type", None)
    has_leave = leave_status == "approved" or is_paid or ltype in ("paid", "unpaid")
    if not has_leave:
        return base_start

    dur = (getattr(att, "leave_duration", None) or "full").lower()
    if dur == "half" and getattr(att, "half_slot", None) == "first_half":
        emp_h2 = getattr(emp, "half_second_start_time", None)
        cfg_h2 = getattr(app_cfg, "half_second_start_time", None)
        return _hhmm_to_minutes(emp_h2 or cfg_h2, 14 * 60)

    if dur == "short" and getattr(att, "short_start_time", None) and getattr(att, "short_end_time", None):
        s_m = _hhmm_to_minutes(att.short_start_time, base_start)
        e_m = _hhmm_to_minutes(att.short_end_time, base_start)
        if s_m <= base_start + 30 and e_m > s_m:
            return e_m
    return base_start


async def _load_performance_inputs(
    db: AsyncSession,
    year: int,
    month: int,
    department_id: Optional[int] = None,
    employee_id: Optional[str] = None,
) -> dict[str, Any]:
    days_in_month = calendar.monthrange(year, month)[1]
    start_d = date(year, month, 1)
    end_d = date(year, month, days_in_month)
    start_dt = datetime(year, month, 1, 0, 0, 0)
    end_dt = datetime(year, month, days_in_month, 23, 59, 59)

    app_cfg = await get_or_create_settings(db)
    weekoff_weekdays = parse_week_off_weekdays(getattr(app_cfg, "week_off_days", "5,6"))
    ot_buf = get_ot_buffer_hours(app_cfg)
    company_brk = get_company_break_hours(app_cfg)
    company_brk_min = max(1.0, company_brk * 60.0)
    grace_min = max(0, int(getattr(app_cfg, "grace_minutes", 10) or 0))

    emp_stmt = (
        select(User)
        .where(User.user_status == 1, User.user_type != UserRole.MASTER_ADMIN)
        .order_by(User.user_name.asc())
    )
    if department_id is not None:
        emp_stmt = emp_stmt.where(User.department_id == department_id)
    if employee_id:
        emp_stmt = emp_stmt.where(User.employee_id == employee_id)
    employees = (await db.execute(emp_stmt)).scalars().all()
    emp_ids = [e.employee_id for e in employees]

    dept_map = {
        d.id: d.name for d in (await db.execute(select(Department))).scalars().all()
    }
    hol_map = {
        h.holiday_date: h
        for h in (
            await db.execute(
                select(Holiday).where(and_(Holiday.holiday_date >= start_d, Holiday.holiday_date <= end_d))
            )
        )
        .scalars()
        .all()
    }

    att_by_emp: dict[str, dict[date, Attendance]] = defaultdict(dict)
    mp_by_emp: dict[str, dict[date, MissedPunchLog]] = defaultdict(dict)
    leave_by_emp: dict[str, dict[date, LeaveRequest]] = defaultdict(dict)
    eod_dates_by_emp: dict[str, set[date]] = defaultdict(set)
    tasks_by_emp: dict[str, list[Task]] = defaultdict(list)

    if emp_ids:
        att_rows = (
            await db.execute(
                select(Attendance).where(
                    and_(
                        Attendance.employee_id.in_(emp_ids),
                        Attendance.att_date >= start_d,
                        Attendance.att_date <= end_d,
                    )
                )
            )
        ).scalars().all()
        for a in att_rows:
            att_by_emp[a.employee_id][a.att_date] = a

        mp_rows = (
            await db.execute(
                select(MissedPunchLog).where(
                    and_(
                        MissedPunchLog.employee_id.in_(emp_ids),
                        MissedPunchLog.att_date >= start_d,
                        MissedPunchLog.att_date <= end_d,
                    )
                )
            )
        ).scalars().all()
        for mp in mp_rows:
            mp_by_emp[mp.employee_id][mp.att_date] = mp

        lr_rows = (
            await db.execute(
                select(LeaveRequest).where(
                    and_(
                        LeaveRequest.employee_id.in_(emp_ids),
                        LeaveRequest.status.in_(["pending", "in_discussion", "rejected", "approved"]),
                        LeaveRequest.from_date <= end_d,
                        LeaveRequest.to_date >= start_d,
                    )
                )
            )
        ).scalars().all()
        for lr in lr_rows:
            cur = max(start_d, lr.from_date)
            end_l = min(end_d, lr.to_date)
            while cur <= end_l:
                existing = leave_by_emp[lr.employee_id].get(cur)
                if not existing or existing.status != "approved":
                    leave_by_emp[lr.employee_id][cur] = lr
                cur += timedelta(days=1)

        eod_rows = (
            await db.execute(
                select(EODReport.employee_id, EODReport.report_date).where(
                    and_(
                        EODReport.employee_id.in_(emp_ids),
                        EODReport.report_date >= start_d,
                        EODReport.report_date <= end_d,
                    )
                )
            )
        ).all()
        for eid, rdate in eod_rows:
            eod_dates_by_emp[eid].add(rdate)

        task_rows = (
            await db.execute(
                select(Task).where(
                    and_(
                        Task.assigned_to.in_(emp_ids),
                        or_(
                            and_(Task.due_date.is_not(None), Task.due_date >= start_d, Task.due_date <= end_d),
                            and_(Task.due_date.is_(None), Task.created_at >= start_dt, Task.created_at <= end_dt),
                        ),
                    )
                )
            )
        ).scalars().all()
        for t in task_rows:
            if t.assigned_to:
                tasks_by_emp[t.assigned_to].append(t)

    return {
        "year": year,
        "month": month,
        "days_in_month": days_in_month,
        "app_cfg": app_cfg,
        "weekoff_weekdays": weekoff_weekdays,
        "ot_buf": ot_buf,
        "company_brk": company_brk,
        "company_brk_min": company_brk_min,
        "grace_min": grace_min,
        "employees": employees,
        "dept_map": dept_map,
        "hol_map": hol_map,
        "att_by_emp": att_by_emp,
        "mp_by_emp": mp_by_emp,
        "leave_by_emp": leave_by_emp,
        "eod_dates_by_emp": eod_dates_by_emp,
        "tasks_by_emp": tasks_by_emp,
    }


def _evaluate_employee(
    emp: User,
    ctx: dict[str, Any],
    *,
    include_daily: bool = False,
) -> dict[str, Any]:
    today = date.today()
    year = ctx["year"]
    month = ctx["month"]
    days_in_month = ctx["days_in_month"]
    app_cfg = ctx["app_cfg"]
    target_prod = get_target_productive_hours(app_cfg, emp)
    company_brk_min = ctx["company_brk_min"]
    grace_min = ctx["grace_min"]

    att_map = ctx["att_by_emp"].get(emp.employee_id, {})
    mp_map = ctx["mp_by_emp"].get(emp.employee_id, {})
    leave_map = ctx["leave_by_emp"].get(emp.employee_id, {})
    eod_dates = ctx["eod_dates_by_emp"].get(emp.employee_id, set())
    emp_tasks = ctx["tasks_by_emp"].get(emp.employee_id, [])

    full_leave_days = 0
    half_day_count = 0
    short_leave_count = 0
    short_leave_hours = 0.0
    paid_leave_days = 0.0
    unpaid_leave_days = 0.0
    absent_days = 0
    working_days = 0
    present_days = 0.0
    punched_days = 0

    productive_hours = 0.0
    worked_hours = 0.0
    ot_hours = 0.0
    total_break_minutes = 0.0
    zero_break_days = 0
    low_break_days = 0

    on_time_days = 0
    late_days = 0
    total_late_minutes = 0
    missed_punch_hits = 0
    missed_punch_warnings = 0
    missed_punch_penalties = 0
    missed_punch_penalty_hours = 0.0

    daily_rows: list[dict[str, Any]] = []

    for d in range(1, days_in_month + 1):
        cur = date(year, month, d)
        att = att_map.get(cur)
        classified = classify_day_status(
            cur=cur,
            today=today,
            emp=emp,
            att=att,
            hol=ctx["hol_map"].get(cur),
            mp_log=mp_map.get(cur),
            leave_req=leave_map.get(cur),
            weekoff_weekdays=ctx["weekoff_weekdays"],
            target_productive_override=target_prod,
            ot_buffer_override=ctx["ot_buf"],
            company_break_override=ctx["company_brk"],
            app_cfg=app_cfg,
        )
        day_info = classified["day"]
        m = classified["metrics"]
        code = day_info["status_code"]

        if code not in ("holiday", "week_off", "not_joined", "upcoming"):
            working_days += 1

        present_days += m["present_inc"]
        paid_leave_days += m["paid_leave_inc"]
        unpaid_leave_days += m["unpaid_leave_inc"]
        absent_days += m["absent_inc"]
        productive_hours += m["productive_credit"]
        worked_hours += m["worked"]
        ot_hours += m["ot_hours"]
        if m["warn_no"] > 0:
            missed_punch_warnings += 1
        mp_log = mp_map.get(cur)
        is_mp_hit = bool(
            mp_log is not None
            or (att and att.in_time and not att.out_time and cur < today and not att.is_absent)
        )
        if is_mp_hit:
            missed_punch_hits += 1
        pen_hrs = float(
            (mp_log.penalty_hours if (mp_log and mp_log.penalty_applied) else 0.0)
            or (getattr(att, "missed_punch_penalty_hours", 0.0) or 0.0)
            or 0.0
        )
        if (mp_log and mp_log.penalty_applied) or pen_hrs > 0:
            missed_punch_penalties += 1
            missed_punch_penalty_hours += pen_hrs

        if code == "leave":
            full_leave_days += 1
        elif code == "half_leave":
            half_day_count += 1
        elif code == "short_leave":
            short_leave_count += 1
            short_leave_hours += float(getattr(att, "short_leave_hours", 0.0) or 0.0)

        late_min = 0
        brk_min = 0.0
        is_on_time: Optional[bool] = None
        if att and att.in_time and not att.is_absent:
            punched_days += 1
            brk_sec = get_total_break_seconds(att)
            brk_min = round(brk_sec / 60.0, 1)
            total_break_minutes += brk_min
            if brk_sec == 0:
                zero_break_days += 1
            if brk_min <= 15.0:
                low_break_days += 1

            exp_m = _expected_start_minutes(app_cfg, emp, att)
            actual_m = att.in_time.hour * 60 + att.in_time.minute
            if actual_m <= exp_m + grace_min:
                on_time_days += 1
                is_on_time = True
            else:
                late_days += 1
                late_min = actual_m - exp_m
                total_late_minutes += late_min
                is_on_time = False

        if include_daily and code != "upcoming":
            daily_rows.append(
                {
                    "date": cur.isoformat(),
                    "day_name": day_info.get("day_name"),
                    "status_code": code,
                    "status_label": day_info.get("status_label"),
                    "pay_label": day_info.get("pay_label"),
                    "in_time": day_info.get("in_time"),
                    "out_time": day_info.get("out_time"),
                    "breaks_minutes": brk_min,
                    "lunch_minutes": round(get_slot_used_seconds(att, "lunch") / 60.0, 1) if att else 0.0,
                    "power1_minutes": round(get_slot_used_seconds(att, "power1") / 60.0, 1) if att else 0.0,
                    "power2_minutes": round(get_slot_used_seconds(att, "power2") / 60.0, 1) if att else 0.0,
                    "worked_hours": day_info.get("worked_hours", 0.0),
                    "payable_hours": day_info.get("payable_hours", 0.0),
                    "ot_hours": day_info.get("ot_hours", 0.0),
                    "late_minutes": late_min,
                    "is_on_time": is_on_time,
                    "eod_submitted": cur in eod_dates,
                    "missed_punch_hit": is_mp_hit,
                    "missed_punch_warning": bool(m["warn_no"] > 0),
                    "missed_punch_warning_no": m["warn_no"],
                    "missed_punch_penalty_hours": round(pen_hrs, 2),
                    "missed_punch_request_status": mp_log.request_status if mp_log else "none",
                    "missed_punch_warning_note": mp_log.warning_note if mp_log else None,
                    "missed_punch_requested_out": (
                        mp_log.requested_out_time.strftime("%H:%M")
                        if (mp_log and mp_log.requested_out_time)
                        else None
                    ),
                }
            )

    avg_break_minutes = round(total_break_minutes / punched_days, 1) if punched_days > 0 else 0.0
    unused_break_pct = (
        round(max(0.0, (company_brk_min - avg_break_minutes) / company_brk_min * 100.0), 1)
        if punched_days > 0 and company_brk_min > 0
        else 0.0
    )
    attendance_pct = round(min(100.0, present_days / working_days * 100.0), 1) if working_days > 0 else 100.0
    target_hours = round(working_days * target_prod, 2)
    avg_late_minutes = round(total_late_minutes / late_days, 1) if late_days > 0 else 0.0

    eod_submitted_days = len(eod_dates)
    eod_rate_pct = round(min(100.0, eod_submitted_days / punched_days * 100.0), 1) if punched_days > 0 else 0.0

    tasks_total = len(emp_tasks)
    tasks_completed = sum(1 for t in emp_tasks if (t.status or "").lower() == "completed")
    task_rate_pct = round(tasks_completed / tasks_total * 100.0, 1) if tasks_total > 0 else 0.0

    total_leave_count = round(full_leave_days + half_day_count + short_leave_count, 2)

    record = {
        "user_id": emp.user_id,
        "employee_id": emp.employee_id,
        "user_name": emp.user_name,
        "designation": emp.designation,
        "department_id": emp.department_id,
        "department_name": ctx["dept_map"].get(emp.department_id) if emp.department_id else None,
        "working_days": working_days,
        "present_days": round(present_days, 2),
        "punched_days": punched_days,
        "attendance_pct": attendance_pct,
        "full_leave_days": full_leave_days,
        "half_day_count": half_day_count,
        "short_leave_count": short_leave_count,
        "short_leave_hours": round(short_leave_hours, 2),
        "absent_days": absent_days,
        "paid_leave_days": round(paid_leave_days, 2),
        "unpaid_leave_days": round(unpaid_leave_days, 2),
        "total_leave_count": total_leave_count,
        "total_break_minutes": round(total_break_minutes, 1),
        "avg_break_minutes": avg_break_minutes,
        "zero_break_days": zero_break_days,
        "low_break_days": low_break_days,
        "unused_break_pct": unused_break_pct,
        "productive_hours": round(productive_hours, 2),
        "worked_hours": round(worked_hours, 2),
        "target_hours": target_hours,
        "ot_hours": round(ot_hours, 2),
        "on_time_days": on_time_days,
        "late_days": late_days,
        "avg_late_minutes": avg_late_minutes,
        "missed_punch_hits": missed_punch_hits,
        "missed_punch_warnings": missed_punch_warnings,
        "missed_punch_penalties": missed_punch_penalties,
        "missed_punch_penalty_hours": round(missed_punch_penalty_hours, 2),
        "eod_submitted_days": eod_submitted_days,
        "eod_rate_pct": eod_rate_pct,
        "tasks_total": tasks_total,
        "tasks_completed": tasks_completed,
        "task_rate_pct": task_rate_pct,
    }
    if include_daily:
        record["days"] = daily_rows
    return record


async def compute_performance_summary(
    db: AsyncSession,
    year: int,
    month: int,
    department_id: Optional[int] = None,
    employee_id: Optional[str] = None,
) -> dict[str, Any]:
    ctx = await _load_performance_inputs(
        db, year, month, department_id=department_id, employee_id=employee_id
    )
    items = [_evaluate_employee(emp, ctx, include_daily=False) for emp in ctx["employees"]]

    # Default ordering: fewest leaves/absents first, then fewest half/short leaves, lowest avg break, most present days
    items.sort(
        key=lambda r: (
            r["absent_days"],
            r["full_leave_days"],
            r["half_day_count"],
            r["short_leave_count"],
            r["avg_break_minutes"],
            -r["present_days"],
            r["user_name"].lower(),
        )
    )

    zero_leave_employees = [
        r for r in items
        if r["working_days"] > 0
        and r["full_leave_days"] == 0
        and r["half_day_count"] == 0
        and r["short_leave_count"] == 0
        and r["absent_days"] == 0
    ]
    punched_items = [r for r in items if r["punched_days"] > 0]
    lowest_leave_employees = sorted(
        [r for r in items if r["working_days"] > 0],
        key=lambda r: (
            r["absent_days"] + r["full_leave_days"] + r["half_day_count"] * 0.5 + r["short_leave_count"] * 0.25,
            -r["present_days"],
        ),
    )[:5]
    lowest_break_employees = sorted(
        punched_items,
        key=lambda r: (r["avg_break_minutes"], -r["zero_break_days"], -r["punched_days"]),
    )[:5]
    most_punctual_employees = sorted(
        punched_items,
        key=lambda r: (r["late_days"], r["avg_late_minutes"], -r["on_time_days"]),
    )[:5]

    return {
        "month": f"{year:04d}-{month:02d}",
        "company_break_minutes": int(round(ctx["company_brk_min"])),
        "grace_minutes": ctx["grace_min"],
        "total_employees": len(items),
        "summary_counts": {
            "zero_leave_count": len(zero_leave_employees),
            "zero_break_day_employees": sum(1 for r in punched_items if r["zero_break_days"] > 0),
            "perfect_punctuality_count": sum(1 for r in punched_items if r["late_days"] == 0),
        },
        "highlights": {
            "zero_leave_employees": zero_leave_employees[:10],
            "lowest_leave_employees": lowest_leave_employees,
            "lowest_break_employees": lowest_break_employees,
            "most_punctual_employees": most_punctual_employees,
        },
        "items": items,
    }


async def compute_employee_performance_detail(
    db: AsyncSession,
    employee_id: str,
    year: int,
    month: int,
) -> Optional[dict[str, Any]]:
    ctx = await _load_performance_inputs(db, year, month, employee_id=employee_id)
    if not ctx["employees"]:
        return None
    emp = ctx["employees"][0]
    detail = _evaluate_employee(emp, ctx, include_daily=True)
    detail["month"] = f"{year:04d}-{month:02d}"
    detail["company_break_minutes"] = int(round(ctx["company_brk_min"]))
    return detail
