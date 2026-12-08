import sys
from datetime import date, datetime, time, timedelta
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
    # Out at 20:30 = 11h stay - 1h real break = 10.0h dedicated worked (8h productive + 1h OT buffer + 1h auto OT)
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
    from app.database import Base
    from app.models.user import User, UserRole
    from app.routers.auth import login
    from app.schemas.auth import LoginRequest
    from fastapi import Response
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

    async def _run():
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.get("/api/health")
            assert r.status_code == 200
            assert r.json()["status"] == "ok"

            r2 = await client.get("/api/auth/me")
            assert r2.status_code == 401

        # Verify login works by both login_user_name and employee_id (case-insensitive)
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            salt = generate_salt()
            u = User(
                employee_id="ND-HR2602-01",
                login_user_name="NDHR260201",
                user_name="Tanu HR",
                user_email="tanu_test@example.com",
                user_pass=hash_password("Pass123!", salt),
                user_salt=salt,
                user_type=UserRole.HR,
                user_status=1,
            )
            db.add(u)
            await db.commit()

            res1 = await login(LoginRequest(login_user_name="NDHR260201", password="Pass123!"), Response(), db)
            assert res1.user.employee_id == "ND-HR2602-01"
            res2 = await login(LoginRequest(login_user_name="nd-hr2602-01", password="Pass123!"), Response(), db)
            assert res2.user.login_user_name == "NDHR260201"
        await engine.dispose()

    asyncio.run(_run())




def test_real_break_duration_and_same_day_carryover():
    from types import SimpleNamespace
    from app.services.attendance_service import (
        finalize_break,
        get_break_carryover_seconds,
        get_break_summary,
    )

    cfg = SimpleNamespace(lunch_minutes=30, power1_minutes=15, power2_minutes=15)
    start = datetime(2026, 11, 30, 14, 0, 0)
    att = Attendance(
        employee_id="EMP1",
        att_date=date(2026, 11, 30),
        in_time=datetime(2026, 11, 30, 9, 30, 0),
        active_break_type="power1",
        break_started_at=start,
        break_ended_at=start + timedelta(minutes=15),
    )

    # Employee returns after ONLY 2 minutes (120 seconds)
    ended = finalize_break(att, start + timedelta(minutes=2))
    assert ended is True
    assert att.power1_seconds == 120
    assert att.power1_minutes == 2
    assert att.break_total_seconds == 120
    assert att.active_break_type is None

    # Remaining 13 min (780 sec) shifts to today's unused breaks ONLY
    carryover = get_break_carryover_seconds(att, cfg)
    assert carryover == 780

    summary = get_break_summary(att, cfg)
    assert summary["carryover_seconds"] == 780
    assert summary["slots"]["power1"]["used"] is True
    assert summary["slots"]["power1"]["used_seconds"] == 120
    # Only one remaining break (Lunch) gets +13m = 43m (2580s); Power 2 stays 15m (900s)
    assert summary["slots"]["power2"]["available_seconds"] == 900
    assert summary["slots"]["lunch"]["available_seconds"] == 2580

    # Mark OUT at 18:30 (9h stay - 2m actual break = 8.97h worked, capped at 8.0h productive)
    compute_attendance_hours(att, datetime(2026, 11, 30, 18, 30, 0), 8.0)
    assert att.worked_hours == 8.97
    assert att.productive_hours == 8.0

    # Fresh attendance row on next day has zero carryover ("only day shifting")
    next_day = Attendance(employee_id="EMP1", att_date=date(2026, 12, 1))
    assert get_break_carryover_seconds(next_day, cfg) == 0


def test_half_day_and_short_leave_real_work_calculation():
    from app.models.user import User
    from app.services.salary_service import compute_employee_monthly_report
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.database import Base

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as db:
            emp = User(
                employee_id="EMP_HALF",
                login_user_name="halfuser",
                user_name="Half Day User",
                user_email="half@test.com",
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                user_pass="x",
                user_salt="y",
                user_type=5,
                user_status=1,
            )
            db.add(emp)

            # Day 1: Paid 1st Half Leave + worked 4h in 2nd half -> 8.0h payable
            a1 = Attendance(
                employee_id="EMP_HALF",
                att_date=date(2026, 11, 1),
                in_time=datetime(2026, 11, 1, 14, 0, 0),
                out_time=datetime(2026, 11, 1, 18, 0, 0),
                is_paid_leave=1,
                leave_duration="half",
                half_slot="first_half",
                leave_status="approved",
                leave_type="paid",
            )
            compute_attendance_hours(a1, a1.out_time, 8.0)
            db.add(a1)

            # Day 2: Paid Short Leave 16:30-18:30 (2h in last 2h) + 09:30-15:30 (6.0h worked, breaks not subtracted) -> 8.0h payable
            a2 = Attendance(
                employee_id="EMP_HALF",
                att_date=date(2026, 11, 2),
                in_time=datetime(2026, 11, 2, 9, 30, 0),
                out_time=datetime(2026, 11, 2, 15, 30, 0),
                is_paid_leave=1,
                leave_duration="short",
                short_start_time="16:30",
                short_end_time="18:30",
                short_leave_hours=2.0,
                leave_status="approved",
                leave_type="paid",
            )
            compute_attendance_hours(a2, a2.out_time, 8.0)
            db.add(a2)

            # Day 3: Full day leave rejected -> Absent (0h payable)
            a3 = Attendance(
                employee_id="EMP_HALF",
                att_date=date(2026, 11, 3),
                is_paid_leave=0,
                leave_duration="full",
                leave_status="rejected",
                leave_type="rejected",
                is_absent=1,
            )
            db.add(a3)
            await db.commit()

            rep = await compute_employee_monthly_report(db, emp, 2026, 11)
            d1, d2, d3 = rep["days"][0], rep["days"][1], rep["days"][2]
            assert d1["worked"] == 4.0
            assert d1["payable_hours"] == 8.0
            assert d1["half_slot"] == "first_half"
            assert d2["worked"] == 6.0
            assert d2["payable_hours"] == 8.0
            assert d2["short_leave_hours"] == 2.0
            assert d3["is_absent"] is True
            assert d3["payable_hours"] == 0.0
            assert rep["absent_days"] == 1

        await engine.dispose()

    asyncio.run(_run())




def test_leave_approve_cancel_lock_and_discussion():
    from app.models.leave_request import LeaveRequest
    from app.models.user import User
    from app.routers.leaves import (
        approve_leave,
        cancel_leave,
        list_leave_messages,
        send_leave_message,
        submit_leave_request,
    )
    from app.schemas.leave import LeaveRequestCreate
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.database import Base

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as db:
            admin = User(
                employee_id="ADM1",
                login_user_name="admin",
                user_name="Sachin",
                user_email="adm@test.com",
                user_pass="x",
                user_salt="y",
                user_type=1,
                user_status=1,
            )
            emp = User(
                employee_id="EMP2",
                login_user_name="emp2",
                user_name="Priya",
                user_email="priya@test.com",
                paid_leave_balance=Decimal("5.00"),
                user_pass="x",
                user_salt="y",
                user_type=5,
                user_status=1,
            )
            db.add_all([admin, emp])
            await db.commit()

            # 1. Request half-day leave, Admin asks question -> moves to in_discussion
            lr1 = await submit_leave_request(
                LeaveRequestCreate(
                    from_date=date(2026, 12, 1),
                    to_date=date(2026, 12, 1),
                    reason="Doctor appointment",
                    leave_type="half",
                    half_slot="second_half",
                    is_paid=1,
                ),
                db=db,
                current_user=emp,
            )
            assert lr1.half_slot == "second_half"
            assert lr1.status == "pending"

            await send_leave_message(
                leave_id=lr1.id,
                message="Please attach clinic slip",
                file=None,
                db=db,
                current_user=admin,
            )
            await send_leave_message(
                leave_id=lr1.id,
                message="Attached and explained",
                file=None,
                db=db,
                current_user=emp,
            )
            msgs = await list_leave_messages(leave_id=lr1.id, db=db, current_user=admin)
            assert len(msgs) == 2

            # Approve -> locked against cancel
            approved = await approve_leave(leave_id=lr1.id, db=db, current_user=admin)
            assert approved.status == "approved"
            with pytest.raises(HTTPException) as exc1:
                await cancel_leave(leave_id=lr1.id, db=db, current_user=admin)
            assert exc1.value.status_code == 400

            # 2. Request second leave on a working day (Monday Dec 7), cancel -> locked against approve
            lr2 = await submit_leave_request(
                LeaveRequestCreate(
                    from_date=date(2026, 12, 7),
                    to_date=date(2026, 12, 7),
                    reason="Short errand",
                    leave_type="short",
                    short_start_time="16:30",
                    short_end_time="18:30",
                    is_paid=1,
                ),
                db=db,
                current_user=emp,
            )
            assert lr2.short_hours == 2.0
            cancelled = await cancel_leave(leave_id=lr2.id, db=db, current_user=admin)
            assert cancelled.status == "cancelled"
            with pytest.raises(HTTPException) as exc2:
                await approve_leave(leave_id=lr2.id, db=db, current_user=admin)
            assert exc2.value.status_code == 400

        await engine.dispose()

    asyncio.run(_run())




def test_break_router_2min_power1_and_same_day_shift(monkeypatch):
    from app.models.app_setting import AppSetting
    from app.models.user import User
    from app.routers.attendance import end_break, get_break_queue, get_today_attendance, take_break
    from app.schemas.attendance import BreakEndRequest, BreakRequest
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.database import Base

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as db:
            emp = User(
                employee_id="EMP_BRK",
                login_user_name="brkuser",
                user_name="Break Test User",
                user_email="brk@test.com",
                user_pass="x",
                user_salt="y",
                user_type=5,
                user_status=1,
            )
            cfg = AppSetting(
                check_in_time="09:30",
                check_out_time="18:30",
                break_unlock_mode="anytime",
                lunch_minutes=30,
                power1_minutes=15,
                power2_minutes=15,
            )
            t0 = datetime.combine(date.today(), time(10, 0, 0))
            att = Attendance(
                employee_id="EMP_BRK",
                att_date=date.today(),
                in_time=datetime.combine(date.today(), time(9, 30, 0)),
            )
            db.add_all([emp, cfg, att])
            await db.commit()

            # 1. Start Power 1 at 10:00:00
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t0)
            await take_break(payload=BreakRequest(break_type="power1"), db=db, current_user=emp)

            # 2. End Power 1 after ONLY 2 minutes (10:02:00)
            t_end = t0 + timedelta(minutes=2)
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_end)
            out = await end_break(db=db, current_user=emp)
            assert out.power1_seconds == 120
            assert out.power1_minutes == 2

            # 3. Verify /today & /break-queue reflect 2m used + 13m shifted to ONE remaining break (Lunch)
            today_res = await get_today_attendance(db=db, current_user=emp)
            assert today_res["break_summary"]["carryover_seconds"] == 780
            assert today_res["break_summary"]["slots"]["power1"]["used_seconds"] == 120
            assert today_res["break_summary"]["slots"]["power2"]["available_seconds"] == 900
            assert today_res["break_summary"]["slots"]["lunch"]["available_seconds"] == 2580

            q_rows = await get_break_queue(scope="my", target_date=date.today(), db=db, current_user=emp)
            assert len(q_rows) == 1
            assert q_rows[0]["power1_seconds"] == 120
            assert q_rows[0]["break_carryover_seconds"] == 780

            # 4. Starting Power 2 right after grants 15m + 13m = 28m (1680s)
            p2_out = await take_break(payload=BreakRequest(break_type="power2"), db=db, current_user=emp)
            assert int((p2_out.break_ended_at - p2_out.break_started_at).total_seconds()) == 1680

        await engine.dispose()

    asyncio.run(_run())




