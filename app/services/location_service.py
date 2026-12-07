import math
from decimal import Decimal
from typing import Optional
import httpx
from fastapi import HTTPException
from app.config import settings


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance in meters between two GPS coordinates."""
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def enforce_office_geofence(
    latitude: Optional[Decimal],
    longitude: Optional[Decimal],
    office_lat: Optional[float] = None,
    office_lon: Optional[float] = None,
    office_radius: float = 10.0,
    geofence_enabled: bool = True,
    accuracy: Optional[float] = None,
) -> None:
    """Enforce office radius dynamically configured by admin or fall back to env settings.
    Deducts device GPS accuracy tolerance (up to 50m) so indoor satellite drift does not block employees.
    """
    if not geofence_enabled:
        return
    target_lat = office_lat if office_lat is not None else settings.OFFICE_LATITUDE
    target_lon = office_lon if office_lon is not None else settings.OFFICE_LONGITUDE
    radius = office_radius if office_radius is not None else settings.OFFICE_RADIUS_METERS
    if target_lat is None or target_lon is None:
        return
    if latitude is None or longitude is None:
        raise HTTPException(
            status_code=400,
            detail="Location permission is required to Mark IN at the office.",
        )
    raw_dist = haversine_meters(
        float(latitude),
        float(longitude),
        float(target_lat),
        float(target_lon),
    )
    # Circle-overlap geofence check: allow device's reported GPS/OS horizontal accuracy (up to 250m)
    # so both Mobile GPS (±10-40m) and Laptop browser location (±80-200m) work reliably at the office,
    # while users genuinely away from the office remain strictly blocked.
    acc_val = float(accuracy) if (accuracy is not None and float(accuracy) > 0) else 0.0
    acc_buffer = min(acc_val, 250.0)
    effective_dist = max(0.0, raw_dist - acc_buffer)

    if effective_dist > radius:
        dist_str = f"{raw_dist / 1000.0:.2f} km" if raw_dist >= 1000 else f"{int(round(raw_dist))}m"
        acc_note = f" (GPS accuracy ±{int(round(acc_val))}m)" if acc_val > 0 else ""
        raise HTTPException(
            status_code=400,
            detail=f"You are {dist_str} away from the office{acc_note}. Allowed radius is {int(radius)}m.",
        )


def is_within_office_geofence(
    latitude: Optional[Decimal],
    longitude: Optional[Decimal],
    office_lat: Optional[float] = None,
    office_lon: Optional[float] = None,
    office_radius: float = 10.0,
    geofence_enabled: bool = True,
    accuracy: Optional[float] = None,
) -> bool:
    """Non-throwing geofence check. Returns True ONLY when geofence is enabled, GPS is provided, and inside radius."""
    if not geofence_enabled:
        return False
    target_lat = office_lat if office_lat is not None else settings.OFFICE_LATITUDE
    target_lon = office_lon if office_lon is not None else settings.OFFICE_LONGITUDE
    radius = office_radius if office_radius is not None else settings.OFFICE_RADIUS_METERS
    if target_lat is None or target_lon is None or latitude is None or longitude is None:
        return False
    raw_dist = haversine_meters(
        float(latitude),
        float(longitude),
        float(target_lat),
        float(target_lon),
    )
    acc_val = float(accuracy) if (accuracy is not None and float(accuracy) > 0) else 0.0
    acc_buffer = min(acc_val, 250.0)
    effective_dist = max(0.0, raw_dist - acc_buffer)
    return effective_dist <= float(radius or 10.0)


async def reverse_geocode(latitude: Optional[Decimal], longitude: Optional[Decimal]) -> Optional[str]:
    """Convert GPS coordinates into a short human-readable address without exposing raw lat/lng in English."""
    if latitude is None or longitude is None:
        return None
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={
                    "format": "jsonv2",
                    "lat": str(latitude),
                    "lon": str(longitude),
                    "zoom": 18,
                    "addressdetails": 1,
                    "accept-language": "en",
                },
                headers={
                    "User-Agent": "NerditiaAttendancePortal/2.0",
                    "Accept-Language": "en",
                },
            )
            if resp.status_code == 200:
                data = resp.json()
                addr = data.get("address", {})
                parts = []
                for key in (
                    "amenity",
                    "building",
                    "house_number",
                    "road",
                    "residential",
                    "quarter",
                    "neighbourhood",
                    "suburb",
                    "city_district",
                    "city",
                    "town",
                    "village",
                    "county",
                    "state_district",
                    "state",
                ):
                    val = addr.get(key)
                    if val and val not in parts:
                        parts.append(val)
                    if len(parts) >= 4:
                        break
                if parts:
                    return ", ".join(parts)[:250]
                display = data.get("display_name")
                if display:
                    return display[:250]
    except Exception:
        pass
    return "Location Captured"
