from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from sqlalchemy import Date, DateTime, Float, Integer, Numeric, SmallInteger, String, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class UserRole:
    MASTER_ADMIN = 1
    MANAGER = 2
    HR = 3
    TEAM_LEADER = 4
    EXECUTIVE = 5
    GRAPHIC_EXEC = 6
    SOCIAL_EXEC = 7

    LABELS = {
        1: "Master Admin",
        2: "Manager",
        3: "HR",
        4: "Team Leader",
        5: "Executive",
        6: "Graphic Executive",
        7: "Social Media Executive",
    }


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(String(299), unique=True, nullable=False, index=True)
    login_user_name: Mapped[str] = mapped_column(String(233), nullable=False, index=True)
    user_name: Mapped[str] = mapped_column(String(100), nullable=False)
    user_email: Mapped[str] = mapped_column(String(150), unique=True, nullable=False)
    phone_no: Mapped[Optional[str]] = mapped_column(String(233), nullable=True)
    salary: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    productive_time: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False, default=Decimal("8.00"))
    shift_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    user_pass: Mapped[str] = mapped_column(String(255), nullable=False)
    user_salt: Mapped[str] = mapped_column(String(50), nullable=False)
    user_type: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    user_status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    designation: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    department_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    designation_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    joining_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    bank_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    account_holder_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    account_no: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    ifsc_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    create_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    paid_leave_balance: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("0.00"))
    profile_image: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    petty_cash_balance: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    # Optional per-employee policy overrides (None = use company Admin Settings)
    half_first_work_hours: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    half_first_start_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    half_first_end_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    half_first_allowed_breaks: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    half_second_work_hours: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    half_second_start_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    half_second_end_time: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    half_second_allowed_breaks: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    half_day_ot_buffer_hours: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    short_leave_ot_buffer_hours: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    short_leave_can_cover: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