def test_salary_divided_by_30_in_31_day_month():
    import app.models  # noqa: F401
    from decimal import Decimal
    from datetime import date, datetime
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.database import Base
    from app.models.app_setting import AppSetting
    from app.models.user import User, UserRole
    from app.models.attendance import Attendance
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            db.add(AppSetting(id=1, week_off_days="none"))
            emp = User(
                employee_id="EMP30DAY",
                login_user_name="emp30",
                user_name="Thirty Day Test",
                user_email="emp30@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            db.add(emp)
            await db.flush()

            # December 2026 has 31 calendar days, but 1 day salary must be 30000 / 30 = 1000
            db.add(
                Attendance(
                    employee_id="EMP30DAY",
                    att_date=date(2026, 12, 1),
                    in_time=datetime(2026, 12, 1, 9, 0, 0),
                    out_time=datetime(2026, 12, 1, 17, 0, 0),
                    worked_hours=8.0,
                    total_ot_hours=Decimal("0.00"),
                )
            )
            await db.commit()

            rep = await compute_employee_monthly_report(db, emp, 2026, 12)
            assert rep["working_days"] == 31
            assert rep["per_day_salary"] == 1000.0
            assert rep["per_hour_salary"] == 125.0
            assert rep["total_payable_hours"] == 8.0
            assert rep["total_salary"] == 1000

        await engine.dispose()

    asyncio.run(_run())




def test_security_rbac_redaction_and_upload_validation():
    import io
    import pytest
    from decimal import Decimal
    from fastapi import HTTPException, UploadFile
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.user import User, UserRole
    from app.routers.users import create_user, list_users, update_user, update_user_status
    from app.schemas.user import UserCreate, UserStatusUpdate, UserUpdate
    from app.services.file_service import save_upload_file

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            admin = User(
                employee_id="ADM01",
                login_user_name="adm01",
                user_name="Master Admin",
                user_email="adm01@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
                salary=Decimal("90000.00"),
                bank_name="HDFC",
                account_no="999999",
            )
            hr = User(
                employee_id="HR01",
                login_user_name="hr01",
                user_name="HR Lead",
                user_email="hr01@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
                salary=Decimal("40000.00"),
            )
            emp = User(
                employee_id="EMP01",
                login_user_name="emp01",
                user_name="Staff One",
                user_email="emp01@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("25000.00"),
                bank_name="SBI",
                account_no="123456",
            )
            db.add_all([admin, hr, emp])
            await db.commit()

            # 1. Employee GET /users must succeed (Decimal imported) and redact salary/bank info
            team = await list_users(status_filter=None, role_filter=None, db=db, current_user=emp)
            assert len(team) >= 1
            for member in team:
                assert member.salary == Decimal("0.00")
                assert member.bank_name is None
                assert member.account_no is None

            # 2. HR cannot create a Master Admin
            with pytest.raises(HTTPException) as exc_create:
                await create_user(
                    payload=UserCreate(
                        employee_id="EVIL01",
                        login_user_name="evil01",
                        user_name="Evil",
                        user_email="evil01@example.com",
                        password="password123",
                        user_type=UserRole.MASTER_ADMIN,
                    ),
                    db=db,
                    current_user=hr,
                )
            assert exc_create.value.status_code == 403

            # 3. HR cannot promote self to Master Admin or inflate own salary
            updated_hr = await update_user(
                user_id=hr.user_id,
                payload=UserUpdate(salary=Decimal("999999.00"), user_name="HR Updated"),
                db=db,
                current_user=hr,
            )
            assert updated_hr.salary == Decimal("40000.00")
            assert updated_hr.user_name == "HR Updated"

            with pytest.raises(HTTPException) as exc_promo:
                await update_user(
                    user_id=hr.user_id,
                    payload=UserUpdate(user_type=UserRole.MASTER_ADMIN),
                    db=db,
                    current_user=hr,
                )
            assert exc_promo.value.status_code == 403

            # 4. HR cannot modify or deactivate Master Admin
            with pytest.raises(HTTPException) as exc_mod_adm:
                await update_user(
                    user_id=admin.user_id,
                    payload=UserUpdate(user_name="Hacked"),
                    db=db,
                    current_user=hr,
                )
            assert exc_mod_adm.value.status_code == 403

            with pytest.raises(HTTPException) as exc_stat_adm:
                await update_user_status(
                    user_id=admin.user_id,
                    payload=UserStatusUpdate(user_status=0),
                    db=db,
                    current_user=hr,
                )
            assert exc_stat_adm.value.status_code == 403

            # 5. Dangerous file uploads (.html / .svg / .js) are rejected
            bad_upload = UploadFile(filename="xss.html", file=io.BytesIO(b"<script>alert(1)</script>"))
            with pytest.raises(HTTPException) as exc_up:
                await save_upload_file(bad_upload, "leaves")
            assert exc_up.value.status_code == 400

        await engine.dispose()

    asyncio.run(_run())




def test_mark_in_blocks_full_paid_leave_allows_half_and_short(monkeypatch):
    import pytest
    from datetime import date, datetime, time
    from decimal import Decimal
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.app_setting import AppSetting
    from app.models.user import User, UserRole
    from app.routers.attendance import mark_in, mark_out
    from app.routers.leaves import approve_leave, issue_paid_leave, submit_leave_request, take_paid_leave
    from app.schemas.attendance import MarkInRequest
    from app.schemas.leave import IssuePaidLeaveRequest, LeaveRequestCreate, TakePaidLeaveRequest
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        today = date.today()
        t_in = datetime.combine(today, time(9, 30, 0))
        t_out_6h = datetime.combine(today, time(15, 30, 0))  # 6.0h direct stay (no break subtracted)
        t_out_4h = datetime.combine(today, time(13, 30, 0))  # Half-Day (no break deduction) = 4.0h worked

        async with Session() as db:
            db.add(AppSetting(id=1, week_off_days="none"))
            hr = User(
                employee_id="HR_LV",
                login_user_name="hr_lv",
                user_name="HR Manager",
                user_email="hr_lv@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
            )
            emp1 = User(
                employee_id="EMP_SHORT",
                login_user_name="emp_short",
                user_name="Short Leave User",
                user_email="emp_short@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                paid_leave_balance=Decimal("3.00"),
            )
            emp2 = User(
                employee_id="EMP_HALF",
                login_user_name="emp_half",
                user_name="Half Leave User",
                user_email="emp_half@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                paid_leave_balance=Decimal("2.00"),
            )
            db.add_all([hr, emp1, emp2])
            await db.commit()

            # 1. Emp1 Marks IN at 09:30 AM today
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_in)
            await mark_in(payload=MarkInRequest(), db=db, current_user=emp1)

            # 2. Cannot take full-day paid leave or apply full-day leave after Mark IN
            with pytest.raises(HTTPException) as exc_tp:
                await take_paid_leave(
                    payload=TakePaidLeaveRequest(leave_date=today, leave_duration="full"),
                    db=db,
                    current_user=emp1,
                )
            assert exc_tp.value.status_code == 400

            with pytest.raises(HTTPException) as exc_req:
                await submit_leave_request(
                    payload=LeaveRequestCreate(
                        from_date=today,
                        to_date=today,
                        leave_type="full",
                        is_paid=1,
                        reason="Try full day after Mark IN",
                    ),
                    db=db,
                    current_user=emp1,
                )
            assert exc_req.value.status_code == 400

            with pytest.raises(HTTPException) as exc_iss:
                await issue_paid_leave(
                    payload=IssuePaidLeaveRequest(
                        employee_id="EMP_SHORT",
                        leave_date=today,
                        leave_duration="full",
                    ),
                    db=db,
                    current_user=hr,
                )
            assert exc_iss.value.status_code == 400

            # 3. CAN take Short Leave (2h paid, last 2h window) after Mark IN, work 6h net (7h stay - 1h fixed break), and record full 8h payable
            lr = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=today,
                    to_date=today,
                    leave_type="short",
                    is_paid=1,
                    short_start_time="16:30",
                    short_end_time="18:30",
                    short_hours=2.0,
                    reason="Doctor appointment",
                ),
                db=db,
                current_user=emp1,
            )
            await approve_leave(leave_id=lr.id, db=db, current_user=hr)

            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_out_6h)
            att1_out = await mark_out(payload=MarkInRequest(), db=db, current_user=emp1)
            assert att1_out.worked_hours == 6.0

            rep1 = await compute_employee_monthly_report(db, emp1, today.year, today.month)
            assert rep1["total_worked"] == 6.0
            assert rep1["total_payable_hours"] == 8.0
            assert rep1["total_salary"] == 1000

            # 4. Emp2 Marks IN -> takes Half Day Paid Leave via /take-paid -> works 4h -> full 8h recorded
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_in)
            await mark_in(payload=MarkInRequest(), db=db, current_user=emp2)
            tp_half = await take_paid_leave(
                payload=TakePaidLeaveRequest(leave_date=today, leave_duration="half", half_slot="second_half"),
                db=db,
                current_user=emp2,
            )
            assert tp_half["paid_leave_balance"] == 1.5

            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_out_4h)
            att2_out = await mark_out(payload=MarkInRequest(), db=db, current_user=emp2)
            assert att2_out.worked_hours == 4.0

            rep2 = await compute_employee_monthly_report(db, emp2, today.year, today.month)
            assert rep2["total_worked"] == 4.0
            assert rep2["total_payable_hours"] == 8.0
            assert rep2["total_salary"] == 1000

        await engine.dispose()

    asyncio.run(_run())




