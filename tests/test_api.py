import sys
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
import pytest
from httpx import ASGITransport, AsyncClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.main import app
from app.models.attendance import Attendance
from app.services.attendance_service import apply_grace_period, compute_attendance_hours, get_ot_unlock_time
from app.services.auth_service import generate_salt, hash_password, verify_password
from app.services.location_service import haversine_meters


def test_grace_period():
    early = datetime(2026, 11, 25, 9, 38, 12)
    assert apply_grace_period(early) == datetime(2026, 11, 25, 9, 30, 0)
    late = datetime(2026, 11, 25, 9, 41, 0)
    assert apply_grace_period(late) == late


def test_power2_ot_unlock_bug_fixed():
    att = Attendance(
        employee_id="EMP1",
        att_date=date(2026, 11, 25),
        in_time=datetime(2026, 11, 25, 9, 30, 0),
        lunch_minutes=30,
        power1_minutes=15,
        power2_minutes=15,
    )
    # 9:30 + 8h productive + 60m breaks (30+15+15) + 1h buffer = 19:30 (7:30 PM)
    unlock = get_ot_unlock_time(att, 8.0)
    assert unlock == datetime(2026, 11, 25, 19, 30, 0)


def test_mark_out_calculation():
    att = Attendance(
        employee_id="EMP1",
        att_date=date(2026, 11, 25),
        in_time=datetime(2026, 11, 25, 9, 30, 0),
        lunch_minutes=30,
        power1_minutes=15,
        power2_minutes=15,
    )
    # Out at 20:30 = 11h gross - 1h break = 10h net
    # 8h productive, 1h additional buffer, 1h auto OT
    compute_attendance_hours(att, datetime(2026, 11, 25, 20, 30, 0), 8.0)
    assert att.worked_hours == 10.0
    assert att.productive_hours == 8.0
    assert att.additional_hours == 1.0
    assert float(att.auto_ot_hours) == 1.0
    assert float(att.total_ot_hours) == 1.0


def test_php_bcrypt_compatibility():
    # Verify our auth_service handles both $2y$ and $2b$ hashes with salt
    salt = generate_salt()
    hashed = hash_password("Secret123!", salt)
    php_style = "$2y$" + hashed[4:]
    assert verify_password("Secret123!", salt, php_style)
    assert not verify_password("WrongPass", salt, php_style)


def test_haversine_geofence_distance():
    # Same point -> 0 meters
    assert haversine_meters(26.9124, 75.7873, 26.9124, 75.7873) == 0.0
    # ~111m apart (0.001 deg latitude)
    dist = haversine_meters(26.9124, 75.7873, 26.9134, 75.7873)
    assert 105 < dist < 115


import asyncio


def test_health_and_auth_endpoints():
    async def _run():
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.get("/api/health")
            assert r.status_code == 200
            assert r.json()["status"] == "ok"

            r2 = await client.get("/api/auth/me")
            assert r2.status_code == 401

    asyncio.run(_run())
