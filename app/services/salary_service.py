import calendar
from datetime import date, timedelta
from typing import Dict, List, Optional, Set
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import Attendance
from app.models.holiday import Holiday
from app.models.leave_request import LeaveRequest
from app.models.missed_punch import MissedPunchLog
from app.models.user import User
from app.services.attendance_service import (
    compute_break_overage_deduction,
    get_total_break_seconds,
)
from app.services.settings_service import (
    get_company_break_hours,
    get_half_day_ot_buffer_hours,
    get_half_day_work_hours,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_short_leave_can_cover,
    get_short_leave_ot_buffer_hours,
    get_target_productive_hours,
    parse_week_off_weekdays,
)


def classify_day_status(
    *,
    cur: date,
    today: date,
    emp: User,
    att: Optional[Attendance],
    hol: Optional[Holiday],
    mp_log: Optional[MissedPunchLog],
    leave_req: Optional[LeaveRequest],
    weekoff_weekdays: Set[int],
    target_productive_override: Optional[float] = None,
    ot_buffer_override: Optional[float] = None,
    company_break_override: Optional[float] = None,
    app_cfg=None,
) -> dict:
    """
    Single source of truth for attendance status, pay label, and payable hours
    shared across Reports, Admin Manage Attendance, Web, and Mobile.
    """
    target_productive = (
        float(target_productive_override)
        if target_productive_override is not None and float(target_productive_override) > 0
        else float(emp.productive_time or 8.0)
    )
    ot_buffer = float(ot_buffer_override) if ot_buffer_override is not None else 1.0
    company_break = (
        float(company_break_override)
        if company_break_override is not None
        else get_company_break_hours(app_cfg)
    )
    effective_join = emp.joining_date or (emp.created_at.date() if getattr(emp, "created_at", None) else None)
    joined = (
        (att is not None)
        or (leave_req is not None)
        or (effective_join is None)
        or (cur >= effective_join)
    )

    hol_type = (getattr(hol, "type", None) or "").lower() if hol else ""
    is_manual_weekoff = bool(hol and hol_type == "weekly_off")
    is_week_off = is_manual_weekoff or (cur.weekday() in weekoff_weekdays)
    is_holiday = bool(hol and not is_manual_weekoff)

    breaks_sec = get_total_break_seconds(att) if att else 0
    breaks_min = round(breaks_sec / 60.0, 1) if breaks_sec > 0 else 0
    worked = float(att.worked_hours or 0) if att else 0.0
    ot_hours = float(att.total_ot_hours or 0) if att else 0.0

    is_paid_leave = bool(att.is_paid_leave) if att else False
    leave_status = getattr(att, "leave_status", None) if att else None
    leave_type = getattr(att, "leave_type", None) if att else None
    dur = (getattr(att, "leave_duration", None) or "full").lower() if att else "full"
    short_hrs = float(getattr(att, "short_leave_hours", 0.0) or 0.0) if att else 0.0
    has_approved_leave = bool(
        att and (leave_status == "approved" or is_paid_leave or leave_type in ("paid", "unpaid"))
    )

    warn_no = (
        int(mp_log.warning_count_in_month or 0)
        if mp_log and (mp_log.warning_count_in_month or 0) > 0
        else int(getattr(att, "missed_punch_warning_no", 0) or 0)
        if att
        else 0
    )
    penalty_hrs = (
        float(mp_log.penalty_hours or 0.0)
        if mp_log and mp_log.penalty_applied
        else float(getattr(att, "missed_punch_penalty_hours", 0.0) or 0.0)
        if att
        else 0.0
    )

    present_inc = 0.0
    paid_leave_inc = 0.0
    unpaid_leave_inc = 0.0
    absent_inc = 0
    holiday_inc = 0
    week_off_inc = 0
    productive_credit = 0.0
    deficit = 0.0
    payable = 0.0

    status_code = "upcoming"
    status_label = "-"
    pay_status = "none"
    pay_label = "-"
    status_reason: Optional[str] = None
    is_absent_flag = False

    if not joined:
        status_code = "not_joined"
        status_label = "-"
    elif att and att.in_time and not att.is_absent:
        # Employee punched IN (normal, half/short leave, or worked on holiday/week off)
        # Only productive work up to daily target (+ approved paid leave credit) + real OT after buffer is payable;
        # the OT buffer window itself is NEVER paid and OT is never double-counted inside `worked`.
        manual_ot = float(getattr(att, "manual_ot_hours", 0) or 0)
        actual_brk_h = breaks_sec / 3600.0
        gross_est = (
            max(0.0, (att.out_time - att.in_time).total_seconds() / 3600.0)
            if att.out_time
            else (worked + actual_brk_h)
        )
        if penalty_hrs > 0:
            ot_hours = 0.0
        elif has_approved_leave and dur == "half":
            slot_hrs = get_half_day_work_hours(
                app_cfg, getattr(att, "half_slot", None), target_productive, emp=emp
            )
            half_ot_buf = get_half_day_ot_buffer_hours(app_cfg, emp=emp, fallback=ot_buffer)
            ot_hours = round(max(0.0, worked - slot_hrs - half_ot_buf) + manual_ot, 2)
        elif has_approved_leave and dur == "short":
            req_short_work = max(0.0, target_productive - min(short_hrs, target_productive))
            allow_cover = get_short_leave_can_cover(app_cfg, emp=emp) and (not is_paid_leave)
            ot_target = target_productive if allow_cover else req_short_work
            sl_ot_buf = get_short_leave_ot_buffer_hours(app_cfg, emp=emp, fallback=ot_buffer)
            eff_ot_elapsed = max(0.0, gross_est - max(actual_brk_h, company_break))
            ot_hours = round(max(0.0, eff_ot_elapsed - ot_target - sl_ot_buf) + manual_ot, 2)
        elif worked > 0 or att.out_time:
            eff_ot_elapsed = max(0.0, gross_est - max(actual_brk_h, company_break))
            ot_hours = round(max(0.0, eff_ot_elapsed - target_productive - ot_buffer) + manual_ot, 2)

        if has_approved_leave and dur == "half":
            slot_lbl = "2nd Half" if getattr(att, "half_slot", None) == "second_half" else "1st Half"
            slot_hrs = get_half_day_work_hours(
                app_cfg, getattr(att, "half_slot", None), target_productive, emp=emp
            )
            leave_half_credit = max(0.0, target_productive - slot_hrs)
            leave_credit = leave_half_credit if is_paid_leave else 0.0
            if is_paid_leave:
                paid_leave_inc = 0.5
            else:
                unpaid_leave_inc = 0.5
            worked_cap = slot_hrs
            productive_done = min(worked, worked_cap)
            payable = max(0.0, productive_done + leave_credit + ot_hours)
            deficit = max(0.0, max(0.0, target_productive - leave_half_credit) - worked)
            present_inc = 0.5
            productive_credit = productive_done + leave_credit
            status_code = "half_leave"
            status_label = "Half Leave"
            status_reason = slot_lbl
            pay_status = "paid" if is_paid_leave else "unpaid"
            pay_label = "Paid" if is_paid_leave else "Unpaid"
        elif has_approved_leave and dur == "short":
            req_short_work = max(0.0, target_productive - min(short_hrs, target_productive))
            leave_credit = min(short_hrs, target_productive) if is_paid_leave else 0.0
            if target_productive > 0:
                if is_paid_leave:
                    paid_leave_inc = round(short_hrs / target_productive, 2)
                else:
                    unpaid_leave_inc = round(short_hrs / target_productive, 2)
            allow_cover = get_short_leave_can_cover(app_cfg, emp=emp) and (not is_paid_leave)
            worked_cap = target_productive if allow_cover else req_short_work
            productive_done = min(worked, worked_cap)
            payable = max(0.0, productive_done + leave_credit + ot_hours)
            deficit = max(0.0, req_short_work - worked)
            present_inc = 1.0
            productive_credit = productive_done + leave_credit
            timing = (
                f"{att.short_start_time}–{att.short_end_time}"
                if getattr(att, "short_start_time", None) and getattr(att, "short_end_time", None)
                else f"{short_hrs}h"
            )
            status_code = "short_leave"
            status_label = "Short Leave"
            status_reason = timing
            pay_status = "paid" if is_paid_leave else "unpaid"
            pay_label = "Paid" if is_paid_leave else "Unpaid"
        elif is_holiday:
            payable = max(target_productive, min(worked, target_productive) + ot_hours)
            present_inc = 1.0
            productive_credit = target_productive
            status_code = "present"
            status_label = "Present (Holiday)"
            status_reason = hol.title if hol else None
            pay_status = "paid"
            pay_label = "Paid"
        elif is_week_off:
            payable = max(target_productive, min(worked, target_productive) + ot_hours)
            present_inc = 1.0
            productive_credit = target_productive
            status_code = "present"
            status_label = "Present (Week Off)"
            status_reason = cur.strftime("%A")
            pay_status = "paid"
            pay_label = "Paid"
        else:
            productive_done = min(worked, target_productive)
            payable = max(0.0, productive_done + ot_hours)
            deficit = max(0.0, target_productive - productive_done)
            present_inc = 1.0
            productive_credit = productive_done
            status_code = "present"
            status_label = "Present"
            pay_status = "paid"
            pay_label = "Paid"
    elif is_holiday:
        status_code = "holiday"
        status_label = "Holiday"
        pay_status = "paid"
        pay_label = "Paid"
        title = hol.title if hol and hol.title else "Holiday"
        if cur <= today:
            holiday_inc = 1
            payable = target_productive
            productive_credit = target_productive
            status_reason = hol.title if hol else None
        else:
            payable = 0.0
            status_reason = f"{title} (Upcoming)"
    elif is_week_off:
        status_code = "week_off"
        status_label = "Week Off"
        pay_status = "paid"
        pay_label = "Paid"
        if cur <= today:
            week_off_inc = 1
            payable = target_productive
            productive_credit = target_productive
            status_reason = cur.strftime("%A")
        else:
            payable = 0.0
            status_reason = f"{cur.strftime('%A')} (Upcoming)"
    elif has_approved_leave:
        # Approved leave without punch IN (never labeled Absent even when unpaid)
        if dur == "half":
            slot_lbl = "2nd Half" if getattr(att, "half_slot", None) == "second_half" else "1st Half"
            req_half_work = get_half_day_work_hours(
                app_cfg, getattr(att, "half_slot", None), target_productive, emp=emp
            )
            leave_half_credit = max(0.0, target_productive - req_half_work)
            payable = leave_half_credit if is_paid_leave else 0.0
            if is_paid_leave:
                paid_leave_inc = 0.5
                productive_credit = leave_half_credit
            else:
                unpaid_leave_inc = 0.5
            status_code = "half_leave"
            status_label = "Half Leave"
            status_reason = slot_lbl
            pay_status = "paid" if is_paid_leave else "unpaid"
            pay_label = "Paid" if is_paid_leave else "Unpaid"
        elif dur == "short":
            payable = short_hrs if is_paid_leave else 0.0
            if target_productive > 0:
                if is_paid_leave:
                    paid_leave_inc = round(short_hrs / target_productive, 2)
                    productive_credit = short_hrs
                else:
                    unpaid_leave_inc = round(short_hrs / target_productive, 2)
            status_code = "short_leave"
            status_label = "Short Leave"
            status_reason = f"{short_hrs}h"
            pay_status = "paid" if is_paid_leave else "unpaid"
            pay_label = "Paid" if is_paid_leave else "Unpaid"
        elif is_paid_leave:
            payable = target_productive
            paid_leave_inc = 1.0
            productive_credit = target_productive
            status_code = "leave"
            status_label = "Leave"
            pay_status = "paid"
            pay_label = "Paid"
        else:
            payable = 0.0
            unpaid_leave_inc = 1.0
            status_code = "leave"
            status_label = "Leave"
            pay_status = "unpaid"
            pay_label = "Unpaid"
    elif att and (att.is_absent or leave_status == "rejected"):
        is_absent_flag = True
        absent_inc = 1
        payable = 0.0
        deficit = target_productive
        status_code = "absent"
        status_label = "Absent"
        status_reason = "Not Approved" if leave_status == "rejected" else "Marked Absent"
        pay_status = "unpaid"
        pay_label = "Unpaid"
    elif cur < today:
        # Past working day with neither Punch IN nor Approved Leave -> Automatic Absent
        is_absent_flag = True
        absent_inc = 1
        payable = 0.0
        deficit = target_productive
        status_code = "absent"
        status_label = "Absent"
        lr_status = (getattr(leave_req, "status", None) or "").lower() if leave_req else ""
        status_reason = "Not Approved" if lr_status in ("rejected", "pending", "in_discussion") else "Not Informed"
        pay_status = "unpaid"
        pay_label = "Unpaid"
    elif cur == today:
        status_code = "pending"
        status_label = "Not Marked"
        pay_status = "none"
        pay_label = "-"
    else:
        status_code = "upcoming"
        status_label = "Upcoming"
        pay_status = "none"
        pay_label = "-"

    brk_deduct_hrs, brk_deduct_reason = (
        compute_break_overage_deduction(att, app_cfg=app_cfg, emp=emp)
        if att
        else (0.0, None)
    )
    if brk_deduct_hrs <= 0 and att and float(getattr(att, "break_deduction_hours", 0.0) or 0.0) > 0:
        brk_deduct_hrs = float(getattr(att, "break_deduction_hours", 0.0) or 0.0)
        brk_deduct_reason = getattr(att, "break_deduction_reason", None)

    if brk_deduct_hrs > 0:
        payable = max(0.0, payable - brk_deduct_hrs)
        productive_credit = max(0.0, productive_credit - brk_deduct_hrs)

    if penalty_hrs > 0:
        payable = max(0.0, payable - penalty_hrs)

    return {
        "day": {
            "date": cur.isoformat(),
            "day_name": cur.strftime("%a"),
            "in_time": att.in_time.strftime("%H:%M:%S") if (att and att.in_time) else None,
            "out_time": att.out_time.strftime("%H:%M:%S") if (att and att.out_time) else None,
            "breaks_minutes": breaks_min,
            "breaks_seconds": breaks_sec,
            "break_deduction_hours": round(brk_deduct_hrs, 2),
            "break_deduction_reason": brk_deduct_reason,
            "worked": round(worked, 2),
            "deficit": round(deficit, 2),
            "ot_hours": round(ot_hours, 2),
            "payable_hours": round(payable, 2),
            "penalty_hours": round(penalty_hrs, 2),
            "missed_punch_warning_no": warn_no,
            "missed_punch_request_status": mp_log.request_status if mp_log else None,
            "is_paid_leave": is_paid_leave,
            "is_approved_leave": has_approved_leave,
            "leave_duration": att.leave_duration if att else None,
            "half_slot": getattr(att, "half_slot", None) if att else None,
            "short_start_time": getattr(att, "short_start_time", None) if att else None,
            "short_end_time": getattr(att, "short_end_time", None) if att else None,
            "short_leave_hours": short_hrs,
            "leave_type": leave_type,
            "leave_status": leave_status,
            "leave_reason": att.leave_reason if att else None,
            "is_holiday": is_holiday,
            "holiday_title": hol.title if is_holiday and hol else None,
            "is_week_off": is_week_off,
            "is_absent": is_absent_flag,
            "in_location": att.in_location if att else None,
            "out_location": att.out_location if att else None,
            "status_code": status_code,
            "status_label": status_label,
            "pay_status": pay_status,
            "pay_label": pay_label,
            "status_reason": status_reason,
        },
        "metrics": {
            "present_inc": present_inc,
            "paid_leave_inc": paid_leave_inc,
            "unpaid_leave_inc": unpaid_leave_inc,
            "absent_inc": absent_inc,
            "holiday_inc": holiday_inc,
            "week_off_inc": week_off_inc,
            "productive_credit": productive_credit,
            "worked": worked,
            "ot_hours": ot_hours,
            "deficit": deficit,
            "payable": payable,
            "penalty_hrs": penalty_hrs,
            "warn_no": warn_no,
            "mp_fixed": bool(mp_log and mp_log.request_status == "approved"),
        },
    }