def test_missed_punch_queue_warnings_fixes_and_4th_strike_penalty():
    import asyncio
    from datetime import date, datetime, time, timedelta
    from decimal import Decimal
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.attendance import Attendance
    from app.models.user import User, UserRole
    from app.routers.missed_punch import (
        FixRequestCreate,
        FixReviewRequest,
        WarnRequest,
        acknowledge_warning,
        get_missed_punch_queue,
        get_my_missed_punches,
        get_my_unacknowledged_alerts,
        request_punch_out_fix,
        review_fix_request,
        warn_employee_missed_punch,
    )
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        today = date.today()
        if today.day >= 6:
            base_year, base_month = today.year, today.month
        else:
            prev = today.replace(day=1) - timedelta(days=1)
            base_year, base_month = prev.year, prev.month
        month_str = f"{base_year:04d}-{base_month:02d}"
        d1 = date(base_year, base_month, 1)
        d2 = date(base_year, base_month, 2)
        d3 = date(base_year, base_month, 3)
        d4 = date(base_year, base_month, 4)

        async with Session() as db:
            hr = User(
                employee_id="HR_MP",
                login_user_name="hr_mp",
                user_name="HR Missed",
                user_email="hr_mp@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
            )
            emp = User(
                employee_id="EMP_MP",
                login_user_name="emp_mp",
                user_name="Forgetful Worker",
                user_email="emp_mp@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            other = User(
                employee_id="EMP_MP2",
                login_user_name="emp_mp2",
                user_name="Other Worker",
                user_email="emp_mp2@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            db.add_all([hr, emp, other])

            # 4 missed punch-out days for EMP_MP and 1 for EMP_MP2
            atts = [
                Attendance(employee_id="EMP_MP", att_date=d, in_time=datetime.combine(d, time(9, 30, 0)))
                for d in (d1, d2, d3, d4)
            ]
            att_other = Attendance(
                employee_id="EMP_MP2",
                att_date=d1,
                in_time=datetime.combine(d1, time(9, 30, 0)),
            )
            db.add_all(atts + [att_other])
            await db.commit()
            for a in atts:
                await db.refresh(a)

            # 1. Queue shows both employees; employee_id filter isolates EMP_MP's 4 rows
            q_all = await get_missed_punch_queue(month=month_str, employee_id=None, db=db, current_user=hr)
            assert len(q_all["items"]) == 5
            q_emp = await get_missed_punch_queue(month=month_str, employee_id="EMP_MP", db=db, current_user=hr)
            assert len(q_emp["items"]) == 4

            # 2. Warnings 1..3 show up as unacknowledged popup alerts, can be acknowledged, and fixed via HR approval
            for idx in range(3):
                w = await warn_employee_missed_punch(
                    attendance_id=atts[idx].id,
                    payload=WarnRequest(note=f"Reminder #{idx + 1}"),
                    db=db,
                    current_user=hr,
                )
                assert w["warning_count_in_month"] == idx + 1
                assert w["penalty_applied"] is False

                # Admin/HR CANNOT send a second warning on the same day's missed punch-out
                with pytest.raises(HTTPException) as exc_rewarn:
                    await warn_employee_missed_punch(
                        attendance_id=atts[idx].id,
                        payload=WarnRequest(note="Duplicate attempt"),
                        db=db,
                        current_user=hr,
                    )
                assert exc_rewarn.value.status_code == 400

                alerts = await get_my_unacknowledged_alerts(db=db, current_user=emp)
                assert len(alerts["alerts"]) == 1
                assert alerts["alerts"][0]["warning_number"] == idx + 1

                await acknowledge_warning(log_id=w["log_id"], db=db, current_user=emp)
                alerts_after = await get_my_unacknowledged_alerts(db=db, current_user=emp)
                assert len(alerts_after["alerts"]) == 0

                fix = await request_punch_out_fix(
                    attendance_id=atts[idx].id,
                    payload=FixRequestCreate(out_time="18:30", reason="Left directly for client call"),
                    db=db,
                    current_user=emp,
                )
                rev = await review_fix_request(
                    log_id=fix["log_id"],
                    payload=FixReviewRequest(action="approve", review_note="Approved"),
                    db=db,
                    current_user=hr,
                )
                assert rev["request_status"] == "approved"
                assert rev["worked_hours"] == 9.0
                assert rev["penalty_hours"] == 0.0

            # 3. 4th missed punch-out triggers automatic Half-Day (4.0h) salary deduction
            w4 = await warn_employee_missed_punch(
                attendance_id=atts[3].id,
                payload=WarnRequest(note="4th time this month"),
                db=db,
                current_user=hr,
            )
            assert w4["warning_count_in_month"] == 4
            assert w4["penalty_applied"] is True
            assert w4["penalty_hours"] == 4.0

            # Attempting a 4th fix request is blocked because 3/3 fixes used and 4th strike penalized
            with pytest.raises(HTTPException) as exc_fix4:
                await request_punch_out_fix(
                    attendance_id=atts[3].id,
                    payload=FixRequestCreate(out_time="18:30", reason="Forgot again"),
                    db=db,
                    current_user=emp,
                )
            assert exc_fix4.value.status_code == 400

            # Employee /my endpoint and attendance report reflect counts, per-day badges, and 4h deduction
            my_data = await get_my_missed_punches(month=month_str, db=db, current_user=emp)
            assert my_data["warnings_count"] == 4
            assert my_data["approved_fixes_count"] == 3
            assert my_data["remaining_fixes"] == 0
            assert my_data["penalties_count"] == 1

            rep = await compute_employee_monthly_report(db, emp, base_year, base_month)
            assert rep["missed_punch_warnings_count"] == 4
            assert rep["missed_punch_fixes_count"] == 3
            assert rep["total_penalty_hours"] == 4.0
            day_map = {d["date"]: d for d in rep["days"]}
            assert day_map[d1.isoformat()]["missed_punch_warning_no"] == 1
            assert day_map[d1.isoformat()]["payable_hours"] == 8.0
            assert day_map[d4.isoformat()]["missed_punch_warning_no"] == 4
            assert day_map[d4.isoformat()]["penalty_hours"] == 4.0
            # Day 4 baseline settled at 18:30 -> 8h (with 1h default lunch) minus 4h penalty = 4.0h payable
            assert day_map[d4.isoformat()]["payable_hours"] == 4.0

        await engine.dispose()

    asyncio.run(_run())




def test_sync_state_and_auto_bump_middleware():
    import asyncio
    from app.dependencies import get_current_user
    from app.models.user import User, UserRole
    from app.services.sync_service import bump_for_path, domains_for_path, get_sync_snapshot

    before = get_sync_snapshot()
    assert "boot_id" in before and before["seq"] >= 1
    assert set(["attendance", "leaves", "missed_punch", "tasks", "eod", "petty_cash", "reports", "notifications"]).issubset(
        before["domains"].keys()
    )

    assert domains_for_path("/api/leaves/5/approve") == ("leaves", "attendance", "reports", "notifications", "users")
    assert domains_for_path("/api/missed-punch/12/warn") == ("missed_punch", "attendance", "reports", "notifications")
    assert domains_for_path("/api/health") == ()

    bump_for_path("/api/leaves/5/approve")
    after = get_sync_snapshot()
    assert after["seq"] == before["seq"] + 1
    assert after["domains"]["leaves"] == before["domains"]["leaves"] + 1
    assert after["domains"]["reports"] == before["domains"]["reports"] + 1

    async def _run():
        fake_user = User(
            user_id=99,
            employee_id="SYNC_HR",
            login_user_name="sync_hr",
            user_name="Sync HR",
            user_email="sync_hr@example.com",
            user_pass="x",
            user_salt="s",
            user_type=UserRole.HR,
            user_status=1,
        )
        app.dependency_overrides[get_current_user] = lambda: fake_user
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                r = await client.get("/api/sync/state")
                assert r.status_code == 200
                body = r.json()
                assert body["seq"] >= after["seq"]
                assert body["domains"]["leaves"] >= after["domains"]["leaves"]
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    asyncio.run(_run())


def test_notification_mark_read_keeps_visible_updates_unread():
    import asyncio
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.user import User, UserRole
    from app.routers.notifications import list_notifications, mark_notification_read, unread_count
    from app.services.notification_service import create_notification

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            emp = User(
                employee_id="NOTIF_EMP",
                login_user_name="notif_emp",
                user_name="Notif User",
                user_email="notif_emp@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
            )
            db.add(emp)
            await db.flush()

            n = await create_notification(
                db,
                from_employee_id="HR_01",
                to_employee_id="NOTIF_EMP",
                notif_type="missed_punch_warning",
                title="Warning 1 of 3",
                message="Missed punch alert",
                reference_id=42,
            )
            await db.commit()

            uc1 = await unread_count(db=db, current_user=emp)
            assert uc1["unread_count"] == 1

            await mark_notification_read(notif_id=n.id, db=db, current_user=emp)
            uc2 = await unread_count(db=db, current_user=emp)
            assert uc2["unread_count"] == 0

            items = await list_notifications(db=db, current_user=emp)
            assert len(items) == 1
            assert items[0].is_read == 1
            assert items[0].reference_id == 42

        await engine.dispose()

    asyncio.run(_run())




def test_week_off_auto_absent_unpaid_leave_and_unified_labels():
    import asyncio
    from datetime import date, datetime, time
    from decimal import Decimal
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.attendance import Attendance
    from app.models.holiday import Holiday
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, update_settings
    from app.routers.attendance_manage import get_employee_month_grid
    from app.routers.leaves import approve_leave, reject_leave, submit_leave_request
    from app.schemas.leave import LeaveRequestCreate
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            admin = User(
                employee_id="ADM_WO",
                login_user_name="adm_wo",
                user_name="Admin WO",
                user_email="adm_wo@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
            )
            hr = User(
                employee_id="HR_WO",
                login_user_name="hr_wo",
                user_name="HR WO",
                user_email="hr_wo@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
            )
            emp = User(
                employee_id="EMP_WO",
                login_user_name="emp_wo",
                user_name="Worker WO",
                user_email="emp_wo@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                paid_leave_balance=Decimal("5.00"),
                joining_date=date(2026, 11, 1),
            )
            db.add_all([admin, hr, emp])
            # Public Holiday on Nov 26, 2026
            db.add(Holiday(holiday_date=date(2026, 11, 26), title="Founder Day", type="festival"))
            # Present day on Nov 2 (Mon)
            db.add(
                Attendance(
                    employee_id="EMP_WO",
                    att_date=date(2026, 11, 2),
                    in_time=datetime(2026, 11, 2, 9, 30, 0),
                    out_time=datetime(2026, 11, 2, 17, 30, 0),
                    worked_hours=8.0,
                )
            )
            await db.commit()

            # Ensure Sunday (6) is Week Off
            await update_settings(SettingsUpdate(week_off_days="6"), db=db, current_user=admin)

            # 1. Nov 3 (Tue): Approved PAID Leave -> "Leave" + "Paid", 8.0h
            lr_paid = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=date(2026, 11, 3),
                    to_date=date(2026, 11, 3),
                    leave_type="full",
                    is_paid=1,
                    reason="Family event",
                ),
                db=db,
                current_user=emp,
            )
            await approve_leave(leave_id=lr_paid.id, db=db, current_user=hr)

            # 2. Nov 4 (Wed): Approved UNPAID Leave -> "Leave" + "Unpaid", 0h (NOT Absent)
            lr_unpaid = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=date(2026, 11, 4),
                    to_date=date(2026, 11, 4),
                    leave_type="full",
                    is_paid=0,
                    reason="Personal errand",
                ),
                db=db,
                current_user=emp,
            )
            await approve_leave(leave_id=lr_unpaid.id, db=db, current_user=hr)

            # 3. Nov 5 (Thu): Rejected Leave (no punch) -> "Absent" ("Not Approved") + "Unpaid"
            lr_rej = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=date(2026, 11, 5),
                    to_date=date(2026, 11, 5),
                    leave_type="full",
                    is_paid=1,
                    reason="Unapproved off",
                ),
                db=db,
                current_user=emp,
            )
            await reject_leave(leave_id=lr_rej.id, db=db, current_user=hr)

            # 4. Nov 6 (Fri): Still Pending Leave (no punch) -> "Absent" ("Not Approved") + "Unpaid"
            await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=date(2026, 11, 6),
                    to_date=date(2026, 11, 6),
                    leave_type="full",
                    is_paid=1,
                    reason="Pending leave",
                ),
                db=db,
                current_user=emp,
            )

            # 5. Multi-day Paid Leave Sat Nov 14 -> Mon Nov 16 (spans Sunday Nov 15 Week Off):
            # Must ONLY deduct 2.0 paid days (not Sunday!) and keep Nov 15 as Week Off!
            lr_span = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=date(2026, 11, 14),
                    to_date=date(2026, 11, 16),
                    leave_type="full",
                    is_paid=1,
                    reason="Long weekend",
                ),
                db=db,
                current_user=emp,
            )
            await approve_leave(leave_id=lr_span.id, db=db, current_user=hr)
            await db.refresh(emp)
            assert float(emp.paid_leave_balance) == 2.0  # 5 - 1 (Nov 3) - 2 (Nov 14 & 16)

            # 6. Full-day leave strictly on Sunday (Nov 22) or Holiday (Nov 26) is blocked
            with pytest.raises(HTTPException) as exc_wo:
                await submit_leave_request(
                    payload=LeaveRequestCreate(
                        from_date=date(2026, 11, 22),
                        to_date=date(2026, 11, 22),
                        leave_type="full",
                        is_paid=1,
                        reason="Try leave on Sunday",
                    ),
                    db=db,
                    current_user=emp,
                )
            assert exc_wo.value.status_code == 400

            rep = await compute_employee_monthly_report(db, emp, 2026, 11)
            day_map = {d["date"]: d for d in rep["days"]}

            # Verify Week Off (5 Sundays in Nov 2026: 1, 8, 15, 22, 29) -> Paid + 8h each
            assert rep["week_off_days"] == 5
            assert day_map["2026-11-01"]["status_label"] == "Week Off"
            assert day_map["2026-11-01"]["pay_label"] == "Paid"
            assert day_map["2026-11-01"]["payable_hours"] == 8.0
            assert day_map["2026-11-15"]["status_label"] == "Week Off"

            # Verify Holiday -> Holiday + Paid + 8h
            assert rep["holiday_days"] == 1
            assert day_map["2026-11-26"]["status_label"] == "Holiday"
            assert day_map["2026-11-26"]["pay_label"] == "Paid"
            assert day_map["2026-11-26"]["payable_hours"] == 8.0

            # Verify Present (Nov 2)
            assert day_map["2026-11-02"]["status_label"] == "Present"
            assert day_map["2026-11-02"]["pay_label"] == "Paid"
            assert day_map["2026-11-02"]["payable_hours"] == 8.0

            # Verify Approved Paid Leave (Nov 3)
            assert day_map["2026-11-03"]["status_label"] == "Leave"
            assert day_map["2026-11-03"]["pay_label"] == "Paid"
            assert day_map["2026-11-03"]["payable_hours"] == 8.0

            # Verify Approved Unpaid Leave (Nov 4) -> Leave (Unpaid), NOT Absent
            assert day_map["2026-11-04"]["status_label"] == "Leave"
            assert day_map["2026-11-04"]["pay_label"] == "Unpaid"
            assert day_map["2026-11-04"]["is_absent"] is False
            assert day_map["2026-11-04"]["payable_hours"] == 0.0
            assert rep["unpaid_leave_days"] == 1.0

            # Verify Rejected / Pending / Not-Informed Absences
            assert day_map["2026-11-05"]["status_label"] == "Absent"
            assert day_map["2026-11-05"]["status_reason"] == "Not Approved"
            assert day_map["2026-11-06"]["status_label"] == "Absent"
            assert day_map["2026-11-06"]["status_reason"] == "Not Approved"
            assert day_map["2026-11-07"]["status_label"] == "Absent"
            assert day_map["2026-11-07"]["status_reason"] == "Not Informed"
            assert day_map["2026-11-07"]["pay_label"] == "Unpaid"

            # Verify Payable Hours & Salary include Present (8) + Paid Leaves (3*8=24) + Week Offs (5*8=40) + Holiday (8) = 80h -> Rs 10,000
            assert rep["total_payable_hours"] == 80.0
            assert rep["total_salary"] == 10000

            # Verify Admin Manage Grid returns identical classification
            grid = await get_employee_month_grid(
                employee_id="EMP_WO", month="2026-11", db=db, current_user=admin
            )
            grid_map = {g["date"]: g for g in grid["days"]}
            for d_str in ("2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-07", "2026-11-26"):
                assert grid_map[d_str]["status_label"] == day_map[d_str]["status_label"]
                assert grid_map[d_str]["pay_label"] == day_map[d_str]["pay_label"]

            # 7. Default Sat & Sun ("5,6") treats BOTH Saturday and Sunday as Week Off (Paid)
            await update_settings(SettingsUpdate(week_off_days="5,6"), db=db, current_user=admin)
            rep_sat_sun = await compute_employee_monthly_report(db, emp, 2026, 11)
            day_map_2 = {d["date"]: d for d in rep_sat_sun["days"]}
            # Nov 2026 has 4 Saturdays + 5 Sundays = 9 Week Offs (Sat Nov 7 & Nov 14 become Week Off Paid)
            assert rep_sat_sun["week_off_days"] == 9
            assert day_map_2["2026-11-07"]["status_label"] == "Week Off"
            assert day_map_2["2026-11-07"]["pay_label"] == "Paid"
            assert day_map_2["2026-11-07"]["payable_hours"] == 8.0
            assert day_map_2["2026-11-01"]["status_label"] == "Week Off"

        await engine.dispose()

    asyncio.run(_run())




