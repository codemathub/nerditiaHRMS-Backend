from datetime import date, datetime
from typing import Optional
from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, SmallInteger, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class LeaveRequest(Base):
    __tablename__ = "leave_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(
        String(20), ForeignKey("users.employee_id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_date: Mapped[date] = mapped_column(Date, nullable=False)
    to_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    hr_employee_id: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(DateTime, server_default=func.now(), nullable=True)
    leave_type: Mapped[Optional[str]] = mapped_column(String(10), nullable=True, default="full")
    is_paid: Mapped[int] = mapped_column(SmallInteger, nullable=True, default=1)
    half_slot: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # first_half | second_half
    short_start_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # e.g. "14:00"
    short_end_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # e.g. "16:00"
    short_hours: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=0.0)
    attachment_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
