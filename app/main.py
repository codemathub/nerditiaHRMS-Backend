import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from sqlalchemy import inspect, text

from app.config import settings
from app.database import Base, engine
import app.models  # noqa: F401
from app.services.backup_service import run_daily_backup_loop
from app.services.checkout_reminder_service import run_checkout_reminder_loop
from app.services.task_deadline_service import run_task_deadline_loop
from app.services.file_service import is_b2_enabled, read_b2_file
from app.services.sync_service import bump_for_path, signal_shutdown
from app.routers import (
    admin_settings,
    attendance,
    attendance_manage,
    audit,
    auth,
    departments,
    eod,
    exports,
    graphics,
    holidays,
    leaves,
    missed_punch,
    notifications,
    performance,
    petty_cash,
    reports,
    sync,
    tasks,
    users,
)


def _sync_ensure_columns(sync_conn):
    """Idempotently add new columns to existing SQLite/SQL tables if missing."""
    inspector = inspect(sync_conn)
    existing_tables = set(inspector.get_table_names())

    migrations = {
        "attendance": [
            ("active_break_type", "VARCHAR(20)"),
            ("lunch_seconds", "INTEGER DEFAULT 0"),
            ("power1_seconds", "INTEGER DEFAULT 0"),
            ("power2_seconds", "INTEGER DEFAULT 0"),
            ("half_slot", "VARCHAR(20)"),
            ("short_start_time", "VARCHAR(10)"),
            ("short_end_time", "VARCHAR(10)"),
            ("short_leave_hours", "FLOAT DEFAULT 0.0"),
            ("leave_status", "VARCHAR(20)"),
            ("missed_punch_warning_no", "INTEGER DEFAULT 0"),
            ("missed_punch_penalty_hours", "FLOAT DEFAULT 0.0"),
            ("break_deduction_hours", "FLOAT DEFAULT 0.0"),
            ("break_deduction_reason", "TEXT"),
        ],
        "app_settings": [
            ("missed_punch_max_free", "INTEGER DEFAULT 3"),
            ("missed_punch_penalty_hours", "FLOAT DEFAULT 4.0"),
            ("week_off_days", "VARCHAR(20) DEFAULT '5,6'"),
            ("half_first_work_hours", "FLOAT DEFAULT 4.0"),
            ("half_first_start_time", "VARCHAR(10) DEFAULT '09:30'"),
            ("half_first_end_time", "VARCHAR(10) DEFAULT '13:30'"),
            ("half_first_allowed_breaks", "VARCHAR(50) DEFAULT ''"),
            ("half_second_work_hours", "FLOAT DEFAULT 4.0"),
            ("half_second_start_time", "VARCHAR(10) DEFAULT '14:00'"),
            ("half_second_end_time", "VARCHAR(10) DEFAULT '18:30'"),
            ("half_second_allowed_breaks", "VARCHAR(50) DEFAULT 'power2'"),
            ("half_day_ot_buffer_hours", "FLOAT DEFAULT 1.0"),
            ("short_leave_ot_buffer_hours", "FLOAT DEFAULT 1.0"),
            ("short_leave_can_cover", "INTEGER DEFAULT 0"),
            ("short_leave_max_hours", "FLOAT DEFAULT 2.0"),
            ("short_leave_first_window_hours", "FLOAT DEFAULT 2.0"),
            ("short_leave_last_window_hours", "FLOAT DEFAULT 2.0"),
            ("short_leave_allow_mid_shift", "INTEGER DEFAULT 0"),
            ("short_leave_monthly_limit", "INTEGER DEFAULT 0"),
            ("hr_permissions_json", "TEXT"),
        ],
        "users": [
            ("half_first_work_hours", "FLOAT"),
            ("half_first_start_time", "VARCHAR(10)"),
            ("half_first_end_time", "VARCHAR(10)"),
            ("half_first_allowed_breaks", "VARCHAR(50)"),
            ("half_second_work_hours", "FLOAT"),
            ("half_second_start_time", "VARCHAR(10)"),
            ("half_second_end_time", "VARCHAR(10)"),
            ("half_second_allowed_breaks", "VARCHAR(50)"),
            ("half_day_ot_buffer_hours", "FLOAT"),
            ("short_leave_ot_buffer_hours", "FLOAT"),
            ("short_leave_can_cover", "INTEGER"),
            ("profile_image", "VARCHAR(500)"),
        ],
        "leave_requests": [
            ("half_slot", "VARCHAR(20)"),
            ("short_start_time", "VARCHAR(10)"),
            ("short_end_time", "VARCHAR(10)"),
            ("short_hours", "FLOAT DEFAULT 0.0"),
            ("attachment_url", "VARCHAR(500)"),
        ],
    }

    for table_name, cols in migrations.items():
        if table_name not in existing_tables:
            continue
        existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
        for col_name, col_type in cols:
            if col_name not in existing_cols:
                sync_conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.upload_path.mkdir(parents=True, exist_ok=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_sync_ensure_columns)
    reminder_task = asyncio.create_task(run_checkout_reminder_loop())
    backup_task = asyncio.create_task(run_daily_backup_loop())
    deadline_task = asyncio.create_task(run_task_deadline_loop())
    try:
        yield
    finally:
        signal_shutdown()
        reminder_task.cancel()
        backup_task.cancel()
        deadline_task.cancel()
        for t in (reminder_task, backup_task, deadline_task):
            try:
                await t
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Nerditia Attendance & Operations API",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(settings.CORS_ORIGINS)),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