def test_mixed_paid_unpaid_multi_day_leave_and_off_day_block():
    import asyncio
    from datetime import date
    from decimal import Decimal
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.holiday import Holiday
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, update_settings
    from app.routers.leaves import approve_leave, preview_leave_plan, submit_leave_request
    from app.schemas.leave import LeaveRequestCreate
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            admin = User(
                employee_id="ADM_MX",
                login_user_name="adm_mx",
                user_name="Admin MX",
                user_email="adm_mx@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
            )
            hr = User(
                employee_id="HR_MX",
                login_user_name="hr_mx",
                user_name="HR MX",
                user_email="hr_mx@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
            )
            emp = User(
                employee_id="EMP_MX",
                login_user_name="emp_mx",
                user_name="Mixed Worker",
                user_email="emp_mx@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                paid_leave_balance=Decimal("1.00"),
                joining_date=date(2026, 12, 1),
            )
            db.add_all([admin, hr, emp])
            db.add(Holiday(holiday_date=date(2026, 12, 11), title="Founders Feast", type="festival"))
            await db.commit()

            # Ensure Sat & Sun (5,6) are Week Offs
            await update_settings(SettingsUpdate(week_off_days="5,6"), db=db, current_user=admin)

            # 1. Applying strictly on Sat (2026-12-05), Sun (2026-12-06), or Holiday (2026-12-11) must fail for full/half/short
            for off_day, ltype in [
                (date(2026, 12, 5), "full"),
                (date(2026, 12, 6), "half"),
                (date(2026, 12, 11), "short"),
            ]:
                with pytest.raises(HTTPException) as exc_off:
                    await submit_leave_request(
                        payload=LeaveRequestCreate(
                            from_date=off_day,
                            to_date=off_day,
                            leave_type=ltype,
                            half_slot="first_half" if ltype == "half" else None,
                            short_start_time="14:00" if ltype == "short" else None,
                            short_end_time="16:00" if ltype == "short" else None,
                            short_hours=2.0 if ltype == "short" else None,
                            is_paid=1,
                            reason="Should fail on off day",
                        ),
                        db=db,
                        current_user=emp,
                    )
                assert exc_off.value.status_code == 400

            # 2. Live Preview for 2026-12-05 (Sat) to 2026-12-10 (Thu) with 1.0 Paid balance:
            #    Calendar days = 6, Sat+Sun skipped = 2, Working days = 4 -> 1.0 Paid + 3.0 Unpaid
            prev = await preview_leave_plan(
                from_date=date(2026, 12, 5),
                to_date=date(2026, 12, 10),
                leave_type="full",
                is_paid=1,
                short_hours=0.0,
                employee_id=None,
                db=db,
                current_user=emp,
            )
            assert prev["can_submit"] is True
            assert prev["total_calendar_days"] == 6
            assert prev["working_days_count"] == 4
            assert len(prev["excluded_off_dates"]) == 2
            assert prev["paid_days_used"] == 1.0
            assert prev["unpaid_days_count"] == 3.0
            assert prev["remaining_balance_after"] == 0.0

            # 3. Submit & Approve mixed Paid + Unpaid leave across 2026-12-05..2026-12-10
            lr = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=date(2026, 12, 5),
                    to_date=date(2026, 12, 10),
                    leave_type="full",
                    is_paid=1,
                    reason="Outstation trip",
                ),
                db=db,
                current_user=emp,
            )
            await approve_leave(leave_id=lr.id, db=db, current_user=hr)
            await db.refresh(emp)
            assert float(emp.paid_leave_balance) == 0.0

            # 4. Verify real attendance classification & salary pay for Dec 5..11
            rep = await compute_employee_monthly_report(db, emp, 2026, 12)
            day_map = {d["date"]: d for d in rep["days"]}

            # Sat Dec 5 & Sun Dec 6 remain Week Off • Paid (NOT converted to Leave; 0h until that weekend date arrives)
            assert day_map["2026-12-05"]["status_label"] == "Week Off"
            assert day_map["2026-12-05"]["pay_label"] == "Paid"
            assert day_map["2026-12-05"]["payable_hours"] == (8.0 if date(2026, 12, 5) <= date.today() else 0.0)
            assert day_map["2026-12-06"]["status_label"] == "Week Off"
            assert day_map["2026-12-06"]["pay_label"] == "Paid"
            assert day_map["2026-12-06"]["payable_hours"] == (8.0 if date(2026, 12, 6) <= date.today() else 0.0)

            # Mon Dec 7 -> Leave • Paid (8h)
            assert day_map["2026-12-07"]["status_label"] == "Leave"
            assert day_map["2026-12-07"]["pay_label"] == "Paid"
            assert day_map["2026-12-07"]["payable_hours"] == 8.0

            # Tue Dec 8, Wed Dec 9, Thu Dec 10 -> Leave • Unpaid (0h, is_absent=False)
            for unpaid_d in ("2026-12-08", "2026-12-09", "2026-12-10"):
                assert day_map[unpaid_d]["status_label"] == "Leave"
                assert day_map[unpaid_d]["pay_label"] == "Unpaid"
                assert day_map[unpaid_d]["payable_hours"] == 0.0
                assert day_map[unpaid_d]["is_absent"] is False

            # Fri Dec 11 -> Holiday • Paid (0h until that holiday date arrives, then 8h)
            hol_arrived = date(2026, 12, 11) <= date.today()
            assert day_map["2026-12-11"]["status_label"] == "Holiday"
            assert day_map["2026-12-11"]["pay_label"] == "Paid"
            assert day_map["2026-12-11"]["payable_hours"] == (8.0 if hol_arrived else 0.0)
            assert rep["unpaid_leave_days"] == 3.0
            assert rep["paid_leave_days"] == 1.0
            assert rep["holiday_days"] == (1 if hol_arrived else 0)
            expected_wo_passed = sum(
                1 for d in range(1, 32)
                if date(2026, 12, d) <= date.today() and date(2026, 12, d).weekday() in (5, 6)
            )
            assert rep["week_off_days"] == expected_wo_passed
            assert rep["total_payable_hours"] == (expected_wo_passed * 8.0) + (8.0 if hol_arrived else 0.0) + 8.0

        await engine.dispose()

    asyncio.run(_run())




def test_admin_productive_hours_unpaid_buffer_and_real_ot():
    import asyncio
    from datetime import date, datetime
    from decimal import Decimal
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.attendance import Attendance
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, update_settings
    from app.services.attendance_service import compute_attendance_hours
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            admin = User(
                employee_id="ADM_OT",
                login_user_name="adm_ot",
                user_name="Admin OT",
                user_email="adm_ot@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
            )
            emp = User(
                employee_id="EMP_OT",
                login_user_name="emp_ot",
                user_name="Worker OT",
                user_email="emp_ot@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                joining_date=date(2026, 11, 1),
            )
            db.add_all([admin, emp])
            await db.commit()

            # Configure 8h productive + 1h unpaid OT buffer (week_off_days=none to isolate shift days)
            await update_settings(
                SettingsUpdate(total_productive_hours=8.0, ot_buffer_hours=1.0, week_off_days="none"),
                db=db,
                current_user=admin,
            )

            # Day 1 (Nov 2): 6.2h stay (no break subtracted) -> 6.2h payable
            a1 = Attendance(
                employee_id="EMP_OT",
                att_date=date(2026, 11, 2),
                in_time=datetime(2026, 11, 2, 9, 30, 0),
            )
            compute_attendance_hours(a1, datetime(2026, 11, 2, 15, 42, 0), 8.0, ot_buffer_hours=1.0)

            # Day 2 (Nov 3): 10.0h stay (8h + 1h break + 1h buffer) -> 0h OT, 8.0h payable
            a2 = Attendance(
                employee_id="EMP_OT",
                att_date=date(2026, 11, 3),
                in_time=datetime(2026, 11, 3, 9, 30, 0),
            )
            compute_attendance_hours(a2, datetime(2026, 11, 3, 19, 30, 0), 8.0, ot_buffer_hours=1.0)

            # Day 3 (Nov 4): 10.5h stay (8h + 1h break + 1h buffer + 0.5h OT) -> 0.5h OT, 8.5h payable
            a3 = Attendance(
                employee_id="EMP_OT",
                att_date=date(2026, 11, 4),
                in_time=datetime(2026, 11, 4, 9, 30, 0),
            )
            compute_attendance_hours(a3, datetime(2026, 11, 4, 20, 0, 0), 8.0, ot_buffer_hours=1.0)

            # Day 4 (Nov 5): 11.0h stay (8h + 1h break + 1h buffer + 1.0h OT) -> 1.0h OT, 9.0h payable
            a4 = Attendance(
                employee_id="EMP_OT",
                att_date=date(2026, 11, 5),
                in_time=datetime(2026, 11, 5, 9, 30, 0),
            )
            compute_attendance_hours(a4, datetime(2026, 11, 5, 20, 30, 0), 8.0, ot_buffer_hours=1.0)

            # Day 5 (Nov 6): Paid Half Leave (4h) + 4.5h worked -> 8.0h payable
            a5 = Attendance(
                employee_id="EMP_OT",
                att_date=date(2026, 11, 6),
                in_time=datetime(2026, 11, 6, 9, 30, 0),
                is_paid_leave=1,
                leave_duration="half",
                half_slot="second_half",
                leave_type="paid",
                leave_status="approved",
            )
            compute_attendance_hours(a5, datetime(2026, 11, 6, 14, 0, 0), 8.0, ot_buffer_hours=1.0)

            # Day 6 (Nov 7): Paid Short Leave (2h) + 6.2h stay (inside 1h break + 1h buffer) -> 8.0h payable
            a6 = Attendance(
                employee_id="EMP_OT",
                att_date=date(2026, 11, 7),
                in_time=datetime(2026, 11, 7, 9, 30, 0),
                is_paid_leave=1,
                leave_duration="short",
                short_leave_hours=2.0,
                leave_type="paid",
                leave_status="approved",
            )
            compute_attendance_hours(a6, datetime(2026, 11, 7, 15, 42, 0), 8.0, ot_buffer_hours=1.0)

            db.add_all([a1, a2, a3, a4, a5, a6])
            await db.commit()

            rep = await compute_employee_monthly_report(db, emp, 2026, 11)
            day_map = {d["date"]: d for d in rep["days"]}

            assert rep["target_productive_hours"] == 8.0
            assert rep["per_hour_salary"] == 125.0
            assert day_map["2026-11-02"]["payable_hours"] == 6.2
            assert day_map["2026-11-03"]["worked"] == 10.0
            assert day_map["2026-11-03"]["ot_hours"] == 0.0
            assert day_map["2026-11-03"]["payable_hours"] == 8.0
            assert day_map["2026-11-04"]["worked"] == 10.5
            assert day_map["2026-11-04"]["ot_hours"] == 0.5
            assert day_map["2026-11-04"]["payable_hours"] == 8.5
            assert day_map["2026-11-05"]["worked"] == 11.0
            assert day_map["2026-11-05"]["ot_hours"] == 1.0
            assert day_map["2026-11-05"]["payable_hours"] == 9.0
            assert day_map["2026-11-06"]["payable_hours"] == 8.0
            assert day_map["2026-11-07"]["payable_hours"] == 8.0

            # Now Admin changes Settings Target Productive Hours from 8.0 -> 7.0 (while emp.productive_time is still 8.00)
            await update_settings(
                SettingsUpdate(total_productive_hours=7.0, ot_buffer_hours=1.0, week_off_days="none"),
                db=db,
                current_user=admin,
            )
            emp2 = User(
                employee_id="EMP_7H",
                login_user_name="emp_7h",
                user_name="Seven Hour Worker",
                user_email="emp_7h@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                joining_date=date(2026, 11, 1),
            )
            db.add(emp2)
            # 9.0h stay - 1h fixed break = 8.0h net (7.0h Admin productive + 1.0h buffer) -> 0h OT, 7.0h payable = Rs 1,000
            b1 = Attendance(
                employee_id="EMP_7H",
                att_date=date(2026, 11, 2),
                in_time=datetime(2026, 11, 2, 9, 30, 0),
            )
            compute_attendance_hours(b1, datetime(2026, 11, 2, 18, 30, 0), 7.0, ot_buffer_hours=1.0)
            db.add(b1)
            await db.commit()

            rep7 = await compute_employee_monthly_report(db, emp2, 2026, 11)
            assert rep7["target_productive_hours"] == 7.0
            assert rep7["per_hour_salary"] == round(1000.0 / 7.0, 2)
            assert rep7["total_payable_hours"] == 7.0
            assert rep7["total_salary"] == 1000

            # Switching 8.75h net (9:30 -> 19:15 = 9.75h stay - 1h break) on Rs 28k/mo from 7.0h -> 8.0h must clear stale 0.75h OT
            emp28 = User(
                employee_id="EMP_28K",
                login_user_name="emp_28k",
                user_name="TwentyEight K",
                user_email="emp_28k@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("28000.00"),
                productive_time=Decimal("8.00"),
                joining_date=date(2026, 12, 1),
            )
            db.add(emp28)
            c1 = Attendance(
                employee_id="EMP_28K",
                att_date=date(2026, 12, 1),
                in_time=datetime(2026, 12, 1, 9, 30, 0),
                power2_minutes=15,
                power2_seconds=900,
                break_total_seconds=900,
            )
            compute_attendance_hours(c1, datetime(2026, 12, 1, 19, 15, 0), 7.0, ot_buffer_hours=1.0)
            assert float(c1.total_ot_hours) == 0.75  # stale OT while setting was 7.0
            db.add(c1)
            await db.commit()

            await update_settings(
                SettingsUpdate(total_productive_hours=8.0, ot_buffer_hours=1.0, week_off_days="none"),
                db=db,
                current_user=admin,
            )
            rep28 = await compute_employee_monthly_report(db, emp28, 2026, 12)
            assert rep28["per_hour_salary"] == 116.67
            assert rep28["total_ot"] == 0.0
            assert rep28["total_payable_hours"] == 8.0
            assert rep28["total_salary"] == 933

        await engine.dispose()

    asyncio.run(_run())




def test_admin_settings_exact_60_min_total_break():
    import asyncio
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, update_settings

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            admin = User(
                employee_id="ADM_BRK",
                login_user_name="adm_brk",
                user_name="Admin Break",
                user_email="adm_brk@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
            )
            db.add(admin)
            await db.commit()

            # Less than 60m -> rejected
            with pytest.raises(HTTPException) as exc_less:
                await update_settings(
                    SettingsUpdate(lunch_minutes=30, power1_minutes=15, power2_minutes=10),
                    db=db,
                    current_user=admin,
                )
            assert exc_less.value.status_code == 400

            # More than 60m -> rejected
            with pytest.raises(HTTPException) as exc_more:
                await update_settings(
                    SettingsUpdate(lunch_minutes=40, power1_minutes=15, power2_minutes=15),
                    db=db,
                    current_user=admin,
                )
            assert exc_more.value.status_code == 400

            # Negative -> rejected
            with pytest.raises(HTTPException) as exc_neg:
                await update_settings(
                    SettingsUpdate(lunch_minutes=65, power1_minutes=-5, power2_minutes=0),
                    db=db,
                    current_user=admin,
                )
            assert exc_neg.value.status_code == 400

            # Exact 60m split (e.g. 40 + 10 + 10 = 60, or 45 + 15 + 0 = 60) -> saved cleanly
            saved = await update_settings(
                SettingsUpdate(lunch_minutes=40, power1_minutes=10, power2_minutes=10),
                db=db,
                current_user=admin,
            )
            assert saved.lunch_minutes == 40
            assert saved.power1_minutes == 10
            assert saved.power2_minutes == 10

            saved_zero_slot = await update_settings(
                SettingsUpdate(lunch_minutes=45, power1_minutes=15, power2_minutes=0),
                db=db,
                current_user=admin,
            )
            assert saved_zero_slot.lunch_minutes == 45
            assert saved_zero_slot.power1_minutes == 15
            assert saved_zero_slot.power2_minutes == 0

        await engine.dispose()

    asyncio.run(_run())




