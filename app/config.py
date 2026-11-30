from pathlib import Path
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    DATABASE_URL: str = f"sqlite+aiosqlite:///{(BASE_DIR / 'nerditia_attendance.db').as_posix()}"
    JWT_SECRET_KEY: str = "nerditia-attendance-super-secret-jwt-key-change-in-production-2026"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480
    UPLOAD_DIR: str = "uploads"
    CORS_ORIGINS: List[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    COOKIE_SECURE: bool = False
    COOKIE_SAMESITE: str = "lax"
    OFFICE_LATITUDE: Optional[float] = None
    OFFICE_LONGITUDE: Optional[float] = None
    OFFICE_RADIUS_METERS: float = 10.0
    RESEND_API_KEY: Optional[str] = None
    RESEND_FROM_EMAIL: str = "Nerditia Portal <onboarding@resend.dev>"

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def upload_path(self) -> Path:
        p = Path(self.UPLOAD_DIR)
        if not p.is_absolute():
            p = BASE_DIR / p
        return p


settings = Settings()