settings.upload_path.mkdir(parents=True, exist_ok=True)
if not settings.JWT_SECRET_KEY or len(settings.JWT_SECRET_KEY) < 32 or "change-in-production" in settings.JWT_SECRET_KEY:
    raise RuntimeError("SECURITY ERROR: Set a strong JWT_SECRET_KEY (>= 32 chars) in backend/.env.")

INLINE_SAFE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf"}


@app.get("/uploads/{file_path:path}")
async def serve_upload(file_path: str):
    """Serve uploaded files from local disk or Backblaze B2 with path-traversal protection."""
    upload_root = settings.upload_path.resolve()
    target = (upload_root / file_path).resolve()
    if upload_root not in target.parents:
        raise HTTPException(status_code=404, detail="File not found")

    ext = target.suffix.lower()
    headers = {"X-Content-Type-Options": "nosniff"}
    if ext not in INLINE_SAFE_EXTENSIONS:
        headers["Content-Disposition"] = f'attachment; filename="{target.name}"'

    if target.is_file():
        return FileResponse(path=str(target), headers=headers)

    if is_b2_enabled():
        b2_obj = await read_b2_file(file_path)
        if b2_obj is not None:
            data, ctype = b2_obj
            return Response(content=data, media_type=ctype, headers=headers)

    raise HTTPException(status_code=404, detail="File not found")

app.include_router(auth.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(departments.router, prefix="/api")
app.include_router(admin_settings.router, prefix="/api")
app.include_router(admin_settings.alias_router, prefix="/api")
app.include_router(admin_settings.hr_permissions_router, prefix="/api")
app.include_router(audit.router, prefix="/api")
app.include_router(attendance.router, prefix="/api")
app.include_router(attendance_manage.router, prefix="/api")
app.include_router(reports.router, prefix="/api")
app.include_router(performance.router, prefix="/api")
app.include_router(leaves.router, prefix="/api")
app.include_router(missed_punch.router, prefix="/api")
app.include_router(holidays.router, prefix="/api")
app.include_router(tasks.router, prefix="/api")
app.include_router(eod.router, prefix="/api")
app.include_router(petty_cash.router, prefix="/api")
app.include_router(notifications.router, prefix="/api")
app.include_router(graphics.router, prefix="/api")
app.include_router(exports.router, prefix="/api")
app.include_router(sync.router, prefix="/api")


MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def auto_sync_bump_middleware(request: Request, call_next):
    """Automatically bump sync versions on any successful Web or Mobile mutation."""
    response = await call_next(request)
    if request.method in MUTATING_METHODS and response.status_code < 400:
        bump_for_path(request.url.path)
    return response


@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "nerditia-attendance-api"}