def test_expired_break_auto_close_notification_and_missed_punch_recalc(monkeypatch):
    import asyncio
    from datetime import date, datetime, timedelta
    from decimal import Decimal
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.attendance import Attendance
    from app.models.notification import Notification
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, update_settings
    from app.routers.attendance import end_break, get_today_attendance, take_break, warn_break_ending
    from app.routers.missed_punch import FixRequestCreate, FixReviewRequest, request_punch_out_fix, review_fix_request, warn_employee_missed_punch, WarnRequest
    from app.schemas.attendance import BreakEndRequest, BreakRequest

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            hr = User(
                employee_id="HR_BR",
                login_user_name="hr_br",
                user_name="HR Break",
                user_email="hr_br@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
            )
            emp = User(
                employee_id="EMP_BR",
                login_user_name="emp_br",
                user_name="Break Worker",
                user_email="emp_br@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            db.add_all([hr, emp])
            await db.commit()

            await update_settings(
                SettingsUpdate(
                    total_productive_hours=8.0,
                    ot_buffer_hours=1.0,
                    break_unlock_mode="anytime",
                    lunch_minutes=30,
                    power1_minutes=15,
                    power2_minutes=15,
                    week_off_days="none",
                    office_latitude=28.6139,
                    office_longitude=77.2090,
                    office_radius_meters=50.0,
                    geofence_enabled=True,
                ),
                db=db,
                current_user=hr,
            )

            # Part A: Today break ends automatically + warn_ending & auto-close notifications fire cleanly
            today_d = date.today()
            att_today = Attendance(
                employee_id="EMP_BR",
                att_date=today_d,
                in_time=datetime.combine(today_d, datetime.strptime("09:30", "%H:%M").time()),
            )
            db.add(att_today)
            await db.commit()
            await db.refresh(att_today)

            t_start = datetime.combine(today_d, datetime.strptime("13:00", "%H:%M").time())
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_start)
            await take_break(
                payload=BreakRequest(break_type="lunch", latitude=28.6139, longitude=77.2090),
                db=db,
                current_user=emp,
            )

            # 45s before limit -> warn_ending saves 1 break_ending_soon notification
            t_warn = t_start + timedelta(minutes=29, seconds=15)
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_warn)
            w_res = await warn_break_ending(db=db, current_user=emp)
            assert w_res["notified"] is True
            w_dup = await warn_break_ending(db=db, current_user=emp)
            assert w_dup["notified"] is False

            # Past 30m limit (at +35m) -> get_today_attendance does NOT auto-close without office GPS
            t_expired = t_start + timedelta(minutes=35)
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_expired)
            today_res = await get_today_attendance(db=db, current_user=emp)
            assert today_res["auto_closed_break"] is None
            assert today_res["break_remaining_seconds"] == 0

            # Auto-close without office GPS leaves break open; auto-close inside office GPS closes at 30m (1800s)
            no_gps = await end_break(auto=True, db=db, current_user=emp)
            assert no_gps.active_break_type == "lunch"

            closed = await end_break(
                auto=True,
                payload=BreakEndRequest(latitude=28.6139, longitude=77.2090),
                db=db,
                current_user=emp,
            )
            assert closed.active_break_type is None
            assert closed.lunch_seconds == 1800

            # Idempotent auto-close call when already closed returns 200 without duplicating notification
            idem = await end_break(
                auto=True,
                payload=BreakEndRequest(latitude=28.6139, longitude=77.2090),
                db=db,
                current_user=emp,
            )
            assert idem.active_break_type is None

            notifs = (
                await db.execute(select(Notification).where(Notification.to_employee_id == "EMP_BR"))
            ).scalars().all()
            types = sorted(n.type for n in notifs)
            assert types == ["break_auto_closed", "break_ending_soon"]

            # Part B: Yesterday's scenario (12:17:51 IN, expired 15m Power 2 break, 18:30:00 OUT fix -> 6.20h stay - 1.00h fixed break = 5.20h)
            yest = today_d - timedelta(days=1)
            att_yest = Attendance(
                employee_id="EMP_BR",
                att_date=yest,
                in_time=datetime.combine(yest, datetime.strptime("12:17:51", "%H:%M:%S").time()),
                active_break_type="power2",
                break_started_at=datetime.combine(yest, datetime.strptime("15:13:25", "%H:%M:%S").time()),
                break_ended_at=datetime.combine(yest, datetime.strptime("15:28:25", "%H:%M:%S").time()),
            )
            db.add(att_yest)
            await db.commit()
            await db.refresh(att_yest)

            await warn_employee_missed_punch(
                attendance_id=att_yest.id,
                payload=WarnRequest(note="Forgot punch out"),
                db=db,
                current_user=hr,
            )
            fix = await request_punch_out_fix(
                attendance_id=att_yest.id,
                payload=FixRequestCreate(out_time="18:30", reason="Left site"),
                db=db,
                current_user=emp,
            )
            rev = await review_fix_request(
                log_id=fix["log_id"],
                payload=FixReviewRequest(action="approve", review_note="Approved"),
                db=db,
                current_user=hr,
            )
            assert rev["worked_hours"] == 5.95
            await db.refresh(att_yest)
            assert att_yest.active_break_type is None
            assert att_yest.power2_seconds == 900
            assert att_yest.worked_hours == 5.95
            assert att_yest.productive_hours == 5.95

        await engine.dispose()

    asyncio.run(_run())




