from datetime import datetime
from typing import Optional
from sqlalchemy import DateTime, Float, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    check_in_time: Mapped[str] = mapped_column(String(10), nullable=False, default="09:30")
    check_out_time: Mapped[str] = mapped_column(String(10), nullable=False, default="18:30")
    grace_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    total_productive_hours: Mapped[float] = mapped_column(Float, nullable=False, default=8.0)
    break_unlock_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="after_hours")
    break_min_worked_hours: Mapped[float] = mapped_column(Float, nullable=False, default=4.0)
    break_unlock_time: Mapped[str] = mapped_column(String(10), nullable=False, default="13:45")
    lunch_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    power1_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    power2_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    ot_buffer_hours: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    geofence_enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    office_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    office_latitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    office_longitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    office_radius_meters: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    missed_punch_max_free: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    missed_punch_penalty_hours: Mapped[float] = mapped_column(Float, nullable=False, default=4.0)
    week_off_days: Mapped[str] = mapped_column(String(20), nullable=False, default="5,6")
    # Admin-controlled Half-Day rules (1st Half working = 2nd half off; 2nd Half working = 1st half off)
    half_first_work_hours: Mapped[float] = mapped_column(Float, nullable=False, default=4.0)
    half_first_start_time: Mapped[str] = mapped_column(String(10), nullable=False, default="09:30")
    half_first_end_time: Mapped[str] = mapped_column(String(10), nullable=False, default="13:30")
    half_first_allowed_breaks: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    half_second_work_hours: Mapped[float] = mapped_column(Float, nullable=False, default=4.0)
    half_second_start_time: Mapped[str] = mapped_column(String(10), nullable=False, default="14:00")
    half_second_end_time: Mapped[str] = mapped_column(String(10), nullable=False, default="18:30")
    half_second_allowed_breaks: Mapped[str] = mapped_column(String(50), nullable=False, default="power2")
    half_day_ot_buffer_hours: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    short_leave_ot_buffer_hours: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    short_leave_can_cover: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Admin-controlled Short Leave rules
    short_leave_max_hours: Mapped[float] = mapped_column(Float, nullable=False, default=2.0)
    short_leave_first_window_hours: Mapped[float] = mapped_column(Float, nullable=False, default=2.0)
    short_leave_last_window_hours: Mapped[float] = mapped_column(Float, nullable=False, default=2.0)
    short_leave_allow_mid_shift: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    short_leave_monthly_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Master Admin-controlled HR feature permissions JSON
    hr_permissions_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
