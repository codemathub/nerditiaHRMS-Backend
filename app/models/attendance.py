from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, Numeric, SmallInteger, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class Attendance(Base):
    __tablename__ = "attendance"
    __table_args__ = (
        UniqueConstraint("employee_id", "att_date", name="uq_attendance_emp_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("users.employee_id", ondelete="CASCADE"), nullable=True, index=True
    )
    att_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    in_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    out_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    lunch_minutes: Mapped[int] = mapped_column(Integer, nullable=True, default=0)
    power1_minutes: Mapped[int] = mapped_column(Integer, nullable=True, default=0)
    power2_minutes: Mapped[int] = mapped_column(Integer, nullable=True, default=0)
    worked_hours: Mapped[float] = mapped_column(Float, nullable=True, default=0.0)
    productive_hours: Mapped[float] = mapped_column(Float, nullable=True, default=0.0)
    additional_hours: Mapped[float] = mapped_column(Float, nullable=True, default=0.0)
    ot_in: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ot_out: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    break_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    break_total_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    auto_ot_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=True, default=Decimal("0.00"))
    manual_ot_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=True, default=Decimal("0.00"))
    total_ot_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=True, default=Decimal("0.00"))
    is_paid_leave: Mapped[int] = mapped_column(SmallInteger, nullable=True, default=0)
    leave_duration: Mapped[Optional[str]] = mapped_column(String(10), nullable=True, default="full")
    leave_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    leave_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    break_ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    break_used_seconds: Mapped[int] = mapped_column(Integer, nullable=True, default=0)
    active_break_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    lunch_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=0)
    power1_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=0)
    power2_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=0)
    half_slot: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    short_start_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    short_end_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    short_leave_hours: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=0.0)
    leave_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    is_absent: Mapped[int] = mapped_column(SmallInteger, nullable=True, default=0)
    in_latitude: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 8), nullable=True)
    in_longitude: Mapped[Optional[Decimal]] = mapped_column(Numeric(11, 8), nullable=True)
    out_latitude: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 8), nullable=True)
    out_longitude: Mapped[Optional[Decimal]] = mapped_column(Numeric(11, 8), nullable=True)
    in_location: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    out_location: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    missed_punch_warning_no: Mapped[int] = mapped_column(Integer, nullable=True, default=0)
    missed_punch_penalty_hours: Mapped[float] = mapped_column(Float, nullable=True, default=0.0)
    break_deduction_hours: Mapped[float] = mapped_column(Float, nullable=True, default=0.0)
    break_deduction_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