async def load_month_context(
    db: AsyncSession,
    employee_id: str,
    year: int,
    month: int,
) -> dict:
    """Preload attendance, holidays, missed punch logs, unapproved leaves, and week off settings."""
    days_in_month = calendar.monthrange(year, month)[1]
    start_date = date(year, month, 1)
    end_date = date(year, month, days_in_month)

    app_cfg = await get_or_create_settings(db)
    weekoff_weekdays = parse_week_off_weekdays(getattr(app_cfg, "week_off_days", "5,6"))

    att_res = await db.execute(
        select(Attendance).where(
            and_(
                Attendance.employee_id == employee_id,
                Attendance.att_date >= start_date,
                Attendance.att_date <= end_date,
            )
        )
    )
    att_map: Dict[date, Attendance] = {a.att_date: a for a in att_res.scalars().all()}

    hol_res = await db.execute(
        select(Holiday).where(
            and_(Holiday.holiday_date >= start_date, Holiday.holiday_date <= end_date)
        )
    )
    hol_map: Dict[date, Holiday] = {h.holiday_date: h for h in hol_res.scalars().all()}

    mp_res = await db.execute(
        select(MissedPunchLog).where(
            and_(
                MissedPunchLog.employee_id == employee_id,
                MissedPunchLog.att_date >= start_date,
                MissedPunchLog.att_date <= end_date,
            )
        )
    )
    mp_map: Dict[date, MissedPunchLog] = {m.att_date: m for m in mp_res.scalars().all()}

    lr_res = await db.execute(
        select(LeaveRequest)
        .where(
            and_(
                LeaveRequest.employee_id == employee_id,
                LeaveRequest.from_date <= end_date,
                LeaveRequest.to_date >= start_date,
            )
        )
        .order_by(LeaveRequest.id.desc())
    )
    leave_req_map: Dict[date, LeaveRequest] = {}
    for lr in lr_res.scalars().all():
        d_cur = max(start_date, lr.from_date)
        d_end = min(end_date, lr.to_date)
        while d_cur <= d_end:
            if d_cur not in leave_req_map:
                leave_req_map[d_cur] = lr
            d_cur += timedelta(days=1)

    return {
        "days_in_month": days_in_month,
        "app_cfg": app_cfg,
        "weekoff_weekdays": weekoff_weekdays,
        "att_map": att_map,
        "hol_map": hol_map,
        "mp_map": mp_map,
        "leave_req_map": leave_req_map,
    }


