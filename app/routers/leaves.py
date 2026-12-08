from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Dict, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import (
    get_current_user,
    require_hr_feature,
    require_role,
    user_has_hr_feature,
)
from app.models.attendance import Attendance
from app.models.holiday import Holiday
from app.models.leave_message import LeaveMessage
from app.models.leave_request import LeaveRequest
from app.models.user import User, UserRole
from app.schemas.leave import (
    IssuePaidLeaveRequest,
    LeaveMessageOut,
    LeaveRequestCreate,
    LeaveRequestOut,
    TakePaidLeaveRequest,
)
from app.services.attendance_service import compute_attendance_hours
from app.services.audit_service import log_activity
from app.services.email_service import queue_email
from app.services.file_service import save_upload_file
from app.services.notification_service import create_notification, notify_admins_and_permitted_hr
from app.services.settings_service import (
    get_company_break_hours,
    get_hr_permissions,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_short_leave_rules,
    get_target_productive_hours,
    parse_week_off_weekdays,
)

router = APIRouter(prefix="/leaves", tags=["Leaves"])


class LeaveActionRequest(BaseModel):
    action: str  # "approved" or "rejected"


class LeaveRejectRequest(BaseModel):
    reason: Optional[str] = None


async def _get_off_reasons(db: AsyncSession, start_d: date, end_d: date) -> Dict[date, str]:
    """Map dates in [start_d..end_d] that are Holidays or Week Offs to a human reason."""
    app_cfg = await get_or_create_settings(db)
    weekoff_weekdays = parse_week_off_weekdays(getattr(app_cfg, "week_off_days", "5,6"))
    hol_res = await db.execute(
        select(Holiday).where(
            and_(Holiday.holiday_date >= start_d, Holiday.holiday_date <= end_d)
        )
    )
    reasons: Dict[date, str] = {}
    for h in hol_res.scalars().all():
        reasons[h.holiday_date] = f"Holiday: {h.title}"
    cur = start_d
    while cur <= end_d:
        if cur not in reasons and cur.weekday() in weekoff_weekdays:
            reasons[cur] = f"Week Off ({cur.strftime('%A')})"
        cur += timedelta(days=1)
    return reasons


async def _get_off_dates(db: AsyncSession, start_d: date, end_d: date) -> set[date]:
    return set((await _get_off_reasons(db, start_d, end_d)).keys())


async def _build_leave_split_plan(
    db: AsyncSession,
    *,
    from_date: date,
    to_date: date,
    leave_type: str,
    is_paid: int,
    short_hours: float,
    emp: User,
) -> dict:
    """
    Compute exact working dates (excluding Sat/Sun/Week Offs & Holidays)
    and auto-split Paid Balance vs Unpaid days cleanly.
    """
    off_reasons = await _get_off_reasons(db, from_date, to_date)
    app_cfg = await get_or_create_settings(db)
    ltype = (leave_type or "full").lower().strip()
    target_prod = get_target_productive_hours(app_cfg, emp)
    balance = Decimal(str(emp.paid_leave_balance or 0))
    remaining = balance if is_paid else Decimal("0.00")

    if ltype == "half":
        per_day_cost = Decimal("0.50")
    elif ltype == "short":
        s_hrs = Decimal(str(short_hours or 0.0))
        per_day_cost = (s_hrs / Decimal(str(target_prod))).quantize(Decimal("0.01")) if s_hrs > 0 else Decimal("0.00")
    else:
        per_day_cost = Decimal("1.00")

    excluded_off_dates = []
    day_plan = []
    paid_days_used = Decimal("0.00")
    unpaid_days_count = Decimal("0.00")

    cur = from_date
    while cur <= to_date:
        if cur in off_reasons:
            excluded_off_dates.append({"date": cur.isoformat(), "reason": off_reasons[cur]})
            cur += timedelta(days=1)
            continue

        if not is_paid:
            day_is_paid = 0
            day_dur = ltype
            paid_frac = Decimal("0.00")
            unpaid_frac = Decimal("0.50") if ltype == "half" else (per_day_cost if ltype == "short" else Decimal("1.00"))
        elif ltype == "full":
            if remaining >= Decimal("1.00"):
                day_is_paid = 1
                day_dur = "full"
                paid_frac = Decimal("1.00")
                unpaid_frac = Decimal("0.00")
                remaining -= Decimal("1.00")
            elif remaining >= Decimal("0.50"):
                # Remaining 0.5 paid balance covers Half Day Paid + Half Unpaid
                day_is_paid = 1
                day_dur = "half"
                paid_frac = Decimal("0.50")
                unpaid_frac = Decimal("0.50")
                remaining -= Decimal("0.50")
            else:
                day_is_paid = 0
                day_dur = "full"
                paid_frac = Decimal("0.00")
                unpaid_frac = Decimal("1.00")
        elif ltype == "half":
            if remaining >= Decimal("0.50"):
                day_is_paid = 1
                day_dur = "half"
                paid_frac = Decimal("0.50")
                unpaid_frac = Decimal("0.00")
                remaining -= Decimal("0.50")
            else:
                day_is_paid = 0
                day_dur = "half"
                paid_frac = Decimal("0.00")
                unpaid_frac = Decimal("0.50")
        else:  # short
            if per_day_cost > 0 and remaining >= per_day_cost:
                day_is_paid = 1
                day_dur = "short"
                paid_frac = per_day_cost
                unpaid_frac = Decimal("0.00")
                remaining -= per_day_cost
            else:
                day_is_paid = 0
                day_dur = "short"
                paid_frac = Decimal("0.00")
                unpaid_frac = per_day_cost

        paid_days_used += paid_frac
        unpaid_days_count += unpaid_frac
        day_plan.append(
            {
                "date": cur,
                "date_str": cur.isoformat(),
                "is_paid_leave": day_is_paid,
                "leave_duration": day_dur,
                "pay_mode": "paid" if (day_is_paid and unpaid_frac == 0) else ("partial_paid" if day_is_paid else "unpaid"),
                "paid_fraction": float(paid_frac),
                "unpaid_fraction": float(unpaid_frac),
            }
        )
        cur += timedelta(days=1)

    can_submit = len(day_plan) > 0
    error = (
        None
        if can_submit
        else "Cannot apply for leave on Saturday, Sunday (Week Off) or Company Holiday. Please pick a working day."
    )
    return {
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "total_calendar_days": (to_date - from_date).days + 1,
        "working_days_count": len(day_plan),
        "working_dates": [d["date_str"] for d in day_plan],
        "excluded_off_dates": excluded_off_dates,
        "paid_leave_balance": float(balance),
        "paid_days_used": float(paid_days_used),
        "unpaid_days_count": float(unpaid_days_count),
        "remaining_balance_after": float(max(Decimal("0.00"), remaining)),
        "day_plan": day_plan,
        "can_submit": can_submit,
        "error": error,
    }


