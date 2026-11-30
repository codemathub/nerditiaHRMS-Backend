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
) -> None:
    """Enforce office radius dynamically configured by admin or fall back to env settings."""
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
    dist = haversine_meters(
        float(latitude),
        float(longitude),
        float(target_lat),
        float(target_lon),
    )
    if dist > radius:
        raise HTTPException(
            status_code=400,
            detail=f"You are {int(round(dist))}m away from the office. Mark IN is only allowed within {int(radius)}m.",
        )


async def reverse_geocode(latitude: Optional[Decimal], longitude: Optional[Decimal]) -> Optional[str]:
    """Convert GPS coordinates into a short human-readable address without exposing raw lat/lng."""
    if latitude is None or longitude is None:
        return None
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={
                    "format": "jsonv2",
                    "lat": str(latitude),
                    "lon": str(longitude),
                    "zoom": 18,
                    "addressdetails": 1,
                },
                headers={"User-Agent": "NerditiaAttendancePortal/2.0"},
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
