import asyncio
from datetime import datetime
import logging
from pathlib import Path
import sqlite3
from typing import Optional

from app.config import BASE_DIR, settings

logger = logging.getLogger(__name__)

BACKUP_DIR = BASE_DIR / "backups"
MAX_DAILY_BACKUPS = 14


def _sqlite_db_path() -> Optional[Path]:
    url = settings.DATABASE_URL or ""
    if "sqlite" not in url:
        return None
    if "///" in url:
        raw = url.split("///", 1)[1]
        return Path(raw)
    return None


def _perform_sqlite_backup_sync() -> Optional[Path]:
    src_path = _sqlite_db_path()
    if not src_path or not src_path.is_file():
        return None

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    dest_path = BACKUP_DIR / f"attendance_backup_{stamp}.db"

    src_conn = sqlite3.connect(str(src_path))
    dst_conn = sqlite3.connect(str(dest_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    # Retain only the most recent MAX_DAILY_BACKUPS files
    backups = sorted(
        BACKUP_DIR.glob("attendance_backup_*.db"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in backups[MAX_DAILY_BACKUPS:]:
        try:
            old.unlink()
        except Exception:
            pass
    return dest_path


async def create_database_backup() -> Optional[Path]:
    """Create a consistent point-in-time SQLite backup."""
    return await asyncio.to_thread(_perform_sqlite_backup_sync)


async def run_daily_backup_loop(interval_seconds: int = 86400) -> None:
    """Background task creating one automatic database backup every 24 hours."""
    await asyncio.sleep(30)
    while True:
        try:
            today_prefix = f"attendance_backup_{datetime.now().strftime('%Y-%m-%d')}_"
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            already_today = any(BACKUP_DIR.glob(f"{today_prefix}*.db"))
            if not already_today:
                path = await create_database_backup()
                if path:
                    logger.info("Daily database backup created: %s", path.name)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Daily database backup failed: %s", exc)
        await asyncio.sleep(interval_seconds)
