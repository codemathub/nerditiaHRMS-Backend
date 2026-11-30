from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.database import Base, engine
from app.routers import (
    admin_settings,
    attendance,
    attendance_manage,
    auth,
    departments,
    eod,
    exports,
    graphics,
    holidays,
    leaves,
    notifications,
    petty_cash,
    reports,
    tasks,
    users,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.upload_path.mkdir(parents=True, exist_ok=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield


app = FastAPI(
    title="Nerditia Attendance & Operations API",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

settings.upload_path.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(settings.upload_path)), name="uploads")

app.include_router(auth.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(departments.router, prefix="/api")
app.include_router(admin_settings.router, prefix="/api")
app.include_router(attendance.router, prefix="/api")
app.include_router(attendance_manage.router, prefix="/api")
app.include_router(reports.router, prefix="/api")
app.include_router(leaves.router, prefix="/api")
app.include_router(holidays.router, prefix="/api")
app.include_router(tasks.router, prefix="/api")
app.include_router(eod.router, prefix="/api")
app.include_router(petty_cash.router, prefix="/api")
app.include_router(notifications.router, prefix="/api")
app.include_router(graphics.router, prefix="/api")
app.include_router(exports.router, prefix="/api")


@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "nerditia-attendance-api"}