def _hhmm_to_minutes(hhmm: str) -> int:
    parts = [int(x) for x in hhmm.strip().split(":")[:2]]
    return parts[0] * 60 + parts[1]


def _minutes_to_hhmm(mins: int) -> str:
    mins = max(0, min(24 * 60 - 1, mins))
    h, m = divmod(mins, 60)
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12:02d}:{m:02d} {suffix}"


def _validate_short_leave(
    start_str: Optional[str],
    end_str: Optional[str],
    fallback_hours: Optional[float],
    app_cfg,
) -> tuple[float, Optional[str]]:
    """
    Validate Short Leave timing and duration dynamically from Admin Office Settings:
    - Max duration per day (`short_leave_max_hours`, default 2.0h)
    - Allowed inside first N hours of shift (`short_leave_first_window_hours`),
      last N hours of shift (`short_leave_last_window_hours`), and optionally mid-shift (`short_leave_allow_mid_shift`).
    """
    rules = get_short_leave_rules(app_cfg)
    max_h = rules["short_leave_max_hours"]
    first_h = rules["short_leave_first_window_hours"]
    last_h = rules["short_leave_last_window_hours"]
    allow_mid = rules["short_leave_allow_mid_shift"]

    shift_in_m = _hhmm_to_minutes(getattr(app_cfg, "check_in_time", None) or "09:30")
    shift_out_m = _hhmm_to_minutes(getattr(app_cfg, "check_out_time", None) or "18:30")
    first_end_m = shift_in_m + int(round(first_h * 60))
    last_start_m = shift_out_m - int(round(last_h * 60))

    if start_str and end_str:
        try:
            s_m = _hhmm_to_minutes(start_str)
            e_m = _hhmm_to_minutes(end_str)
        except Exception:
            return 0.0, "Invalid short leave time format (expected HH:MM)"
        if e_m <= s_m:
            return 0.0, "Short leave end time must be after start time"
        hrs = round((e_m - s_m) / 60.0, 2)
        if hrs > max_h:
            return 0.0, f"Short leave cannot exceed {max_h:g} hour(s) per Admin policy."
        if s_m < shift_in_m or e_m > shift_out_m:
            return (
                0.0,
                f"Short leave must fall within shift hours ({_minutes_to_hhmm(shift_in_m)} - {_minutes_to_hhmm(shift_out_m)}).",
            )
        if not allow_mid:
            in_first = first_h > 0 and (s_m >= shift_in_m) and (e_m <= first_end_m)
            in_last = last_h > 0 and (s_m >= last_start_m) and (e_m <= shift_out_m)
            if not in_first and not in_last:
                parts = []
                if first_h > 0:
                    parts.append(f"first {first_h:g}h ({_minutes_to_hhmm(shift_in_m)} - {_minutes_to_hhmm(first_end_m)})")
                if last_h > 0:
                    parts.append(f"last {last_h:g}h ({_minutes_to_hhmm(last_start_m)} - {_minutes_to_hhmm(shift_out_m)})")
                if not parts:
                    return 0.0, "Short leave windows are currently disabled by Admin."
                return (
                    0.0,
                    f"Short leave (max {max_h:g}h) is only allowed within the {' or '.join(parts)} of the shift.",
                )
        return hrs, None

    if fallback_hours and fallback_hours > 0:
        hrs = round(float(fallback_hours), 2)
        if hrs > max_h:
            return 0.0, f"Short leave cannot exceed {max_h:g} hours."
        return hrs, None

    return 0.0, "Short leave requires start and end time (or duration)"


async def _check_short_leave_monthly_limit(
    db: AsyncSession,
    employee_id: str,
    target_date: date,
    app_cfg,
) -> Optional[str]:
    """Return an error string if the employee reached `short_leave_monthly_limit` for that month."""
    rules = get_short_leave_rules(app_cfg)
    limit = int(rules.get("short_leave_monthly_limit", 0) or 0)
    if limit <= 0:
        return None
    m_start = date(target_date.year, target_date.month, 1)
    if target_date.month == 12:
        next_m = date(target_date.year + 1, 1, 1)
    else:
        next_m = date(target_date.year, target_date.month + 1, 1)
    cnt_res = await db.execute(
        select(func.count(LeaveRequest.id)).where(
            and_(
                LeaveRequest.employee_id == employee_id,
                LeaveRequest.leave_type == "short",
                LeaveRequest.status.in_(["pending", "in_discussion", "approved"]),
                LeaveRequest.from_date >= m_start,
                LeaveRequest.from_date < next_m,
            )
        )
    )
    used = int(cnt_res.scalar() or 0)
    if used >= limit:
        return f"Monthly Short Leave limit reached ({used}/{limit} used in {target_date.strftime('%Y-%m')})."
    return None