async def compute_employee_monthly_report(
    db: AsyncSession,
    emp: User,
    year: int,
    month: int,
) -> dict:
    """
    Monthly Salary & Real Attendance Report:
      - target_productive comes from Admin Settings (`total_productive_hours`)
      - per_day_salary = monthly_salary / 30
      - per_hour_salary = per_day_salary / target_productive
      - Break deductions use REAL elapsed break seconds
      - OT buffer window (`ot_buffer_hours`) is unpaid; real OT is paid only after target + buffer
      - Week Off (Paid) & Holiday (Paid) add target_productive hours on arrival
      - Approved Paid Leave adds target_productive (full/half/short); Approved Unpaid Leave = Leave (Unpaid, 0h)
      - Unapproved / Rejected / Not-Informed absences on past working days = Absent (Unpaid, 0h)
    """
    ctx = await load_month_context(db, emp.employee_id, year, month)
    days_in_month = ctx["days_in_month"]
    today = date.today()

    monthly_salary = float(emp.salary or 0)
    target_productive = get_target_productive_hours(ctx["app_cfg"], emp)
    ot_buffer = get_ot_buffer_hours(ctx["app_cfg"])
    company_break = get_company_break_hours(ctx["app_cfg"])
    per_day_salary = monthly_salary / 30.0
    per_hour_salary = per_day_salary / target_productive if target_productive > 0 else 0.0

    total_productive = 0.0
    total_worked = 0.0
    total_deficit = 0.0
    total_ot = 0.0
    total_payable_hours = 0.0
    total_penalty_hours = 0.0
    paid_leave_days = 0.0
    unpaid_leave_days = 0.0
    absent_days = 0
    present_days = 0.0
    holiday_days = 0
    week_off_days = 0
    missed_punch_warnings_count = 0
    missed_punch_fixes_count = 0

    days_list: List[dict] = []

    for d in range(1, days_in_month + 1):
        cur = date(year, month, d)
        res = classify_day_status(
            cur=cur,
            today=today,
            emp=emp,
            att=ctx["att_map"].get(cur),
            hol=ctx["hol_map"].get(cur),
            mp_log=ctx["mp_map"].get(cur),
            leave_req=ctx["leave_req_map"].get(cur),
            weekoff_weekdays=ctx["weekoff_weekdays"],
            target_productive_override=target_productive,
            ot_buffer_override=ot_buffer,
            company_break_override=company_break,
            app_cfg=ctx["app_cfg"],
        )
        m = res["metrics"]
        days_list.append(res["day"])

        present_days += m["present_inc"]
        paid_leave_days += m["paid_leave_inc"]
        unpaid_leave_days += m["unpaid_leave_inc"]
        absent_days += m["absent_inc"]
        holiday_days += m["holiday_inc"]
        week_off_days += m["week_off_inc"]
        total_productive += m["productive_credit"]
        total_worked += m["worked"]
        total_ot += m["ot_hours"]
        total_deficit += m["deficit"]
        total_payable_hours += m["payable"]
        total_penalty_hours += m["penalty_hrs"]
        if m["warn_no"] > 0:
            missed_punch_warnings_count += 1
        if m["mp_fixed"]:
            missed_punch_fixes_count += 1

    total_salary = round(total_payable_hours * per_hour_salary)

    return {
        "user_id": emp.user_id,
        "employee_id": emp.employee_id,
        "user_name": emp.user_name,
        "designation": emp.designation,
        "month": f"{year:04d}-{month:02d}",
        "working_days": days_in_month,
        "monthly_salary": round(monthly_salary, 2),
        "per_day_salary": round(per_day_salary, 2),
        "per_hour_salary": round(per_hour_salary, 2),
        "target_productive_hours": round(target_productive, 2),
        "company_break_hours": round(company_break, 2),
        "ot_buffer_hours": round(ot_buffer, 2),
        "shift_hours": round(target_productive + company_break, 2),
        "present_days": round(present_days, 2),
        "paid_leave_days": round(paid_leave_days, 2),
        "unpaid_leave_days": round(unpaid_leave_days, 2),
        "absent_days": absent_days,
        "holiday_days": holiday_days,
        "week_off_days": week_off_days,
        "total_productive": round(total_productive, 2),
        "total_worked": round(total_worked, 2),
        "total_deficit": round(total_deficit, 2),
        "total_ot": round(total_ot, 2),
        "total_penalty_hours": round(total_penalty_hours, 2),
        "missed_punch_warnings_count": missed_punch_warnings_count,
        "missed_punch_fixes_count": missed_punch_fixes_count,
        "total_payable_hours": round(total_payable_hours, 2),
        "total_salary": total_salary,
        "days": days_list,
    }