def test_fixed_1h_break_half_day_breaks_and_short_leave_windows(monkeypatch):
    import asyncio
    from datetime import date, datetime, time, timedelta
    from decimal import Decimal
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.attendance import Attendance
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, update_settings
    from app.routers.attendance import end_break, get_today_attendance, take_break
    from app.routers.leaves import approve_leave, preview_leave_plan, submit_leave_request
    from app.schemas.attendance import BreakEndRequest, BreakRequest
    from app.schemas.leave import LeaveRequestCreate
    from app.services.attendance_service import compute_attendance_hours
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            hr = User(
                employee_id="HR_FX",
                login_user_name="hr_fx",
                user_name="HR Fixed",
                user_email="hr_fx@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
            )
            emp = User(
                employee_id="EMP_28K_FX",
                login_user_name="emp_28k_fx",
                user_name="Bhaskar Fixed",
                user_email="emp_28k_fx@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("28000.00"),
                productive_time=Decimal("8.00"),
                paid_leave_balance=Decimal("2.00"),
                joining_date=date(2026, 12, 1),
            )
            db.add_all([hr, emp])
            await db.commit()

            await update_settings(
                SettingsUpdate(
                    total_productive_hours=8.0,
                    ot_buffer_hours=1.0,
                    lunch_minutes=30,
                    power1_minutes=15,
                    power2_minutes=15,
                    break_unlock_mode="anytime",
                    week_off_days="none",
                ),
                db=db,
                current_user=hr,
            )

            # 1. Fixed 8h productive basis (breaks NEVER subtracted from IN->OUT stay):
            # - 09:30 -> 18:30 (9h stay, 0m or 15m break) => 9.0h worked, capped at 8.0h productive, 0h OT, Rs 933
            # - 11:42 -> 18:30 (6.80h stay, 20m 49s break) => 6.80h worked & payable, Rs 793 (NOT 5.8h!)
            a_zero_brk = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 1),
                in_time=datetime(2026, 12, 1, 9, 30, 0),
            )
            compute_attendance_hours(a_zero_brk, datetime(2026, 12, 1, 18, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
            a_15m_brk = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 2),
                in_time=datetime(2026, 12, 2, 11, 42, 0),
                power1_seconds=349,
                power2_minutes=15,
                power2_seconds=900,
                break_total_seconds=1249,
            )
            compute_attendance_hours(a_15m_brk, datetime(2026, 12, 2, 18, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
            # - 09:30 -> 19:30 (10h stay = 8h prod + 1h break + 1h buffer -> 0h OT, 8.0h payable)
            a_buf = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 3),
                in_time=datetime(2026, 12, 3, 9, 30, 0),
            )
            compute_attendance_hours(a_buf, datetime(2026, 12, 3, 19, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
            # - 09:30 -> 20:30 (11h stay = 8h prod + 1h break + 1h buffer + 1h OT -> 9.0h payable)
            a_ot = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 4),
                in_time=datetime(2026, 12, 4, 9, 30, 0),
            )
            compute_attendance_hours(a_ot, datetime(2026, 12, 4, 20, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)

            # 2. Unpaid Half Day (1st half off, 2nd half worked):
            # - Working 5.0h (4h + 1h buffer) => 4.0h payable, 0h OT, Rs 467
            a_hd_5h = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 5),
                in_time=datetime(2026, 12, 5, 13, 30, 0),
                is_paid_leave=0,
                leave_duration="half",
                half_slot="first_half",
                leave_type="unpaid",
                leave_status="approved",
                power2_minutes=15,
                power2_seconds=900,
                break_total_seconds=900,
            )
            compute_attendance_hours(a_hd_5h, datetime(2026, 12, 5, 18, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
            # - Working 6.0h (4h + 1h buffer + 1h OT) => 5.0h payable (4h reg + 1h OT)
            a_hd_6h = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 6),
                in_time=datetime(2026, 12, 6, 13, 30, 0),
                is_paid_leave=0,
                leave_duration="half",
                half_slot="first_half",
                leave_type="unpaid",
                leave_status="approved",
            )
            compute_attendance_hours(a_hd_6h, datetime(2026, 12, 6, 19, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)

            # 3. Short Leave 09:30-10:30 (1h) Paid vs Unpaid with 11:30->18:30 (7.0h worked):
            a_sl_paid = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 7),
                in_time=datetime(2026, 12, 7, 11, 30, 0),
                is_paid_leave=1,
                leave_duration="short",
                short_start_time="09:30",
                short_end_time="10:30",
                short_leave_hours=1.0,
                leave_type="paid",
                leave_status="approved",
            )
            compute_attendance_hours(a_sl_paid, datetime(2026, 12, 7, 18, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
            a_sl_unpaid = Attendance(
                employee_id="EMP_28K_FX",
                att_date=date(2026, 12, 8),
                in_time=datetime(2026, 12, 8, 11, 30, 0),
                is_paid_leave=0,
                leave_duration="short",
                short_start_time="09:30",
                short_end_time="10:30",
                short_leave_hours=1.0,
                leave_type="unpaid",
                leave_status="approved",
            )
            compute_attendance_hours(a_sl_unpaid, datetime(2026, 12, 8, 18, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)

            db.add_all([a_zero_brk, a_15m_brk, a_buf, a_ot, a_hd_5h, a_hd_6h, a_sl_paid, a_sl_unpaid])
            await db.commit()

            rep = await compute_employee_monthly_report(db, emp, 2026, 12)
            by_d = {d["date"]: d for d in rep["days"]}
            rate = rep["per_hour_salary"]
            assert by_d["2026-12-01"]["worked"] == 9.0
            assert by_d["2026-12-01"]["payable_hours"] == 8.0
            assert round(by_d["2026-12-01"]["payable_hours"] * rate) == 933
            assert by_d["2026-12-02"]["worked"] == 6.45
            assert by_d["2026-12-02"]["payable_hours"] == 6.45
            assert round(by_d["2026-12-02"]["payable_hours"] * rate) == 753
            assert by_d["2026-12-03"]["ot_hours"] == 0.0
            assert by_d["2026-12-03"]["payable_hours"] == 8.0
            assert by_d["2026-12-04"]["ot_hours"] == 1.0
            assert by_d["2026-12-04"]["payable_hours"] == 9.0
            assert by_d["2026-12-05"]["worked"] == 5.0
            assert by_d["2026-12-05"]["ot_hours"] == 0.0
            assert by_d["2026-12-05"]["payable_hours"] == 4.0
            assert round(by_d["2026-12-05"]["payable_hours"] * rate) == 467
            assert by_d["2026-12-06"]["ot_hours"] == 1.0
            assert by_d["2026-12-06"]["payable_hours"] == 5.0
            assert by_d["2026-12-07"]["worked"] == 7.0
            assert by_d["2026-12-07"]["payable_hours"] == 8.0
            assert round(by_d["2026-12-07"]["payable_hours"] * rate) == 933
            assert by_d["2026-12-08"]["worked"] == 7.0
            assert by_d["2026-12-08"]["payable_hours"] == 7.0
            assert round(by_d["2026-12-08"]["payable_hours"] * rate) == 817

            # 4. Short leave timing enforcement (mid-shift 14:00-16:00 rejected; 09:30-11:30 allowed)
            bad_prev = await preview_leave_plan(
                from_date=date(2026, 12, 10),
                to_date=date(2026, 12, 10),
                leave_type="short",
                is_paid=1,
                short_hours=2.0,
                short_start_time="14:00",
                short_end_time="16:00",
                employee_id=None,
                db=db,
                current_user=emp,
            )
            assert bad_prev["can_submit"] is False
            with pytest.raises(HTTPException) as exc_mid:
                await submit_leave_request(
                    LeaveRequestCreate(
                        from_date=date(2026, 12, 10),
                        to_date=date(2026, 12, 10),
                        reason="Mid shift invalid",
                        leave_type="short",
                        short_start_time="14:00",
                        short_end_time="16:00",
                        is_paid=1,
                    ),
                    db=db,
                    current_user=emp,
                )
            assert exc_mid.value.status_code == 400

            good_sl = await submit_leave_request(
                LeaveRequestCreate(
                    from_date=date(2026, 12, 10),
                    to_date=date(2026, 12, 10),
                    reason="Morning dentist",
                    leave_type="short",
                    short_start_time="09:30",
                    short_end_time="11:30",
                    is_paid=1,
                ),
                db=db,
                current_user=emp,
            )
            assert good_sl.short_hours == 2.0

            # 5. Half-Day break allowance on today's attendance:
            # - 1st half leave -> 2nd half working -> only power2 allowed
            emp_hd = User(
                employee_id="EMP_HD_BRK",
                login_user_name="emp_hd_brk",
                user_name="Half Break Emp",
                user_email="emp_hd_brk@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("28000.00"),
                productive_time=Decimal("8.00"),
            )
            db.add(emp_hd)
            today_d = date.today()
            att_hd = Attendance(
                employee_id="EMP_HD_BRK",
                att_date=today_d,
                in_time=datetime.combine(today_d, time(14, 0, 0)),
                leave_status="approved",
                leave_duration="half",
                half_slot="first_half",
                leave_type="paid",
                is_paid_leave=1,
            )
            db.add(att_hd)
            await db.commit()

            t_brk = datetime.combine(today_d, time(16, 0, 0))
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_brk)
            today_hd = await get_today_attendance(db=db, current_user=emp_hd)
            assert today_hd["break_summary"]["allowed_breaks"] == ["power2"]
            assert today_hd["break_summary"]["slots"]["lunch"]["allowed"] is False
            assert today_hd["break_summary"]["slots"]["power2"]["allowed"] is True

            with pytest.raises(HTTPException) as exc_lunch:
                await take_break(payload=BreakRequest(break_type="lunch"), db=db, current_user=emp_hd)
            assert exc_lunch.value.status_code == 400

            started_p2 = await take_break(payload=BreakRequest(break_type="power2"), db=db, current_user=emp_hd)
            assert started_p2.active_break_type == "power2"
            await end_break(auto=False, db=db, current_user=emp_hd)

            # - 2nd half leave -> 1st half working -> ALL breaks blocked
            att_hd.half_slot = "second_half"
            await db.commit()
            with pytest.raises(HTTPException) as exc_hd_all:
                await take_break(payload=BreakRequest(break_type="power1"), db=db, current_user=emp_hd)
            assert exc_hd_all.value.status_code == 400

        await engine.dispose()

    asyncio.run(_run())




def test_admin_configured_half_day_timings_hours_and_breaks(monkeypatch):
    import asyncio
    from datetime import date, datetime, time, timedelta
    from decimal import Decimal
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.attendance import Attendance
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, get_current_app_settings, update_settings
    from app.routers.attendance import end_break, get_today_attendance, take_break
    from app.schemas.attendance import BreakEndRequest, BreakRequest
    from app.services.attendance_service import compute_attendance_hours
    from app.services.salary_service import compute_employee_monthly_report

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            admin = User(
                employee_id="ADM_HD",
                login_user_name="adm_hd",
                user_name="Admin HalfDay",
                user_email="adm_hd@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
            )
            emp1 = User(
                employee_id="EMP_HD_C1",
                login_user_name="emp_hd_c1",
                user_name="Morning Half Worker",
                user_email="emp_hd_c1@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                joining_date=date(2026, 12, 1),
            )
            emp2 = User(
                employee_id="EMP_HD_C2",
                login_user_name="emp_hd_c2",
                user_name="Afternoon Half Worker",
                user_email="emp_hd_c2@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                joining_date=date(2026, 12, 1),
            )
            db.add_all([admin, emp1, emp2])
            await db.commit()

            # Reject invalid timing (end <= start)
            with pytest.raises(HTTPException) as exc_bad_t:
                await update_settings(
                    SettingsUpdate(
                        half_first_start_time="14:00",
                        half_first_end_time="13:00",
                        week_off_days="none",
                    ),
                    db=db,
                    current_user=admin,
                )
            assert exc_bad_t.value.status_code == 400

            # Admin customizes:
            # - 1st Half Work: 09:30 -> 14:00, 4.5h required, ONLY Power Break 1 allowed
            # - 2nd Half Work: 15:00 -> 18:30, 3.5h required, Lunch + Power Break 2 allowed
            await update_settings(
                SettingsUpdate(
                    total_productive_hours=8.0,
                    ot_buffer_hours=1.0,
                    lunch_minutes=30,
                    power1_minutes=15,
                    power2_minutes=15,
                    break_unlock_mode="anytime",
                    week_off_days="none",
                    half_first_work_hours=4.5,
                    half_first_start_time="09:30",
                    half_first_end_time="14:00",
                    half_first_allowed_breaks="power1",
                    half_second_work_hours=3.5,
                    half_second_start_time="15:00",
                    half_second_end_time="18:30",
                    half_second_allowed_breaks="lunch,power2",
                ),
                db=db,
                current_user=admin,
            )

            cur_cfg = await get_current_app_settings(db=db, current_user=emp1)
            assert cur_cfg["half_first_work_hours"] == 4.5
            assert cur_cfg["half_first_allowed_breaks_list"] == ["power1"]
            assert cur_cfg["half_second_work_hours"] == 3.5
            assert cur_cfg["half_second_allowed_breaks_list"] == ["lunch", "power2"]

            from app.services.settings_service import get_or_create_settings
            app_cfg = await get_or_create_settings(db)

            # Emp1 (1st Half working = second_half leave):
            # - Day 1 (Paid): works 4.5h -> +3.5h paid leave = 8.0h payable
            d1 = Attendance(
                employee_id="EMP_HD_C1",
                att_date=date(2026, 12, 1),
                in_time=datetime(2026, 12, 1, 9, 30, 0),
                is_paid_leave=1,
                leave_duration="half",
                half_slot="second_half",
                leave_type="paid",
                leave_status="approved",
            )
            compute_attendance_hours(d1, datetime(2026, 12, 1, 14, 0, 0), 8.0, ot_buffer_hours=1.0, app_cfg=app_cfg)
            # - Day 2 (Unpaid): works 5.0h (4.5h + 0.5h inside 1h OT buffer) -> 4.5h payable, 0h OT
            d2 = Attendance(
                employee_id="EMP_HD_C1",
                att_date=date(2026, 12, 2),
                in_time=datetime(2026, 12, 2, 9, 30, 0),
                is_paid_leave=0,
                leave_duration="half",
                half_slot="second_half",
                leave_type="unpaid",
                leave_status="approved",
            )
            compute_attendance_hours(d2, datetime(2026, 12, 2, 14, 30, 0), 8.0, ot_buffer_hours=1.0, app_cfg=app_cfg)
            # - Day 3 (Unpaid): works 6.5h (4.5h + 1h buffer + 1.0h OT) -> 5.5h payable
            d3 = Attendance(
                employee_id="EMP_HD_C1",
                att_date=date(2026, 12, 3),
                in_time=datetime(2026, 12, 3, 9, 30, 0),
                is_paid_leave=0,
                leave_duration="half",
                half_slot="second_half",
                leave_type="unpaid",
                leave_status="approved",
            )
            compute_attendance_hours(d3, datetime(2026, 12, 3, 16, 0, 0), 8.0, ot_buffer_hours=1.0, app_cfg=app_cfg)

            db.add_all([d1, d2, d3])
            await db.commit()

            rep1 = await compute_employee_monthly_report(db, emp1, 2026, 12)
            by1 = {d["date"]: d for d in rep1["days"]}
            assert by1["2026-12-01"]["payable_hours"] == 8.0
            assert by1["2026-12-02"]["worked"] == 5.0
            assert by1["2026-12-02"]["ot_hours"] == 0.0
            assert by1["2026-12-02"]["payable_hours"] == 4.5
            assert by1["2026-12-03"]["ot_hours"] == 1.0
            assert by1["2026-12-03"]["payable_hours"] == 5.5

            # Live Half-Day Break enforcement follows Admin checkboxes:
            emp_live_m = User(
                employee_id="EMP_HD_L1",
                login_user_name="emp_hd_l1",
                user_name="Live Morning Half",
                user_email="emp_hd_l1@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            db.add(emp_live_m)
            today_d = date.today()
            att_m = Attendance(
                employee_id="EMP_HD_L1",
                att_date=today_d,
                in_time=datetime.combine(today_d, time(9, 30, 0)),
                leave_status="approved",
                leave_duration="half",
                half_slot="second_half",
                leave_type="paid",
                is_paid_leave=1,
            )
            att_a = Attendance(
                employee_id="EMP_HD_C2",
                att_date=today_d,
                in_time=datetime.combine(today_d, time(15, 0, 0)),
                leave_status="approved",
                leave_duration="half",
                half_slot="first_half",
                leave_type="paid",
                is_paid_leave=1,
            )
            db.add_all([att_m, att_a])
            await db.commit()

            t_m = datetime.combine(today_d, time(11, 30, 0))
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_m)
            # Emp1 (1st Half): power1 allowed, lunch blocked
            assert (await get_today_attendance(db=db, current_user=emp_live_m))["break_summary"]["allowed_breaks"] == ["power1"]
            with pytest.raises(HTTPException):
                await take_break(payload=BreakRequest(break_type="lunch"), db=db, current_user=emp_live_m)
            p1_res = await take_break(payload=BreakRequest(break_type="power1"), db=db, current_user=emp_live_m)
            assert p1_res.active_break_type == "power1"
            await end_break(auto=False, db=db, current_user=emp_live_m)

            # Emp2 (2nd Half): lunch & power2 allowed (power1 blocked), with 3.5h work target (+4.5h Paid Leave = 8.0h)
            t_a = datetime.combine(today_d, time(16, 0, 0))
            monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_a)
            assert (await get_today_attendance(db=db, current_user=emp2))["break_summary"]["allowed_breaks"] == ["lunch", "power2"]
            with pytest.raises(HTTPException):
                await take_break(payload=BreakRequest(break_type="power1"), db=db, current_user=emp2)
            l_res = await take_break(payload=BreakRequest(break_type="lunch"), db=db, current_user=emp2)
            assert l_res.active_break_type == "lunch"
            await end_break(auto=False, db=db, current_user=emp2)

        await engine.dispose()

    asyncio.run(_run())




def test_half_day_buffer_short_leave_cover_per_user_and_hr(monkeypatch):
    import asyncio
    from datetime import date, datetime, time, timedelta
    from decimal import Decimal
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.attendance import Attendance
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, get_current_app_settings, update_settings
    from app.routers.attendance import get_today_attendance, mark_out
    from app.routers.users import update_user
    from app.schemas.attendance import MarkInRequest
    from app.schemas.user import UserUpdate
    from app.services.attendance_service import compute_attendance_hours
    from app.services.salary_service import compute_employee_monthly_report
    from app.services.settings_service import get_or_create_settings

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as db:
            hr = User(
                employee_id="HR_POL",
                login_user_name="hr_pol",
                user_name="HR Policy",
                user_email="hr_pol@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
            )
            emp_def = User(
                employee_id="EMP_DEF_P",
                login_user_name="emp_def_p",
                user_name="Default Policy Worker",
                user_email="emp_def_p@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                joining_date=date(2026, 12, 1),
            )
            emp_cust = User(
                employee_id="EMP_CUST_P",
                login_user_name="emp_cust_p",
                user_name="Custom Policy Worker",
                user_email="emp_cust_p@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
                joining_date=date(2026, 12, 1),
            )
            db.add_all([hr, emp_def, emp_cust])
            await db.commit()
            await db.refresh(emp_def)
            await db.refresh(emp_cust)

            # 1. HR sets strict global defaults: 1h Half-Day buffer, Short Leave cover OFF, 1h Short Leave buffer
            await update_settings(
                SettingsUpdate(
                    total_productive_hours=8.0,
                    ot_buffer_hours=1.0,
                    half_day_ot_buffer_hours=1.0,
                    short_leave_ot_buffer_hours=1.0,
                    short_leave_can_cover=False,
                    half_first_allowed_breaks="",
                    week_off_days="none",
                ),
                db=db,
                current_user=hr,
            )
            app_cfg = await get_or_create_settings(db)

            # Both employees punch an Unpaid Half-Day of 5.0h work + Unpaid 2h Short Leave of 7.5h net (8.5h stay - 1h break)
            today_d = date.today()
            d_hd = date(today_d.year, today_d.month, 1)
            d_sl = date(today_d.year, today_d.month, 2)

            def_hd = Attendance(
                employee_id="EMP_DEF_P",
                att_date=d_hd,
                in_time=datetime.combine(d_hd, time(9, 30, 0)),
                is_paid_leave=0,
                leave_duration="half",
                half_slot="second_half",
                leave_type="unpaid",
                leave_status="approved",
            )
            compute_attendance_hours(def_hd, datetime.combine(d_hd, time(14, 30, 0)), 8.0, ot_buffer_hours=1.0, app_cfg=app_cfg, emp=emp_def)

            def_sl = Attendance(
                employee_id="EMP_DEF_P",
                att_date=d_sl,
                in_time=datetime.combine(d_sl, time(11, 30, 0)),
                is_paid_leave=0,
                leave_duration="short",
                short_leave_hours=2.0,
                leave_type="unpaid",
                leave_status="approved",
            )
            # 7.0h worked (cover OFF & 1h break + 1h SL buffer -> capped at 6.0h payable, 0h OT)
            compute_attendance_hours(def_sl, datetime.combine(d_sl, time(18, 30, 0)), 8.0, ot_buffer_hours=1.0, app_cfg=app_cfg, emp=emp_def)

            # Create matching rows BEFORE override on emp_cust to verify update_user recomputes current month too!
            cust_hd = Attendance(
                employee_id="EMP_CUST_P",
                att_date=d_hd,
                in_time=datetime.combine(d_hd, time(9, 30, 0)),
                is_paid_leave=0,
                leave_duration="half",
                half_slot="second_half",
                leave_type="unpaid",
                leave_status="approved",
            )
            compute_attendance_hours(cust_hd, datetime.combine(d_hd, time(14, 30, 0)), 8.0, ot_buffer_hours=1.0, app_cfg=app_cfg, emp=emp_cust)

            cust_sl = Attendance(
                employee_id="EMP_CUST_P",
                att_date=d_sl,
                in_time=datetime.combine(d_sl, time(11, 30, 0)),
                is_paid_leave=0,
                leave_duration="short",
                short_leave_hours=2.0,
                leave_type="unpaid",
                leave_status="approved",
            )
            compute_attendance_hours(cust_sl, datetime.combine(d_sl, time(18, 30, 0)), 8.0, ot_buffer_hours=1.0, app_cfg=app_cfg, emp=emp_cust)

            db.add_all([def_hd, def_sl, cust_hd, cust_sl])
            await db.commit()

            # 2. HR sets per-employee overrides ONLY for emp_cust:
            # - half_day_ot_buffer_hours = 0.0 (so >4h pays OT immediately!)
            # - short_leave_can_cover = 1 (so 7.5h worked covers Short Leave instead of capping at 6.0h!)
            # - half_first_allowed_breaks = "power1"
            await update_user(
                user_id=emp_cust.user_id,
                payload=UserUpdate(
                    half_day_ot_buffer_hours=0.0,
                    short_leave_can_cover=1,
                    short_leave_ot_buffer_hours=0.0,
                    half_first_allowed_breaks="power1",
                ),
                db=db,
                current_user=hr,
            )

            # Check effective settings returned for each employee
            cfg_def = await get_current_app_settings(db=db, current_user=emp_def)
            cfg_cust = await get_current_app_settings(db=db, current_user=emp_cust)
            assert cfg_def["half_day_ot_buffer_hours"] == 1.0
            assert cfg_def["short_leave_can_cover"] is False
            assert cfg_def["half_first_allowed_breaks_list"] == []
            assert cfg_cust["half_day_ot_buffer_hours"] == 0.0
            assert cfg_cust["short_leave_can_cover"] is True
            assert cfg_cust["half_first_allowed_breaks_list"] == ["power1"]

            # Default employee stays under global rules:
            rep_def = await compute_employee_monthly_report(db, emp_def, today_d.year, today_d.month)
            map_def = {d["date"]: d for d in rep_def["days"]}
            assert map_def[d_hd.isoformat()]["ot_hours"] == 0.0
            assert map_def[d_hd.isoformat()]["payable_hours"] == 4.0
            assert map_def[d_sl.isoformat()]["worked"] == 7.0
            assert map_def[d_sl.isoformat()]["ot_hours"] == 0.0
            assert map_def[d_sl.isoformat()]["payable_hours"] == 6.0

            # Custom employee automatically recalculated & gets immediate Half-Day OT + Short Leave Cover:
            rep_cust = await compute_employee_monthly_report(db, emp_cust, today_d.year, today_d.month)
            map_cust = {d["date"]: d for d in rep_cust["days"]}
            assert map_cust[d_hd.isoformat()]["worked"] == 5.0
            assert map_cust[d_hd.isoformat()]["ot_hours"] == 1.0
            assert map_cust[d_hd.isoformat()]["payable_hours"] == 5.0
            assert map_cust[d_sl.isoformat()]["worked"] == 7.0
            assert map_cust[d_sl.isoformat()]["ot_hours"] == 0.0
            assert map_cust[d_sl.isoformat()]["payable_hours"] == 7.0

            # Live Half-Day mark_out & break allowance obey emp_cust's individual override
            d_live = date(today_d.year, today_d.month, 3) if today_d.day != 3 else date(today_d.year, today_d.month, 4)
            # Only test break allowance cleanly on today_d using emp_cust's override
            if today_d.day not in (1, 2):
                att_today = Attendance(
                    employee_id="EMP_CUST_P",
                    att_date=today_d,
                    in_time=datetime.combine(today_d, time(9, 30, 0)),
                    leave_status="approved",
                    leave_duration="half",
                    half_slot="second_half",
                    leave_type="unpaid",
                    is_paid_leave=0,
                )
                db.add(att_today)
                await db.commit()
                t_out = datetime.combine(today_d, time(14, 30, 0))
                monkeypatch.setattr("app.routers.attendance.get_local_now", lambda: t_out)
                td_res = await get_today_attendance(db=db, current_user=emp_cust)
                assert td_res["break_summary"]["allowed_breaks"] == ["power1"]
                out_res = await mark_out(payload=MarkInRequest(), db=db, current_user=emp_cust)
                assert out_res.worked_hours == 5.0
                assert float(out_res.total_ot_hours) == 1.0

        await engine.dispose()

    asyncio.run(_run())


def test_office_settings_gate_and_hr_permissions_enforcement():
    import asyncio
    from decimal import Decimal
    import httpx
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base, get_db
    from app.main import app
    from app.models.user import User, UserRole
    from app.services.auth_service import create_access_token

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)

        async with Session() as db:
            admin = User(
                employee_id="PERM_ADM",
                login_user_name="perm_adm",
                user_name="Master Admin",
                user_email="perm_adm@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
                salary=Decimal("80000.00"),
            )
            hr = User(
                employee_id="PERM_HR",
                login_user_name="perm_hr",
                user_name="HR Manager",
                user_email="perm_hr@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.HR,
                user_status=1,
                salary=Decimal("45000.00"),
            )
            mgr = User(
                employee_id="PERM_MGR",
                login_user_name="perm_mgr",
                user_name="Floor Manager",
                user_email="perm_mgr@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MANAGER,
                user_status=1,
                salary=Decimal("55000.00"),
            )
            emp = User(
                employee_id="PERM_EMP",
                login_user_name="perm_emp",
                user_name="Exec Staff",
                user_email="perm_emp@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("28000.00"),
                bank_name="ICICI",
                account_no="111222333",
            )
            db.add_all([admin, hr, mgr, emp])
            await db.commit()
            await db.refresh(admin)
            await db.refresh(hr)
            await db.refresh(mgr)
            await db.refresh(emp)

        async def _override_get_db():
            async with Session() as session:
                yield session

        app.dependency_overrides[get_db] = _override_get_db
        try:
            def _hdr(u: User):
                tok = create_access_token({"user_id": u.user_id, "employee_id": u.employee_id, "user_type": u.user_type})
                return {"Authorization": f"Bearer {tok}"}

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Manager & Executive are strictly blocked from Office Settings & HR Permissions
                assert (await client.get("/api/admin/settings", headers=_hdr(mgr))).status_code == 403
                assert (await client.get("/api/admin/settings", headers=_hdr(emp))).status_code == 403
                assert (await client.get("/api/admin/hr-permissions", headers=_hdr(hr))).status_code == 403

                # 2. HR is blocked from Office Settings by default (`access_office_settings` = False)
                assert (await client.get("/api/admin/settings", headers=_hdr(hr))).status_code == 403
                me_hr = await client.get("/api/auth/me", headers=_hdr(hr))
                assert me_hr.status_code == 200
                assert me_hr.json()["hr_permissions"]["access_office_settings"] is False
                assert me_hr.json()["hr_permissions"]["view_salary_report"] is True

                # 3. Master Admin enables `access_office_settings` for HR, disables salary fields & report & performance
                upd = await client.put(
                    "/api/admin/hr-permissions",
                    headers=_hdr(admin),
                    json={
                        "permissions": {
                            "access_office_settings": True,
                            "view_salary_report": False,
                            "view_employee_salary_fields": False,
                            "view_hr_performance": False,
                        }
                    },
                )
                assert upd.status_code == 200
                assert upd.json()["permissions"]["access_office_settings"] is True

                # Now HR CAN access Office Settings, CANNOT access Salary Report / Performance, and sees redacted salary in /users
                assert (await client.get("/api/admin/settings", headers=_hdr(hr))).status_code == 200
                assert (await client.get("/api/reports/admin-report", headers=_hdr(hr))).status_code == 403
                adm_rep = await client.get("/api/reports/admin-report", headers=_hdr(admin))
                assert adm_rep.status_code == 200
                assert "target_productive_hours" in adm_rep.json()
                assert (await client.get("/api/performance/summary", headers=_hdr(hr))).status_code == 403
                users_res = await client.get("/api/users", headers=_hdr(hr))
                assert users_res.status_code == 200
                emp_row = next(r for r in users_res.json() if r["employee_id"] == "PERM_EMP")
                assert Decimal(str(emp_row["salary"])) == Decimal("0.00")
                assert emp_row["account_no"] is None
        finally:
            app.dependency_overrides.pop(get_db, None)
        await engine.dispose()

    asyncio.run(_run())


