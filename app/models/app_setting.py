from datetime import datetime
from typing import Optional
from sqlalchemy import DateTime, Float, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    check_in_time: Mapped[str] = mapped_column(String(10), nullable=False, default="09:30")
    check_out_time: Mapped[str] = mapped_column(String(10), nullable=False, default="18:30")
    grace_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    total_productive_hours: Mapped[float] = mapped_column(Float, nullable=False, default=8.0)
    break_unlock_time: Mapped[str] = mapped_column(String(10), nullable=False, default="13:45")
    lunch_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    power1_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    power2_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    ot_buffer_hours: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    office_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    office_latitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    office_longitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    office_radius_meters: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