def _compute_short_hours(
    start_str: Optional[str],
    end_str: Optional[str],
    fallback_hours: Optional[float] = None,
    app_cfg=None,
) -> float:
    if app_cfg is not None:
        hrs, err = _validate_short_leave(start_str, end_str, fallback_hours, app_cfg)
        if err:
            raise HTTPException(status_code=400, detail=err)
        return hrs
    if start_str and end_str:
        try:
            s_parts = [int(x) for x in start_str.strip().split(":")[:2]]
            e_parts = [int(x) for x in end_str.strip().split(":")[:2]]
            s_dt = datetime(2000, 1, 1, s_parts[0], s_parts[1])
            e_dt = datetime(2000, 1, 1, e_parts[0], e_parts[1])
            if e_dt <= s_dt:
                raise HTTPException(status_code=400, detail="Short leave end time must be after start time")
            return round((e_dt - s_dt).total_seconds() / 3600.0, 2)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid short leave time format (expected HH:MM)")
    if fallback_hours and fallback_hours > 0:
        return round(float(fallback_hours), 2)
    raise HTTPException(status_code=400, detail="Short leave requires start and end time (or duration)")


@router.get("/preview")
async def preview_leave_plan(
    from_date: date = Query(...),
    to_date: date = Query(...),
    leave_type: str = Query(default="full"),
    is_paid: int = Query(default=1),
    short_hours: float = Query(default=0.0),
    short_start_time: Optional[str] = Query(default=None),
    short_end_time: Optional[str] = Query(default=None),
    employee_id: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Live preview showing skipped Sat/Sun/Holidays and automatic Paid + Unpaid leave split."""
    if to_date < from_date:
        raise HTTPException(status_code=400, detail="to_date cannot be earlier than from_date")

    target_emp = current_user
    if employee_id and employee_id != current_user.employee_id:
        if not await user_has_hr_feature(db, current_user, "manage_leaves"):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        emp_res = await db.execute(select(User).where(User.employee_id == employee_id))
        found = emp_res.scalar_one_or_none()
        if not found:
            raise HTTPException(status_code=404, detail="Employee not found")
        target_emp = found

    ltype = (leave_type or "full").lower().strip()
    short_err: Optional[str] = None
    eff_short_hrs = short_hours
    if ltype == "short":
        app_cfg = await get_or_create_settings(db)
        rules = get_short_leave_rules(app_cfg)
        if short_start_time and short_end_time:
            eff_short_hrs, short_err = _validate_short_leave(
                short_start_time, short_end_time, short_hours, app_cfg
            )
        elif short_hours > rules["short_leave_max_hours"]:
            short_err = f"Short leave cannot exceed {rules['short_leave_max_hours']:g} hours."
        if not short_err:
            short_err = await _check_short_leave_monthly_limit(
                db, target_emp.employee_id, from_date, app_cfg
            )

    plan = await _build_leave_split_plan(
        db,
        from_date=from_date,
        to_date=to_date,
        leave_type=leave_type,
        is_paid=is_paid,
        short_hours=eff_short_hrs,
        emp=target_emp,
    )
    if short_err:
        plan["can_submit"] = False
        plan["error"] = short_err
    return {
        **plan,
        "day_plan": [
            {k: v for k, v in d.items() if k != "date"} for d in plan["day_plan"]
        ],
    }


@router.post("/upload-attachment")
async def upload_leave_attachment(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """Upload proof image or document for a leave request or leave message."""
    if not file or not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    rel_path = await save_upload_file(file, "leaves")
    return {"url": f"/uploads/{rel_path}", "filename": file.filename}


@router.post("/request", response_model=LeaveRequestOut, status_code=201)
@router.post("/apply", response_model=LeaveRequestOut, status_code=201)
async def submit_leave_request(
    payload: LeaveRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if payload.to_date < payload.from_date:
        raise HTTPException(status_code=400, detail="to_date cannot be earlier than from_date")

    ltype = (payload.leave_type or "full").lower().strip()
    if ltype not in ("full", "half", "short"):
        raise HTTPException(status_code=400, detail="Invalid leave_type (must be full, half, or short)")

    off_reasons = await _get_off_reasons(db, payload.from_date, payload.to_date)
    total_span = (payload.to_date - payload.from_date).days + 1
    if len(off_reasons) >= total_span:
        sample = next(iter(off_reasons.values()))
        raise HTTPException(
            status_code=400,
            detail=f"Cannot apply for leave on {sample} (Week Off / Company Holiday). Please select a working day.",
        )

    if ltype == "full":
        punched_res = await db.execute(
            select(Attendance).where(
                and_(
                    Attendance.employee_id == current_user.employee_id,
                    Attendance.att_date >= payload.from_date,
                    Attendance.att_date <= payload.to_date,
                    Attendance.in_time.is_not(None),
                )
            )
        )
        punched_att = punched_res.scalars().first()
        if punched_att:
            raise HTTPException(
                status_code=400,
                detail=f"You have already Marked IN on {punched_att.att_date}. Full-day leave is not allowed; apply for Half Day or Short Leave instead.",
            )

    half_slot = None
    short_start = None
    short_end = None
    short_hrs = 0.0

    if ltype == "half":
        slot = (payload.half_slot or "first_half").lower().strip()
        if slot not in ("first_half", "second_half"):
            raise HTTPException(status_code=400, detail="Half-day leave requires half_slot ('first_half' or 'second_half')")
        if slot == "first_half":
            punched_half_res = await db.execute(
                select(Attendance).where(
                    and_(
                        Attendance.employee_id == current_user.employee_id,
                        Attendance.att_date >= payload.from_date,
                        Attendance.att_date <= payload.to_date,
                        Attendance.in_time.is_not(None),
                    )
                )
            )
            punched_half_att = punched_half_res.scalars().first()
            if punched_half_att and punched_half_att.in_time:
                app_cfg_half = await get_or_create_settings(db)
                sec_start_str = (
                    getattr(current_user, "half_second_start_time", None)
                    or getattr(app_cfg_half, "half_second_start_time", None)
                    or "14:00"
                )
                sec_start_m = _hhmm_to_minutes(sec_start_str) or (14 * 60)
                in_m = punched_half_att.in_time.hour * 60 + punched_half_att.in_time.minute
                if in_m < sec_start_m:
                    in_fmt = punched_half_att.in_time.strftime("%I:%M %p").lstrip("0")
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"You already checked in at {in_fmt} on {punched_half_att.att_date}. "
                            "1st Half Leave is not allowed after morning check-in; apply for 2nd Half Leave or Short Leave instead."
                        ),
                    )
        half_slot = slot
    elif ltype == "short":
        short_start = (payload.short_start_time or "").strip() or None
        short_end = (payload.short_end_time or "").strip() or None
        app_cfg = await get_or_create_settings(db)
        short_hrs = _compute_short_hours(short_start, short_end, payload.short_hours, app_cfg=app_cfg)
        limit_err = await _check_short_leave_monthly_limit(
            db, current_user.employee_id, payload.from_date, app_cfg
        )
        if limit_err:
            raise HTTPException(status_code=400, detail=limit_err)

    if payload.is_paid and float(current_user.paid_leave_balance or 0) <= 0:
        raise HTTPException(
            status_code=400,
            detail="You have 0 Paid Leave balance. Please apply as Unpaid Leave instead.",
        )

    dup_res = await db.execute(
        select(LeaveRequest).where(
            and_(
                LeaveRequest.employee_id == current_user.employee_id,
                LeaveRequest.from_date == payload.from_date,
                LeaveRequest.to_date == payload.to_date,
                LeaveRequest.leave_type == ltype,
                LeaveRequest.half_slot == half_slot,
                LeaveRequest.status == "pending",
            )
        )
    )
    if dup_res.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="A pending leave request for these exact dates and type is already submitted.",
        )

    lr = LeaveRequest(
        employee_id=current_user.employee_id,
        from_date=payload.from_date,
        to_date=payload.to_date,
        reason=payload.reason.strip(),
        status="pending",
        leave_type=ltype,
        is_paid=payload.is_paid,
        half_slot=half_slot,
        short_start_time=short_start,
        short_end_time=short_end,
        short_hours=short_hrs,
        attachment_url=payload.attachment_url,
    )
    db.add(lr)
    await db.flush()

    detail_str = ltype.upper()
    if ltype == "half" and half_slot:
        detail_str = f"Half Day ({'1st Half' if half_slot == 'first_half' else '2nd Half'})"
    elif ltype == "short" and short_start and short_end:
        detail_str = f"Short Leave ({short_start} - {short_end}, {short_hrs}h)"

    # Notify Master Admin (always) and HR users ONLY if granted manage_leaves
    app_cfg_perm = await get_or_create_settings(db)
    hr_perms = get_hr_permissions(app_cfg_perm, role=2)
    hr_res = await db.execute(
        select(User).where(User.user_type.in_([UserRole.MASTER_ADMIN, UserRole.HR]), User.user_status == 1)
    )
    for recipient in hr_res.scalars().all():
        if int(recipient.user_type) == UserRole.HR and not hr_perms.get("manage_leaves", False):
            continue
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=recipient.employee_id,
            notif_type="leave_request",
            title="New Leave Request",
            message=f"{current_user.user_name} requested {detail_str} ({payload.from_date} to {payload.to_date})",
            reference_id=lr.id,
        )
        queue_email(
            recipient.user_email,
            f"New Leave Request from {current_user.user_name}",
            f"<p><strong>{current_user.user_name}</strong> requested {detail_str} from {payload.from_date} to {payload.to_date}.</p><p>Reason: {lr.reason}</p>",
        )

    await db.commit()
    await db.refresh(lr)
    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = current_user.user_name
    out.message_count = 0
    return out


@router.get("")
@router.get("/all")
async def list_leaves(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    scope: str = Query(default="all"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(LeaveRequest, User.user_name).join(
        User, User.employee_id == LeaveRequest.employee_id
    )
    is_hr_admin = await user_has_hr_feature(db, current_user, "manage_leaves")
    if scope == "my" or not is_hr_admin:
        stmt = stmt.where(LeaveRequest.employee_id == current_user.employee_id)
    if status_filter:
        stmt = stmt.where(LeaveRequest.status == status_filter)
    stmt = stmt.order_by(LeaveRequest.id.desc())

    res = await db.execute(stmt)
    rows = res.all()

    # Fetch message counts in a single grouped query
    msg_counts: Dict[int, int] = {}
    if rows:
        leave_ids = [lr.id for lr, _ in rows]
        mc_res = await db.execute(
            select(LeaveMessage.leave_id, func.count(LeaveMessage.id))
            .where(LeaveMessage.leave_id.in_(leave_ids))
            .group_by(LeaveMessage.leave_id)
        )
        msg_counts = {lid: cnt for lid, cnt in mc_res.all()}

    items = []
    for lr, emp_name in rows:
        out = LeaveRequestOut.model_validate(lr)
        out.employee_name = emp_name
        out.message_count = msg_counts.get(lr.id, 0)
        items.append(out)
    return items


@router.get("/my")
async def my_leaves(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await list_leaves(status_filter=status_filter, scope="my", db=db, current_user=current_user)


@router.post("/{leave_id}/action", response_model=LeaveRequestOut)
async def handle_leave_action(
    leave_id: int,
    payload: LeaveActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_leaves")),
):
    act = payload.action.lower()
    if act in ("approved", "approve"):
        return await approve_leave(leave_id=leave_id, db=db, current_user=current_user)
    elif act in ("rejected", "reject"):
        return await reject_leave(leave_id=leave_id, db=db, current_user=current_user)
    raise HTTPException(status_code=400, detail="Invalid action, must be 'approved' or 'rejected'")


@router.get("/{leave_id}", response_model=LeaveRequestOut)
async def get_leave(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(LeaveRequest, User.user_name)
        .join(User, User.employee_id == LeaveRequest.employee_id)
        .where(LeaveRequest.id == leave_id)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="Leave request not found")
    lr, emp_name = row

    if lr.employee_id != current_user.employee_id and not await user_has_hr_feature(db, current_user, "manage_leaves"):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    mc_res = await db.execute(
        select(func.count(LeaveMessage.id)).where(LeaveMessage.leave_id == leave_id)
    )
    msg_cnt = mc_res.scalar() or 0

    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = emp_name
    out.message_count = msg_cnt
    return out


@router.post("/{leave_id}/approve", response_model=LeaveRequestOut)
async def approve_leave(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_leaves")),
):
    res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if lr.status == "approved":
        raise HTTPException(status_code=400, detail="Leave request is already approved")
    if lr.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cancelled leave cannot be approved")
    if lr.status == "rejected":
        raise HTTPException(status_code=400, detail="Rejected leave cannot be approved")

    emp_res = await db.execute(select(User).where(User.employee_id == lr.employee_id))
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    ltype = (lr.leave_type or "full").lower()
    if ltype == "full":
        punched_res = await db.execute(
            select(Attendance).where(
                and_(
                    Attendance.employee_id == lr.employee_id,
                    Attendance.att_date >= lr.from_date,
                    Attendance.att_date <= lr.to_date,
                    Attendance.in_time.is_not(None),
                )
            )
        )
        punched_att = punched_res.scalars().first()
        if punched_att:
            raise HTTPException(
                status_code=400,
                detail=f"Employee already Marked IN on {punched_att.att_date}. Full-day leave cannot be approved for a punched-in day.",
            )

    plan = await _build_leave_split_plan(
        db,
        from_date=lr.from_date,
        to_date=lr.to_date,
        leave_type=ltype,
        is_paid=int(lr.is_paid or 0),
        short_hours=float(lr.short_hours or 0.0),
        emp=emp,
    )
    if not plan["can_submit"]:
        raise HTTPException(
            status_code=400,
            detail="Selected date(s) fall strictly on Holidays / Week Offs and do not require leave approval.",
        )

    app_cfg = await get_or_create_settings(db)
    target_prod = get_target_productive_hours(app_cfg, emp)
    ot_buf = get_ot_buffer_hours(app_cfg)
    company_brk = get_company_break_hours(app_cfg)

    # Deduct actual Paid Leave days used (leaving Remaining Paid Balance clean, >= 0.00)
    if lr.is_paid and plan["paid_days_used"] > 0:
        emp.paid_leave_balance = max(
            Decimal("0.00"),
            Decimal(str(emp.paid_leave_balance)) - Decimal(str(plan["paid_days_used"])),
        )

    # Mark each WORKING day in attendance according to exact Paid vs Unpaid plan (never overwrite Sat/Sun/Holidays)
    for item in plan["day_plan"]:
        cur_date = item["date"]
        day_is_paid = item["is_paid_leave"]
        day_dur = item["leave_duration"]

        att_res = await db.execute(
            select(Attendance).where(
                Attendance.employee_id == lr.employee_id,
                Attendance.att_date == cur_date,
            )
        )
        att = att_res.scalar_one_or_none()
        if not att:
            att = Attendance(employee_id=lr.employee_id, att_date=cur_date)
            db.add(att)

        att.leave_status = "approved"
        att.is_paid_leave = day_is_paid
        att.leave_duration = day_dur
        att.leave_type = "paid" if day_is_paid else "unpaid"
        if day_dur == "half" and ltype == "full" and day_is_paid:
            att.leave_reason = f"{lr.reason} (0.5 Paid + 0.5 Unpaid)"[:255]
        else:
            att.leave_reason = lr.reason[:255]
        att.is_absent = 0

        if day_dur == "half":
            att.half_slot = lr.half_slot or "first_half"
            att.short_start_time = None
            att.short_end_time = None
            att.short_leave_hours = 0.0
            if att.in_time and att.out_time:
                compute_attendance_hours(
                    att,
                    att.out_time,
                    target_prod,
                    ot_buffer_hours=ot_buf,
                    company_break_hours=company_brk,
                    app_cfg=app_cfg,
                    emp=emp,
                )
        elif day_dur == "short":
            att.half_slot = None
            att.short_start_time = lr.short_start_time
            att.short_end_time = lr.short_end_time
            att.short_leave_hours = float(lr.short_hours or 0.0)
            if att.in_time and att.out_time:
                compute_attendance_hours(
                    att,
                    att.out_time,
                    target_prod,
                    ot_buffer_hours=ot_buf,
                    company_break_hours=company_brk,
                    app_cfg=app_cfg,
                    emp=emp,
                )
        else:
            att.half_slot = None
            att.short_start_time = None
            att.short_end_time = None
            att.short_leave_hours = 0.0
            if not att.in_time:
                att.worked_hours = 0.0
                att.productive_hours = 0.0

    lr.status = "approved"
    lr.hr_employee_id = current_user.employee_id
    lr.processed_at = datetime.now()

    split_note = ""
    if plan["working_days_count"] > 1 or plan["excluded_off_dates"]:
        split_note = f" ({plan['working_days_count']} working days: {plan['paid_days_used']:g}d Paid, {plan['unpaid_days_count']:g}d Unpaid"
        if plan["excluded_off_dates"]:
            split_note += f", {len(plan['excluded_off_dates'])} Week Off/Holiday skipped"
        split_note += ")"

    await create_notification(
        db,
        from_employee_id=current_user.employee_id,
        to_employee_id=lr.employee_id,
        notif_type="leave_approved",
        title="Leave Approved",
        message=f"Your {ltype} leave ({lr.from_date} to {lr.to_date}) has been approved{split_note}.",
        reference_id=lr.id,
    )
    if int(current_user.user_type) != UserRole.MASTER_ADMIN:
        await notify_admins_and_permitted_hr(
            db,
            from_employee_id=current_user.employee_id,
            notif_type="leave_approved",
            title="Leave Approved by HR",
            message=f"{current_user.user_name} approved {emp.user_name}'s {ltype} leave ({lr.from_date} to {lr.to_date}).",
            reference_id=lr.id,
            hr_permission_key="manage_leaves",
        )
    queue_email(
        emp.user_email,
        "Your Leave Request Was Approved",
        f"<p>Hi {emp.user_name},</p><p>Your {ltype} leave request from <strong>{lr.from_date}</strong> to <strong>{lr.to_date}</strong> has been approved.</p>",
    )

    await log_activity(
        db,
        current_user,
        "Leaves",
        f"Approved {emp.user_name}'s {ltype} leave ({lr.from_date} to {lr.to_date}).",
    )
    await db.commit()
    await db.refresh(lr)
    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = emp.user_name
    return out


@router.post("/{leave_id}/reject", response_model=LeaveRequestOut)
async def reject_leave(
    leave_id: int,
    payload: Optional[LeaveRejectRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_leaves")),
):
    res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if lr.status == "approved":
        raise HTTPException(status_code=400, detail="Approved leave cannot be rejected")
    if lr.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cancelled leave cannot be rejected")

    lr.status = "rejected"
    lr.hr_employee_id = current_user.employee_id
    lr.processed_at = datetime.now()

    if payload and payload.reason and payload.reason.strip():
        msg = LeaveMessage(
            leave_id=lr.id,
            sender_employee_id=current_user.employee_id,
            sender_role=current_user.user_type,
            message=f"[Decision Note]: {payload.reason.strip()}",
        )
        db.add(msg)

    # Sync rejected full-day past/today working days without punch -> auto Absent
    today = date.today()
    off_dates = await _get_off_dates(db, lr.from_date, lr.to_date)
    cur_date = lr.from_date
    while cur_date <= lr.to_date:
        if cur_date in off_dates:
            cur_date += timedelta(days=1)
            continue
        att_res = await db.execute(
            select(Attendance).where(
                Attendance.employee_id == lr.employee_id,
                Attendance.att_date == cur_date,
            )
        )
        att = att_res.scalar_one_or_none()
        if not att:
            att = Attendance(employee_id=lr.employee_id, att_date=cur_date)
            db.add(att)
        att.leave_status = "rejected"
        att.leave_duration = lr.leave_type or "full"
        att.is_paid_leave = 0
        att.leave_type = "rejected"
        att.leave_reason = f"Not Approved: {lr.reason}"[:255]
        if (lr.leave_type or "full").lower() == "full" and cur_date <= today and not att.in_time:
            att.is_absent = 1
        cur_date += timedelta(days=1)

    await create_notification(
        db,
        from_employee_id=current_user.employee_id,
        to_employee_id=lr.employee_id,
        notif_type="leave_rejected",
        title="Leave Rejected",
        message=f"Your leave ({lr.from_date} to {lr.to_date}) was rejected.",
        reference_id=lr.id,
    )
    if int(current_user.user_type) != UserRole.MASTER_ADMIN:
        await notify_admins_and_permitted_hr(
            db,
            from_employee_id=current_user.employee_id,
            notif_type="leave_rejected",
            title="Leave Rejected by HR",
            message=f"{current_user.user_name} rejected leave #{lr.id} ({lr.from_date} to {lr.to_date}).",
            reference_id=lr.id,
            hr_permission_key="manage_leaves",
        )

    emp_res = await db.execute(select(User).where(User.employee_id == lr.employee_id))
    emp = emp_res.scalar_one_or_none()
    if emp and emp.user_email:
        note_html = f"<p><strong>Note:</strong> {payload.reason.strip()}</p>" if payload and payload.reason and payload.reason.strip() else ""
        queue_email(
            emp.user_email,
            "Your Leave Request Was Rejected",
            f"<p>Hi {emp.user_name},</p><p>Your leave request from <strong>{lr.from_date}</strong> to <strong>{lr.to_date}</strong> was rejected.</p>{note_html}",
        )

    await log_activity(
        db,
        current_user,
        "Leaves",
        f"Rejected leave #{lr.id} ({lr.from_date} to {lr.to_date}).",
    )
    await db.commit()
    await db.refresh(lr)

    emp_res = await db.execute(select(User.user_name).where(User.employee_id == lr.employee_id))
    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = emp_res.scalar_one_or_none()
    return out


@router.post("/{leave_id}/cancel", response_model=LeaveRequestOut)
async def cancel_leave(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")

    is_hr_admin = await user_has_hr_feature(db, current_user, "manage_leaves")
    if not is_hr_admin and lr.employee_id != current_user.employee_id:
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    # Strict rule: Once approved, CANNOT cancel leave
    if lr.status == "approved":
        raise HTTPException(status_code=400, detail="Approved leave cannot be cancelled")
    if lr.status == "cancelled":
        raise HTTPException(status_code=400, detail="Leave request is already cancelled")

    lr.status = "cancelled"
    lr.hr_employee_id = current_user.employee_id
    lr.processed_at = datetime.now()

    if lr.employee_id != current_user.employee_id:
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=lr.employee_id,
            notif_type="leave_cancelled",
            title="Leave Cancelled",
            message=f"Your leave ({lr.from_date} to {lr.to_date}) has been cancelled.",
            reference_id=lr.id,
        )
    if lr.employee_id == current_user.employee_id or int(current_user.user_type) != UserRole.MASTER_ADMIN:
        await notify_admins_and_permitted_hr(
            db,
            from_employee_id=current_user.employee_id,
            notif_type="leave_cancelled",
            title="Leave Cancelled",
            message=f"{current_user.user_name} cancelled leave #{lr.id} ({lr.from_date} to {lr.to_date}).",
            reference_id=lr.id,
            hr_permission_key="manage_leaves",
        )

    await log_activity(
        db,
        current_user,
        "Leaves",
        f"Cancelled leave #{lr.id} ({lr.from_date} to {lr.to_date}).",
    )
    await db.commit()
    await db.refresh(lr)
    emp_res = await db.execute(select(User.user_name).where(User.employee_id == lr.employee_id))
    out = LeaveRequestOut.model_validate(lr)
    out.employee_name = emp_res.scalar_one_or_none()
    return out


@router.get("/{leave_id}/messages", response_model=list[LeaveMessageOut])
async def list_leave_messages(
    leave_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    lr_res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = lr_res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")

    is_hr_admin = await user_has_hr_feature(db, current_user, "manage_leaves")
    if lr.employee_id != current_user.employee_id and not is_hr_admin:
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    res = await db.execute(
        select(LeaveMessage, User.user_name)
        .join(User, User.employee_id == LeaveMessage.sender_employee_id)
        .where(LeaveMessage.leave_id == leave_id)
        .order_by(LeaveMessage.id.asc())
    )
    items = []
    for msg, sname in res.all():
        items.append(
            LeaveMessageOut(
                id=msg.id,
                leave_id=msg.leave_id,
                sender_employee_id=msg.sender_employee_id,
                sender_name=sname,
                sender_role=msg.sender_role,
                sender_role_label=UserRole.LABELS.get(msg.sender_role, "Staff"),
                message=msg.message,
                attachment_url=msg.attachment_url,
                created_at=msg.created_at,
            )
        )
    return items


@router.post("/{leave_id}/messages", response_model=LeaveMessageOut, status_code=201)
async def send_leave_message(
    leave_id: int,
    message: Optional[str] = Form(default=None),
    file: Optional[UploadFile] = File(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    lr_res = await db.execute(select(LeaveRequest).where(LeaveRequest.id == leave_id))
    lr = lr_res.scalar_one_or_none()
    if not lr:
        raise HTTPException(status_code=404, detail="Leave request not found")

    is_hr_admin = await user_has_hr_feature(db, current_user, "manage_leaves")
    if lr.employee_id != current_user.employee_id and not is_hr_admin:
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    clean_msg = (message or "").strip() or None
    attachment_url = None
    if file and file.filename:
        rel_path = await save_upload_file(file, "leaves")
        attachment_url = f"/uploads/{rel_path}"

    if not clean_msg and not attachment_url:
        raise HTTPException(status_code=400, detail="Enter a message or attach a file")

    msg = LeaveMessage(
        leave_id=lr.id,
        sender_employee_id=current_user.employee_id,
        sender_role=current_user.user_type,
        message=clean_msg,
        attachment_url=attachment_url,
    )
    db.add(msg)

    # When Admin/HR asks for clarification, transition pending -> in_discussion
    if is_hr_admin and lr.status == "pending":
        lr.status = "in_discussion"

    # Notify counterparty
    preview = clean_msg[:80] if clean_msg else "Sent an attachment"
    if is_hr_admin and lr.employee_id != current_user.employee_id:
        await create_notification(
            db,
            from_employee_id=current_user.employee_id,
            to_employee_id=lr.employee_id,
            notif_type="leave_message",
            title=f"Message on Leave #{lr.id}",
            message=f"{current_user.user_name}: {preview}",
            reference_id=lr.id,
        )
    else:
        hr_res = await db.execute(
            select(User).where(User.user_type.in_([UserRole.MASTER_ADMIN, UserRole.HR]), User.user_status == 1)
        )
        for recipient in hr_res.scalars().all():
            if recipient.employee_id != current_user.employee_id:
                await create_notification(
                    db,
                    from_employee_id=current_user.employee_id,
                    to_employee_id=recipient.employee_id,
                    notif_type="leave_message",
                    title=f"Reply on Leave #{lr.id}",
                    message=f"{current_user.user_name}: {preview}",
                    reference_id=lr.id,
                )

    await db.commit()
    await db.refresh(msg)
    return LeaveMessageOut(
        id=msg.id,
        leave_id=msg.leave_id,
        sender_employee_id=msg.sender_employee_id,
        sender_name=current_user.user_name,
        sender_role=msg.sender_role,
        sender_role_label=UserRole.LABELS.get(msg.sender_role, "Staff"),
        message=msg.message,
        attachment_url=msg.attachment_url,
        created_at=msg.created_at,
    )


@router.post("/issue-paid")
async def issue_paid_leave(
    payload: IssuePaidLeaveRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_leaves")),
):
    emp_res = await db.execute(select(User).where(User.employee_id == payload.employee_id))
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    att_res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == payload.employee_id,
            Attendance.att_date == payload.leave_date,
        )
    )
    att = att_res.scalar_one_or_none()
    dur = (payload.leave_duration or "full").lower().strip()
    if dur not in ("full", "half"):
        raise HTTPException(status_code=400, detail="leave_duration must be 'full' or 'half'")
    off_dates = await _get_off_dates(db, payload.leave_date, payload.leave_date)
    if payload.leave_date in off_dates:
        raise HTTPException(
            status_code=400,
            detail="This date is already a Company Holiday or Week Off (Paid).",
        )
    if dur == "full" and att and att.in_time is not None:
        raise HTTPException(
            status_code=400,
            detail=f"Employee already Marked IN on {payload.leave_date}. Full-day paid leave cannot be issued — use Half Day or Short Leave instead.",
        )

    deduct = Decimal("0.5") if dur == "half" else Decimal("1.0")
    emp.paid_leave_balance = max(Decimal("0.00"), Decimal(emp.paid_leave_balance) - deduct)

    if not att:
        att = Attendance(employee_id=payload.employee_id, att_date=payload.leave_date)
        db.add(att)
    att.leave_status = "approved"
    att.is_paid_leave = 1
    att.leave_duration = dur
    att.half_slot = payload.half_slot if dur == "half" else None
    att.leave_type = "paid"
    att.leave_reason = (payload.reason or "HR Issued Paid Leave")[:255]
    if dur == "half" and att.in_time and att.out_time:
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

    await db.commit()
    return {"message": "Paid leave issued successfully", "paid_leave_balance": float(emp.paid_leave_balance)}


@router.post("/take-paid")
async def take_paid_leave(
    payload: TakePaidLeaveRequest = TakePaidLeaveRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target_date = payload.leave_date or date.today()
    dur = (payload.leave_duration or "full").lower().strip()
    if dur not in ("full", "half"):
        raise HTTPException(status_code=400, detail="leave_duration must be 'full' or 'half'")

    att_res = await db.execute(
        select(Attendance).where(
            Attendance.employee_id == current_user.employee_id,
            Attendance.att_date == target_date,
        )
    )
    att = att_res.scalar_one_or_none()
    off_dates = await _get_off_dates(db, target_date, target_date)
    if target_date in off_dates:
        raise HTTPException(
            status_code=400,
            detail="This date is already a Company Holiday or Week Off (Paid).",
        )
    if att and att.in_time is not None and dur == "full":
        raise HTTPException(
            status_code=400,
            detail=f"You have already Marked IN on {target_date}. You cannot take a full-day paid leave on the same day — apply for Half Day or Short Leave instead.",
        )
    if att and att.is_paid_leave:
        raise HTTPException(status_code=400, detail="Paid leave is already applied for this date")

    deduct = Decimal("0.5") if dur == "half" else Decimal("1.0")
    if Decimal(current_user.paid_leave_balance) < deduct:
        raise HTTPException(status_code=400, detail="Insufficient paid leave balance")

    month_start = date(target_date.year, target_date.month, 1)
    next_month = date(target_date.year + (1 if target_date.month == 12 else 0), (target_date.month % 12) + 1, 1)
    existing_paid = await db.execute(
        select(Attendance).where(
            and_(
                Attendance.employee_id == current_user.employee_id,
                Attendance.att_date >= month_start,
                Attendance.att_date < next_month,
                Attendance.is_paid_leave == 1,
            )
        )
    )
    if existing_paid.scalars().first():
        raise HTTPException(status_code=400, detail="Maximum 1 self-service paid leave allowed per month")

    current_user.paid_leave_balance = Decimal(current_user.paid_leave_balance) - deduct
    if not att:
        att = Attendance(employee_id=current_user.employee_id, att_date=target_date)
        db.add(att)
    att.leave_status = "approved"
    att.is_paid_leave = 1
    att.leave_duration = dur
    att.half_slot = payload.half_slot if dur == "half" else None
    att.leave_type = "paid"
    att.leave_reason = (payload.reason or "Self Paid Leave")[:255]
    if dur == "half" and att.in_time and att.out_time:
        app_cfg = await get_or_create_settings(db)
        compute_attendance_hours(
            att,
            att.out_time,
            get_target_productive_hours(app_cfg, current_user),
            ot_buffer_hours=get_ot_buffer_hours(app_cfg),
            company_break_hours=get_company_break_hours(app_cfg),
            app_cfg=app_cfg,
            emp=current_user,
        )

    await db.commit()
    return {
        "message": "Paid leave applied successfully",
        "paid_leave_balance": float(current_user.paid_leave_balance),
    }
