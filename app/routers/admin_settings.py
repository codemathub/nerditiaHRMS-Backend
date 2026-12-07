from datetime import date
from decimal import Decimal
import json
from typing import Dict, Optional
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_hr_feature, require_role
from app.models.attendance import Attendance
from app.models.user import User, UserRole
from app.services.attendance_service import compute_attendance_hours
from app.services.audit_service import log_activity
from app.services.location_service import reverse_geocode
from app.services.settings_service import (
    HR_PERMISSION_CATALOG,
    get_company_break_hours,
    get_hr_permissions,
    get_or_create_settings,
    get_ot_buffer_hours,
    get_target_productive_hours,
    normalize_allowed_breaks,
    normalize_hr_permissions,
    normalize_week_off_days,
    serialize_effective_settings,
)

router = APIRouter(prefix="/admin/settings", tags=["Admin Settings"])
alias_router = APIRouter(prefix="/admin-settings", tags=["Admin Settings Alias"])
hr_permissions_router = APIRouter(prefix="/admin/hr-permissions", tags=["HR Permissions"])


class SettingsUpdate(BaseModel):
    check_in_time: str = "09:30"
    check_out_time: str = "18:30"
    grace_minutes: int = 10
    total_productive_hours: float = 8.0
    break_unlock_mode: str = "after_hours"  # "after_hours", "fixed_time", "anytime"
    break_min_worked_hours: float = 4.0
    break_unlock_time: str = "13:45"
    lunch_minutes: int = 30
    power1_minutes: int = 15
    power2_minutes: int = 15
    ot_buffer_hours: float = 1.0
    geofence_enabled: bool = True
    office_name: Optional[str] = None
    office_latitude: Optional[float] = None
    office_longitude: Optional[float] = None
    office_radius_meters: float = 10.0
    missed_punch_max_free: int = 3
    missed_punch_penalty_hours: float = 4.0
    week_off_days: str = "5,6"
    half_first_work_hours: float = 4.0
    half_first_start_time: str = "09:30"
    half_first_end_time: str = "13:30"
    half_first_allowed_breaks: str = ""
    half_second_work_hours: float = 4.0
    half_second_start_time: str = "14:00"
    half_second_end_time: str = "18:30"
    half_second_allowed_breaks: str = "power2"
    half_day_ot_buffer_hours: float = 1.0
    short_leave_ot_buffer_hours: float = 1.0
    short_leave_can_cover: bool = False
    short_leave_max_hours: float = 2.0
    short_leave_first_window_hours: float = 2.0
    short_leave_last_window_hours: float = 2.0
    short_leave_allow_mid_shift: bool = False
    short_leave_monthly_limit: int = 0


class HRPermissionsUpdate(BaseModel):
    permissions: Dict[str, bool]


def _validate_hhmm(label: str, start_s: str, end_s: str) -> tuple[str, str]:
    try:
        sp = [int(x) for x in str(start_s).strip().split(":")[:2]]
        ep = [int(x) for x in str(end_s).strip().split(":")[:2]]
        sm = sp[0] * 60 + sp[1]
        em = ep[0] * 60 + ep[1]
        if not (0 <= sp[0] <= 23 and 0 <= sp[1] <= 59 and 0 <= ep[0] <= 23 and 0 <= ep[1] <= 59):
            raise ValueError
    except Exception:
        raise HTTPException(status_code=400, detail=f"{label}: invalid time format (expected HH:MM).")
    if em <= sm:
        raise HTTPException(status_code=400, detail=f"{label}: end time must be after start time.")
    return f"{sp[0]:02d}:{sp[1]:02d}", f"{ep[0]:02d}:{ep[1]:02d}"


async def _get_current_settings_payload(db: AsyncSession, emp: Optional[User] = None):
    s = await get_or_create_settings(db)
    return serialize_effective_settings(s, emp=emp)


@router.get("/current")
async def get_current_app_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Accessible by all authenticated users (employees, HR, Admin) to get effective office configuration."""
    return await _get_current_settings_payload(db, emp=current_user)


@alias_router.get("/current")
async def get_current_app_settings_alias(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Alias for backwards compatibility with mobile or web clients querying /admin-settings/current."""
    return await _get_current_settings_payload(db, emp=current_user)


@router.get("")
async def get_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("access_office_settings")),
):
    return await get_or_create_settings(db)


