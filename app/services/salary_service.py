import calendar
from datetime import date
from typing import Dict, List
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import Attendance
from app.models.holiday import Holiday
from app.models.user import User


async def compute_employee_monthly_report(
    db: AsyncSession,
    emp: User,
    year: int,
    month: int,
) -> dict:
    """
    Replicates report.php / attendance-report.php with user-confirmed half-day rule:
      - per_hour_salary = monthly_salary / (calendar_days * 8)
      - Normal day payable = max(0, worked_hours + total_ot_hours)
      - Full paid leave payable = productive_time
      - Half paid leave payable = productive_time / 2  (report1.php confirmed rule)
      - Holiday (no punch row) payable = productive_time
      - Absent / LOP = 0
    """
    days_in_month = calendar.monthrange(year, month)[1]
    start_date = date(year, month, 1)
    end_date = date(year, month, days_in_month)

    monthly_salary = float(emp.salary or 0)
    target_productive = float(emp.productive_time or 8)
    per_hour_salary = monthly_salary / (days_in_month * 8.0) if days_in_month > 0 else 0.0

    att_res = await db.execute(
        select(Attendance).where(
            and_(
                Attendance.employee_id == emp.employee_id,
                Attendance.att_date >= start_date,
                Attendance.att_date <= end_date,
            )
        )
    )
    att_map: Dict[date, Attendance] = {a.att_date: a for a in att_res.scalars().all()}

    hol_res = await db.execute(
        select(Holiday).where(
            and_(
                Holiday.holiday_date >= start_date,
                Holiday.holiday_date <= end_date,
            )
        )
    )
    hol_map: Dict[date, Holiday] = {h.holiday_date: h for h in hol_res.scalars().all()}

    total_productive = 0.0
    total_worked = 0.0
    total_deficit = 0.0
    total_ot = 0.0
    total_payable_hours = 0.0
    paid_leave_days = 0.0
    absent_days = 0
    present_days = 0
    holiday_days = 0

    days_list: List[dict] = []

    for d in range(1, days_in_month + 1):
        cur = date(year, month, d)
        att = att_map.get(cur)
        hol = hol_map.get(cur)

        if att:
            breaks_min = (att.lunch_minutes or 0) + (att.power1_minutes or 0) + (att.power2_minutes or 0)
            worked = float(att.worked_hours or 0)
            ot_hours = float(att.total_ot_hours or 0)
            is_paid_leave = bool(att.is_paid_leave)
            is_absent = bool(att.is_absent)

            if is_paid_leave:
                dur = (att.leave_duration or "full").lower()
                if dur == "half":
                    payable = target_productive / 2.0
                    paid_leave_days += 0.5
                else:
                    payable = target_productive
                    paid_leave_days += 1.0
                deficit = 0.0
            elif is_absent:
                payable = 0.0
                deficit = target_productive
                absent_days += 1
            else:
                payable = max(0.0, worked + ot_hours)
                deficit = max(0.0, target_productive - worked) if att.in_time else 0.0
                if att.in_time:
                    present_days += 1

            total_worked += worked
            total_ot += ot_hours
            total_deficit += deficit
            total_productive += target_productive if (att.in_time or is_paid_leave) else 0.0
            total_payable_hours += payable

            days_list.append(
                {
                    "date": cur.isoformat(),
                    "day_name": cur.strftime("%a"),
                    "in_time": att.in_time.strftime("%H:%M:%S") if att.in_time else None,
                    "out_time": att.out_time.strftime("%H:%M:%S") if att.out_time else None,
                    "breaks_minutes": breaks_min,
                    "worked": round(worked, 2),
                    "deficit": round(deficit, 2),
                    "ot_hours": round(ot_hours, 2),
                    "payable_hours": round(payable, 2),
                    "is_paid_leave": is_paid_leave,
                    "leave_duration": att.leave_duration,
                    "is_holiday": bool(hol),
                    "holiday_title": hol.title if hol else None,
                    "is_absent": is_absent,
                    "in_location": att.in_location,
                    "out_location": att.out_location,
                }
            )
        elif hol:
            # Unworked company holiday -> credit full productive_time
            holiday_days += 1
            payable = target_productive
            total_payable_hours += payable
            total_productive += target_productive
            days_list.append(
                {
                    "date": cur.isoformat(),
                    "day_name": cur.strftime("%a"),
                    "in_time": None,
                    "out_time": None,
                    "breaks_minutes": 0,
                    "worked": 0.0,
                    "deficit": 0.0,
                    "ot_hours": 0.0,
                    "payable_hours": round(payable, 2),
                    "is_paid_leave": False,
                    "leave_duration": None,
                    "is_holiday": True,
                    "holiday_title": hol.title,
                    "is_absent": False,
                }
            )
        else:
            days_list.append(
                {
                    "date": cur.isoformat(),
                    "day_name": cur.strftime("%a"),
                    "in_time": None,
                    "out_time": None,
                    "breaks_minutes": 0,
                    "worked": 0.0,
                    "deficit": 0.0,
                    "ot_hours": 0.0,
                    "payable_hours": 0.0,
                    "is_paid_leave": False,
                    "leave_duration": None,
                    "is_holiday": False,
                    "holiday_title": None,
                    "is_absent": False,
                }
            )

    total_salary = round(total_payable_hours * per_hour_salary)

    return {
        "user_id": emp.user_id,
        "employee_id": emp.employee_id,
        "user_name": emp.user_name,
        "designation": emp.designation,
        "month": f"{year:04d}-{month:02d}",
        "working_days": days_in_month,
        "monthly_salary": round(monthly_salary, 2),
        "per_hour_salary": round(per_hour_salary, 2),
        "target_productive_hours": round(target_productive, 2),
        "present_days": present_days,
        "paid_leave_days": paid_leave_days,
        "absent_days": absent_days,
        "holiday_days": holiday_days,
        "total_productive": round(total_productive, 2),
        "total_worked": round(total_worked, 2),
        "total_deficit": round(total_deficit, 2),
        "total_ot": round(total_ot, 2),
        "total_payable_hours": round(total_payable_hours, 2),
        "total_salary": total_salary,
        "days": days_list,
    }