def test_admin_short_leave_rules_windows_mid_shift_and_monthly_limit():
    import asyncio
    from datetime import date, timedelta
    from decimal import Decimal
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.user import User, UserRole
    from app.routers.admin_settings import SettingsUpdate, update_settings
    from app.routers.leaves import preview_leave_plan, submit_leave_request
    from app.schemas.leave import LeaveRequestCreate

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)

        today = date.today()
        d1 = today.replace(day=10)
        d2 = d1 + timedelta(days=1)

        async with Session() as db:
            admin = User(
                employee_id="SL_ADM",
                login_user_name="sl_adm",
                user_name="Admin",
                user_email="sl_adm@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
            )
            emp = User(
                employee_id="SL_EMP",
                login_user_name="sl_emp",
                user_name="Short Employee",
                user_email="sl_emp@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            db.add_all([admin, emp])
            await db.commit()

            # Admin sets strict Short Leave policy: max 1.5h, first 1.5h / last 1.0h window, no mid-shift, max 1/month
            await update_settings(
                payload=SettingsUpdate(
                    week_off_days="none",
                    short_leave_max_hours=1.5,
                    short_leave_first_window_hours=1.5,
                    short_leave_last_window_hours=1.0,
                    short_leave_allow_mid_shift=False,
                    short_leave_monthly_limit=1,
                ),
                db=db,
                current_user=admin,
            )

            # 2.0h exceeds max 1.5h
            p_over = await preview_leave_plan(
                from_date=d1,
                to_date=d1,
                leave_type="short",
                is_paid=0,
                short_hours=0.0,
                short_start_time="09:30",
                short_end_time="11:30",
                employee_id=None,
                db=db,
                current_user=emp,
            )
            assert p_over["can_submit"] is False
            assert "1.5" in p_over["error"]

            # Mid-shift 13:00-14:00 blocked while short_leave_allow_mid_shift=False
            with pytest.raises(HTTPException) as exc_mid:
                await submit_leave_request(
                    payload=LeaveRequestCreate(
                        from_date=d1,
                        to_date=d1,
                        leave_type="short",
                        is_paid=0,
                        short_start_time="13:00",
                        short_end_time="14:00",
                        reason="Midday errand",
                    ),
                    db=db,
                    current_user=emp,
                )
            assert exc_mid.value.status_code == 400

            # Valid first-window 09:30-11:00 (1.5h) succeeds
            lr1 = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=d1,
                    to_date=d1,
                    leave_type="short",
                    is_paid=0,
                    short_start_time="09:30",
                    short_end_time="11:00",
                    reason="Morning work",
                ),
                db=db,
                current_user=emp,
            )
            assert lr1.short_hours == 1.5

            # Second request in same month blocked by monthly limit = 1
            with pytest.raises(HTTPException) as exc_lim:
                await submit_leave_request(
                    payload=LeaveRequestCreate(
                        from_date=d2,
                        to_date=d2,
                        leave_type="short",
                        is_paid=0,
                        short_start_time="17:30",
                        short_end_time="18:30",
                        reason="Evening errand",
                    ),
                    db=db,
                    current_user=emp,
                )
            assert exc_lim.value.status_code == 400
            assert "limit" in exc_lim.value.detail.lower()

            # Admin enables mid-shift & unlimited monthly count -> 13:00-14:00 now succeeds
            await update_settings(
                payload=SettingsUpdate(
                    week_off_days="none",
                    short_leave_max_hours=1.5,
                    short_leave_first_window_hours=1.5,
                    short_leave_last_window_hours=1.0,
                    short_leave_allow_mid_shift=True,
                    short_leave_monthly_limit=0,
                ),
                db=db,
                current_user=admin,
            )
            lr2 = await submit_leave_request(
                payload=LeaveRequestCreate(
                    from_date=d2,
                    to_date=d2,
                    leave_type="short",
                    is_paid=0,
                    short_start_time="13:00",
                    short_end_time="14:00",
                    reason="Midday errand allowed",
                ),
                db=db,
                current_user=emp,
            )
            assert lr2.short_hours == 1.0

        await engine.dispose()

    asyncio.run(_run())