@router.put("")
@alias_router.put("")
async def update_settings(
    payload: SettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("access_office_settings")),
):
    lunch_m = int(payload.lunch_minutes if payload.lunch_minutes is not None else 30)
    p1_m = int(payload.power1_minutes if payload.power1_minutes is not None else 15)
    p2_m = int(payload.power2_minutes if payload.power2_minutes is not None else 15)
    if lunch_m < 0 or p1_m < 0 or p2_m < 0:
        raise HTTPException(status_code=400, detail="Break durations cannot be negative.")
    total_break = lunch_m + p1_m + p2_m
    if total_break != 60:
        raise HTTPException(
            status_code=400,
            detail=f"Total break duration across Lunch + Power 1 + Power 2 must be exactly 60 minutes (currently {total_break}m).",
        )

    h1_hrs = float(payload.half_first_work_hours)
    h2_hrs = float(payload.half_second_work_hours)
    if h1_hrs < 0.5 or h1_hrs > 12.0 or h2_hrs < 0.5 or h2_hrs > 12.0:
        raise HTTPException(
            status_code=400,
            detail="Half-Day work hours must be between 0.5 and 12.0 hours.",
        )
    h1_s, h1_e = _validate_hhmm("1st Half Timing", payload.half_first_start_time, payload.half_first_end_time)
    h2_s, h2_e = _validate_hhmm("2nd Half Timing", payload.half_second_start_time, payload.half_second_end_time)
    if float(payload.half_day_ot_buffer_hours) < 0 or float(payload.short_leave_ot_buffer_hours) < 0:
        raise HTTPException(status_code=400, detail="Half-Day / Short-Leave OT buffer cannot be negative.")
    if float(payload.short_leave_max_hours) < 0.5 or float(payload.short_leave_max_hours) > 6.0:
        raise HTTPException(status_code=400, detail="Short Leave Max Hours must be between 0.5 and 6.0.")
    if float(payload.short_leave_first_window_hours) < 0 or float(payload.short_leave_first_window_hours) > 6.0:
        raise HTTPException(status_code=400, detail="Short Leave First Window Hours must be between 0 and 6.")
    if float(payload.short_leave_last_window_hours) < 0 or float(payload.short_leave_last_window_hours) > 6.0:
        raise HTTPException(status_code=400, detail="Short Leave Last Window Hours must be between 0 and 6.")
    if int(payload.short_leave_monthly_limit) < 0 or int(payload.short_leave_monthly_limit) > 31:
        raise HTTPException(status_code=400, detail="Short Leave Monthly Limit must be between 0 and 31.")

    s = await get_or_create_settings(db)
    prev_prod = float(getattr(s, "total_productive_hours", 8.0) or 8.0)
    prev_buf = float(getattr(s, "ot_buffer_hours", 1.0) if getattr(s, "ot_buffer_hours", None) is not None else 1.0)
    prev_h1 = float(getattr(s, "half_first_work_hours", 4.0) or 4.0)
    prev_h2 = float(getattr(s, "half_second_work_hours", 4.0) or 4.0)
    prev_hd_buf = float(getattr(s, "half_day_ot_buffer_hours", 1.0) if getattr(s, "half_day_ot_buffer_hours", None) is not None else 1.0)
    prev_sl_buf = float(getattr(s, "short_leave_ot_buffer_hours", 1.0) if getattr(s, "short_leave_ot_buffer_hours", None) is not None else 1.0)
    prev_sl_cov = bool(getattr(s, "short_leave_can_cover", 0))
    for field, val in payload.model_dump().items():
        if field in ("geofence_enabled", "short_leave_can_cover", "short_leave_allow_mid_shift"):
            val = 1 if val else 0
        elif field == "week_off_days":
            val = normalize_week_off_days(val)
        elif field in ("half_first_allowed_breaks", "half_second_allowed_breaks"):
            val = normalize_allowed_breaks(val)
        elif field == "half_first_start_time":
            val = h1_s
        elif field == "half_first_end_time":
            val = h1_e
        elif field == "half_second_start_time":
            val = h2_s
        elif field == "half_second_end_time":
            val = h2_e
        setattr(s, field, val)

    new_prod = get_target_productive_hours(s)
    new_buf = get_ot_buffer_hours(s)
    new_brk = get_company_break_hours(s)
    if (
        new_prod != prev_prod
        or new_buf != prev_buf
        or h1_hrs != prev_h1
        or h2_hrs != prev_h2
        or float(payload.half_day_ot_buffer_hours) != prev_hd_buf
        or float(payload.short_leave_ot_buffer_hours) != prev_sl_buf
        or bool(payload.short_leave_can_cover) != prev_sl_cov
    ):
        month_start = date.today().replace(day=1)
        users_map = {
            u.employee_id: u
            for u in (await db.execute(select(User))).scalars().all()
        }
        rows_res = await db.execute(
            select(Attendance).where(
                and_(
                    Attendance.att_date >= month_start,
                    Attendance.in_time.isnot(None),
                    Attendance.out_time.isnot(None),
                    Attendance.is_absent == 0,
                    Attendance.missed_punch_penalty_hours == 0,
                )
            )
        )
        for att in rows_res.scalars().all():
            emp = users_map.get(att.employee_id)
            compute_attendance_hours(
                att,
                att.out_time,
                get_target_productive_hours(s, emp),
                ot_buffer_hours=new_buf,
                company_break_hours=new_brk,
                app_cfg=s,
                emp=emp,
            )

    await log_activity(
        db,
        current_user,
        "Office Settings",
        f"Updated Office Settings (Check-In {s.check_in_time}, Check-Out {s.check_out_time}, Grace {s.grace_minutes}m, Geofence {'On' if s.geofence_enabled else 'Off'}).",
    )
    await db.commit()
    await db.refresh(s)
    return s


