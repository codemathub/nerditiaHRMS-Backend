from pathlib import Path
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    DATABASE_URL: str
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480
    UPLOAD_DIR: str = "uploads"
    CORS_ORIGINS: List[str] = []
    COOKIE_SECURE: bool = False
    COOKIE_SAMESITE: str = "lax"
    OFFICE_LATITUDE: Optional[float] = None
    OFFICE_LONGITUDE: Optional[float] = None
    OFFICE_RADIUS_METERS: float = 10.0
    RESEND_API_KEY: Optional[str] = None
    RESEND_FROM_EMAIL: str = ""
    B2_ENDPOINT: str = ""
    B2_REGION: str = ""
    B2_KEY_ID: str = ""
    B2_KEY_NAME: str = ""
    B2_APP_KEY: str = ""
    B2_BUCKET_NAME: str = ""
    B2_PUBLIC_URL: str = ""
    B2_FOLDER: str = ""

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
