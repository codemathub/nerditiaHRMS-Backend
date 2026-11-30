from typing import Optional
import httpx
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.user import User, UserRole
from app.services.settings_service import get_or_create_settings

router = APIRouter(prefix="/admin/settings", tags=["Admin Settings"])


class SettingsUpdate(BaseModel):
    check_in_time: str = "09:30"
    check_out_time: str = "18:30"
    grace_minutes: int = 10
    total_productive_hours: float = 8.0
    break_unlock_time: str = "13:45"
    lunch_minutes: int = 30
    power1_minutes: int = 15
    power2_minutes: int = 15
    ot_buffer_hours: float = 1.0
    office_name: Optional[str] = None
    office_latitude: Optional[float] = None
    office_longitude: Optional[float] = None
    office_radius_meters: float = 10.0


@router.get("/current")
async def get_current_app_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Accessible by all authenticated users (employees, HR, Admin) to get current office configuration."""
    s = await get_or_create_settings(db)
    return {
        "check_in_time": s.check_in_time,
        "check_out_time": s.check_out_time,
        "grace_minutes": s.grace_minutes,
        "total_productive_hours": s.total_productive_hours,
        "break_unlock_time": s.break_unlock_time,
        "lunch_minutes": s.lunch_minutes,
        "power1_minutes": s.power1_minutes,
        "power2_minutes": s.power2_minutes,
        "ot_buffer_hours": s.ot_buffer_hours,
        "office_name": s.office_name,
        "office_latitude": s.office_latitude,
        "office_longitude": s.office_longitude,
        "office_radius_meters": s.office_radius_meters,
    }


@router.get("")
async def get_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    return await get_or_create_settings(db)


@router.put("")
async def update_settings(
    payload: SettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    s = await get_or_create_settings(db)
    for field, val in payload.model_dump().items():
        setattr(s, field, val)
    await db.commit()
    await db.refresh(s)
    return s


@router.get("/search-location")
async def search_location(
    q: str = Query(..., min_length=2),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    """Search real addresses via OpenStreetMap Nominatim for setting Office Location."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"format": "jsonv2", "q": q, "limit": 5},
                headers={"User-Agent": "NerditiaHRMS/2.0"},
            )
            if resp.status_code == 200:
                return [
                    {
                        "display_name": item.get("display_name"),
                        "latitude": float(item["lat"]),
                        "longitude": float(item["lon"]),
                    }
                    for item in resp.json()
                ]
    except Exception:
        pass
    return []