def test_hr_performance_summary_and_detail_factual_metrics_only():
    import asyncio
    from datetime import date, datetime, time, timedelta
    from decimal import Decimal
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    import app.models  # noqa: F401
    from app.database import Base
    from app.models.app_setting import AppSetting
    from app.models.attendance import Attendance
    from app.models.eod_report import EODReport
    from app.models.task import Task
    from app.models.user import User, UserRole
    from app.services.performance_service import (
        compute_employee_performance_detail,
        compute_performance_summary,
    )

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)

        today = date.today()
        if today.day >= 3:
            y, m = today.year, today.month
            d1 = date(y, m, today.day - 2)
            d2 = date(y, m, today.day - 1)
            d3 = date(y, m, today.day)
        else:
            prev_month_last = today.replace(day=1) - timedelta(days=1)
            y, m = prev_month_last.year, prev_month_last.month
            d1, d2, d3 = date(y, m, 1), date(y, m, 2), date(y, m, 3)

        async with Session() as db:
            db.add(AppSetting(id=1, week_off_days="none", grace_minutes=10))
            emp_a = User(
                employee_id="PERF_A",
                login_user_name="perf_a",
                user_name="Aarav Disciplined",
                user_email="perf_a@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                joining_date=d1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            emp_b = User(
                employee_id="PERF_B",
                login_user_name="perf_b",
                user_name="Bharat FrequentLeave",
                user_email="perf_b@example.com",
                user_pass="x",
                user_salt="s",
                user_type=UserRole.EXECUTIVE,
                user_status=1,
                joining_date=d1,
                salary=Decimal("30000.00"),
                productive_time=Decimal("8.00"),
            )
            db.add_all([emp_a, emp_b])
            await db.commit()

            # Aarav: Present on d1, d2, d3; 0 breaks; on time (09:32); EOD on d1 & d2; 1/1 task completed
            for d in (d1, d2, d3):
                db.add(
                    Attendance(
                        employee_id="PERF_A",
                        att_date=d,
                        in_time=datetime.combine(d, time(9, 32, 0)),
                        out_time=datetime.combine(d, time(18, 30, 0)),
                        worked_hours=8.97,
                        productive_hours=8.0,
                        lunch_seconds=0,
                        power1_seconds=0,
                        power2_seconds=0,
                    )
                )
            db.add_all([
                EODReport(employee_id="PERF_A", report_date=d1, work_done="Done 1"),
                EODReport(employee_id="PERF_A", report_date=d2, work_done="Done 2"),
                Task(task_title="Feature A", assigned_to="PERF_A", due_date=d2, status="completed"),
            ])

            # Bharat: d1 full leave, d2 half leave + 45m break + late (10:15), d3 short leave (1.5h)
            db.add_all([
                Attendance(
                    employee_id="PERF_B",
                    att_date=d1,
                    is_paid_leave=1,
                    leave_type="paid",
                    leave_status="approved",
                    leave_duration="full",
                ),
                Attendance(
                    employee_id="PERF_B",
                    att_date=d2,
                    in_time=datetime.combine(d2, time(10, 15, 0)),
                    out_time=datetime.combine(d2, time(14, 15, 0)),
                    worked_hours=4.0,
                    productive_hours=4.0,
                    lunch_seconds=45 * 60,
                    is_paid_leave=0,
                    leave_type="unpaid",
                    leave_status="approved",
                    leave_duration="half",
                    half_slot="second_half",
                ),
                Attendance(
                    employee_id="PERF_B",
                    att_date=d3,
                    in_time=datetime.combine(d3, time(9, 35, 0)),
                    out_time=datetime.combine(d3, time(16, 30, 0)),
                    worked_hours=6.92,
                    productive_hours=6.5,
                    lunch_seconds=15 * 60,
                    is_paid_leave=0,
                    leave_type="unpaid",
                    leave_status="approved",
                    leave_duration="short",
                    short_leave_hours=1.5,
                ),
                Task(task_title="Task B", assigned_to="PERF_B", due_date=d2, status="pending"),
            ])
            await db.commit()

            summary = await compute_performance_summary(db, y, m)
            items = {r["employee_id"]: r for r in summary["items"]}
            a_row = items["PERF_A"]
            b_row = items["PERF_B"]

            # Strictly NO synthetic performance score keys
            for row in summary["items"]:
                assert "score" not in row
                assert "performance_score" not in row

            assert a_row["full_leave_days"] == 0
            assert a_row["half_day_count"] == 0
            assert a_row["short_leave_count"] == 0
            assert a_row["avg_break_minutes"] == 0.0
            assert a_row["zero_break_days"] == 3
            assert a_row["on_time_days"] == 3
            assert a_row["late_days"] == 0
            assert a_row["eod_submitted_days"] == 2
            assert a_row["tasks_completed"] == 1
            assert a_row["tasks_total"] == 1

            assert b_row["full_leave_days"] == 1
            assert b_row["half_day_count"] == 1
            assert b_row["short_leave_count"] == 1
            assert b_row["short_leave_hours"] == 1.5
            assert b_row["avg_break_minutes"] == 30.0  # (45m + 15m) / 2 punched days
            assert b_row["late_days"] == 1
            assert b_row["tasks_completed"] == 0

            assert "PERF_A" in {x["employee_id"] for x in summary["highlights"]["zero_leave_employees"]}
            assert "PERF_B" not in {x["employee_id"] for x in summary["highlights"]["zero_leave_employees"]}

            detail = await compute_employee_performance_detail(db, "PERF_B", y, m)
            assert detail is not None
            assert "score" not in detail
            assert len(detail["days"]) >= 3

        await engine.dispose()

    asyncio.run(_run())


def test_dedicated_8h_plus_1h_break_vs_7h_plus_1h_break():
    from datetime import date, datetime
    from app.models.attendance import Attendance
    from app.services.attendance_service import compute_attendance_hours, get_ot_unlock_time

    # 1. 09:30 -> 18:30 (9h stay) + 1h break taken = 8.0h dedicated productive -> Full Day (8.0h)
    a_full = Attendance(
        employee_id="DED1",
        att_date=date(2026, 12, 1),
        in_time=datetime(2026, 12, 1, 9, 30, 0),
        lunch_seconds=1800,
        power1_seconds=900,
        power2_seconds=900,
    )
    compute_attendance_hours(a_full, datetime(2026, 12, 1, 18, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
    assert a_full.worked_hours == 8.0
    assert a_full.productive_hours == 8.0
    assert float(a_full.total_ot_hours) == 0.0

    # 2. 10:30 -> 18:30 (8h stay) + 1h break taken = 7.0h dedicated productive -> 7.0h pay (NOT 8h!)
    a_7h = Attendance(
        employee_id="DED1",
        att_date=date(2026, 12, 2),
        in_time=datetime(2026, 12, 2, 10, 30, 0),
        lunch_seconds=1800,
        power1_seconds=900,
        power2_seconds=900,
    )
    compute_attendance_hours(a_7h, datetime(2026, 12, 2, 18, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
    assert a_7h.worked_hours == 7.0
    assert a_7h.productive_hours == 7.0
    assert float(a_7h.total_ot_hours) == 0.0

    # 3. 09:30 -> 19:30 (10h stay = 8h prod + 1h break + 1h OT buffer) -> 0h OT; 20:30 (11h) -> 1h OT
    assert get_ot_unlock_time(a_full, 8.0, ot_buffer_hours=1.0, company_break_hours=1.0) == datetime(2026, 12, 1, 19, 30, 0)
    compute_attendance_hours(a_full, datetime(2026, 12, 1, 19, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
    assert float(a_full.total_ot_hours) == 0.0
    compute_attendance_hours(a_full, datetime(2026, 12, 1, 20, 30, 0), 8.0, ot_buffer_hours=1.0, company_break_hours=1.0)
    assert float(a_full.total_ot_hours) == 1.0



def test_checkout_reminder_schedule_and_suppressions():
    """Verify 10:00 AM IN -> 7:10 PM reminder, and suppression for no-IN, out_time, and half-day."""
    from datetime import date, datetime
    from app.models.app_setting import AppSetting
    from app.models.attendance import Attendance
    from app.services.checkout_reminder_service import (
        compute_checkout_reminder_time,
        should_send_checkout_reminder,
    )

    cfg = AppSetting(
        total_productive_hours=8.0,
        lunch_minutes=30,
        power1_minutes=15,
        power2_minutes=15,
        grace_minutes=10,
    )

    # 1. 10:00 AM IN -> 9h shift + 10m = 7:10 PM (19:10)
    att_open = Attendance(
        employee_id="EMP_CHK1",
        att_date=date(2026, 12, 4),
        in_time=datetime(2026, 12, 4, 10, 0, 0),
    )
    rem_dt = compute_checkout_reminder_time(att_open, cfg)
    assert rem_dt == datetime(2026, 12, 4, 19, 10, 0)
    # Custom Admin grace_minutes (e.g. 15m -> 19:15, 0m -> 19:00)
    cfg.grace_minutes = 15
    assert compute_checkout_reminder_time(att_open, cfg) == datetime(2026, 12, 4, 19, 15, 0)
    cfg.grace_minutes = 0
    assert compute_checkout_reminder_time(att_open, cfg) == datetime(2026, 12, 4, 19, 0, 0)
    cfg.grace_minutes = 10
    # Must NOT fire at Mark IN or before 7:10 PM
    assert should_send_checkout_reminder(att_open, cfg, None, datetime(2026, 12, 4, 10, 0, 0)) is False
    assert should_send_checkout_reminder(att_open, cfg, None, datetime(2026, 12, 4, 19, 9, 59)) is False
    # Fires strictly at/after 7:10 PM, and never twice
    assert should_send_checkout_reminder(att_open, cfg, None, datetime(2026, 12, 4, 19, 10, 0)) is True
    assert should_send_checkout_reminder(att_open, cfg, None, datetime(2026, 12, 4, 19, 11, 0), already_sent=True) is False

    # 2. Already marked OUT -> suppressed
    att_out = Attendance(
        employee_id="EMP_CHK1",
        att_date=date(2026, 12, 4),
        in_time=datetime(2026, 12, 4, 10, 0, 0),
        out_time=datetime(2026, 12, 4, 18, 55, 0),
    )
    assert compute_checkout_reminder_time(att_out, cfg) is None
    assert should_send_checkout_reminder(att_out, cfg, None, datetime(2026, 12, 4, 19, 15, 0)) is False

    # 3. Not marked IN -> suppressed
    att_no_in = Attendance(employee_id="EMP_CHK1", att_date=date(2026, 12, 4))
    assert compute_checkout_reminder_time(att_no_in, cfg) is None

    # 4. Approved Half-Day leave (1st half or 2nd half) -> suppressed
    att_half = Attendance(
        employee_id="EMP_CHK1",
        att_date=date(2026, 12, 4),
        in_time=datetime(2026, 12, 4, 14, 0, 0),
        leave_status="approved",
        leave_duration="half",
        half_slot="second_half",
    )
    assert compute_checkout_reminder_time(att_half, cfg) is None
    assert should_send_checkout_reminder(att_half, cfg, None, datetime(2026, 12, 4, 23, 30, 0)) is False


def test_hr_permission_filtered_notifications_and_break_warn_window():
    """Verify HR only receives notifications for features Admin allowed."""
    import asyncio
    import json
    from app.database import Base
    from app.models.app_setting import AppSetting
    from app.models.user import User, UserRole
    from app.services.notification_service import notify_admins_and_permitted_hr
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as db:
            hr_u = User(
                employee_id="TEST_HR_PERM",
                login_user_name="test_hr_perm",
                user_name="Test HR Perm",
                user_email="test_hr_perm@example.com",
                user_pass="x",
                user_salt="y",
                user_type=UserRole.HR,
                user_status=1,
            )
            adm_u = User(
                employee_id="TEST_ADM_PERM",
                login_user_name="test_adm_perm",
                user_name="Test Admin Perm",
                user_email="test_adm_perm@example.com",
                user_pass="x",
                user_salt="y",
                user_type=UserRole.MASTER_ADMIN,
                user_status=1,
            )
            cfg = AppSetting(
                id=1,
                hr_permissions_json=json.dumps({"manage_tasks": False, "manage_petty_cash": True}),
            )
            db.add_all([hr_u, adm_u, cfg])
            await db.commit()

            # Task notification -> Admin gets it, HR does NOT (manage_tasks=False)
            n_task = await notify_admins_and_permitted_hr(
                db,
                from_employee_id="EMP001",
                notif_type="task_submitted",
                title="Task Submitted",
                message="Test",
                reference_id=101,
                hr_permission_key="manage_tasks",
            )
            task_targets = {n.to_employee_id for n in n_task}
            assert "TEST_ADM_PERM" in task_targets
            assert "TEST_HR_PERM" not in task_targets

            # Petty cash notification -> Admin AND HR get it (manage_petty_cash=True)
            n_pc = await notify_admins_and_permitted_hr(
                db,
                from_employee_id="EMP001",
                notif_type="petty_cash_submitted",
                title="Petty Cash",
                message="Test",
                reference_id=202,
                hr_permission_key="manage_petty_cash",
            )
            pc_targets = {n.to_employee_id for n in n_pc}
            assert "TEST_ADM_PERM" in pc_targets
            assert "TEST_HR_PERM" in pc_targets

        await engine.dispose()

    asyncio.run(_run())


def test_break_carryover_added_to_single_slot_only():
    """Verify unused break time from lunch is added to ONLY ONE remaining break, not both."""
    from datetime import date, datetime
    from app.models.app_setting import AppSetting
    from app.models.attendance import Attendance
    from app.services.attendance_service import get_break_summary

    cfg = AppSetting(lunch_minutes=30, power1_minutes=15, power2_minutes=15)
    att = Attendance(
        employee_id="BRK_SINGLE",
        att_date=date(2026, 12, 4),
        in_time=datetime(2026, 12, 4, 9, 30, 0),
        lunch_minutes=20,
        lunch_seconds=1200,  # 20m used out of 30m -> 10m (600s) carryover
        power1_seconds=0,
        power2_seconds=0,
    )
    summary = get_break_summary(att, cfg)
    assert summary["carryover_seconds"] == 600
    assert summary["slots"]["lunch"]["used"] is True
    # Only power1 gets the +10m (15m + 10m = 25m = 1500s); power2 stays 15m (900s)
    assert summary["slots"]["power1"]["available_seconds"] == 1500
    assert summary["slots"]["power2"]["available_seconds"] == 900


def test_first_half_leave_blocked_after_morning_checkin():
    """Verify 1st Half Leave is rejected if employee already checked in during morning, while 2nd Half is allowed."""
    import asyncio
    from datetime import date, datetime
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.database import Base
    from app.models.app_setting import AppSetting
    from app.models.attendance import Attendance
    from app.models.user import User
    from app.routers.leaves import submit_leave_request
    from app.schemas.leave import LeaveRequestCreate

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as db:
            emp = User(
                employee_id="EMP_HALF_CHK",
                login_user_name="halfchk",
                user_name="Morning Checkin User",
                user_email="halfchk@test.com",
                user_pass="x",
                user_salt="y",
                user_type=5,
                user_status=1,
                paid_leave_balance=2,
            )
            cfg = AppSetting(half_second_start_time="14:00")
            work_day = date(2026, 12, 4)  # Friday (working day)
            att = Attendance(
                employee_id="EMP_HALF_CHK",
                att_date=work_day,
                in_time=datetime(2026, 12, 4, 9, 30, 0),
            )
            db.add_all([emp, cfg, att])
            await db.commit()

            # 1st Half Leave must be rejected because employee checked in at 09:30 AM
            try:
                await submit_leave_request(
                    LeaveRequestCreate(
                        from_date=work_day,
                        to_date=work_day,
                        reason="Personal work",
                        leave_type="half",
                        half_slot="first_half",
                        is_paid=1,
                    ),
                    db=db,
                    current_user=emp,
                )
                assert False, "Expected HTTPException for 1st Half Leave after morning check-in"
            except HTTPException as exc:
                assert exc.status_code == 400
                assert "1st Half Leave" in exc.detail

            # 2nd Half Leave is allowed
            lr = await submit_leave_request(
                LeaveRequestCreate(
                    from_date=work_day,
                    to_date=work_day,
                    reason="Going home after 1st half",
                    leave_type="half",
                    half_slot="second_half",
                    is_paid=1,
                ),
                db=db,
                current_user=emp,
            )
            assert lr.half_slot == "second_half"

        await engine.dispose()

    asyncio.run(_run())
