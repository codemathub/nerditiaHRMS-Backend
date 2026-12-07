from datetime import date, datetime
from typing import Optional
from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, SmallInteger, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class MissedPunchLog(Base):
    __tablename__ = "missed_punch_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    attendance_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("attendance.id", ondelete="CASCADE"), unique=True, nullable=False, index=True
    )
    employee_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    att_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    warning_count_in_month: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    warning_sent_by: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    warning_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    warning_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    request_status: Mapped[str] = mapped_column(String(20), nullable=False, default="none")
    requested_out_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    request_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    review_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    penalty_applied: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    penalty_hours: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