@router.get("/search-location")
@alias_router.get("/search-location")
async def search_location(
    q: str = Query(..., min_length=2),
    current_user: User = Depends(require_hr_feature("access_office_settings")),
):
    """Search real addresses via OpenStreetMap Nominatim for setting Office Location in clean English."""
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={
                    "format": "jsonv2",
                    "q": q,
                    "limit": 8,
                    "addressdetails": 1,
                    "accept-language": "en",
                },
                headers={
                    "User-Agent": "NerditiaHRMS/2.0",
                    "Accept-Language": "en",
                },
            )
            if resp.status_code == 200:
                results = []
                for item in resp.json():
                    addr = item.get("address", {})
                    parts = []
                    for k in (
                        "amenity",
                        "building",
                        "road",
                        "neighbourhood",
                        "suburb",
                        "city_district",
                        "city",
                        "town",
                        "village",
                        "county",
                        "state_district",
                        "state",
                        "postcode",
                    ):
                        val = addr.get(k)
                        if val and val not in parts:
                            parts.append(val)
                    clean_name = ", ".join(parts[:4]) if parts else item.get("display_name", "")
                    results.append({
                        "name": clean_name or item.get("display_name", ""),
                        "display_name": item.get("display_name", ""),
                        "latitude": float(item["lat"]),
                        "longitude": float(item["lon"]),
                    })
                return results
    except Exception:
        pass
    return []


@router.get("/reverse-geocode")
@alias_router.get("/reverse-geocode")
async def reverse_geocode_api(
    lat: float = Query(...),
    lon: float = Query(...),
    current_user: User = Depends(get_current_user),
):
    """Resolve latitude & longitude into a human-readable English address."""
    resolved = await reverse_geocode(Decimal(str(lat)), Decimal(str(lon)))
    return {
        "location_name": resolved or f"Lat: {lat:.6f}, Lon: {lon:.6f}",
        "latitude": lat,
        "longitude": lon,
    }


@hr_permissions_router.get("")
async def get_hr_permissions_endpoint(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    """Master Admin only: inspect current HR feature toggles and catalog."""
    s = await get_or_create_settings(db)
    return {
        "permissions": get_hr_permissions(s),
        "catalog": HR_PERMISSION_CATALOG,
    }


@hr_permissions_router.put("")
async def update_hr_permissions_endpoint(
    payload: HRPermissionsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    """Master Admin only: toggle which features HR can view or manage."""
    s = await get_or_create_settings(db)
    normalized = normalize_hr_permissions(payload.permissions)
    s.hr_permissions_json = json.dumps(normalized, sort_keys=True)
    enabled_cnt = sum(1 for v in normalized.values() if v)
    await log_activity(
        db,
        current_user,
        "HR Permissions",
        f"Updated HR access permissions ({enabled_cnt} of {len(normalized)} features enabled).",
    )
    await db.commit()
    await db.refresh(s)
    return {
        "message": "HR permissions updated successfully",
        "permissions": normalized,
        "catalog": HR_PERMISSION_CATALOG,
    }


@router.post("/backup-now")
async def trigger_manual_backup(
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    from app.services.backup_service import create_database_backup

    path = await create_database_backup()
    if not path:
        raise HTTPException(status_code=400, detail="Automatic file backup is only supported for SQLite databases.")
    return {"message": "Database backup created", "filename": path.name}
