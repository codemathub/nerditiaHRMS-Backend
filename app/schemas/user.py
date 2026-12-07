from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from pydantic import BaseModel, EmailStr


class UserCreate(BaseModel):
    employee_id: Optional[str] = None
    login_user_name: str
    user_name: str
    user_email: EmailStr
    phone_no: Optional[str] = None
    salary: Decimal = Decimal("0.00")
    productive_time: Decimal = Decimal("8.00")
    shift_id: Optional[int] = None
    password: str
    user_type: int = 5
    user_status: int = 1
    department_id: Optional[int] = None
    designation_id: Optional[int] = None
    designation: Optional[str] = None
    joining_date: Optional[date] = None
    bank_name: Optional[str] = None
    account_holder_name: Optional[str] = None
    account_no: Optional[str] = None
    ifsc_code: Optional[str] = None
    paid_leave_balance: Decimal = Decimal("0.00")
    half_first_work_hours: Optional[float] = None
    half_first_start_time: Optional[str] = None
    half_first_end_time: Optional[str] = None
    half_first_allowed_breaks: Optional[str] = None
    half_second_work_hours: Optional[float] = None
    half_second_start_time: Optional[str] = None
    half_second_end_time: Optional[str] = None
    half_second_allowed_breaks: Optional[str] = None
    half_day_ot_buffer_hours: Optional[float] = None
    short_leave_ot_buffer_hours: Optional[float] = None
    short_leave_can_cover: Optional[int] = None


class UserUpdate(BaseModel):
    login_user_name: Optional[str] = None
    user_name: Optional[str] = None
    user_email: Optional[EmailStr] = None
    phone_no: Optional[str] = None
    salary: Optional[Decimal] = None
    productive_time: Optional[Decimal] = None
    shift_id: Optional[int] = None
    user_type: Optional[int] = None
    user_status: Optional[int] = None
    department_id: Optional[int] = None
    designation_id: Optional[int] = None
    designation: Optional[str] = None
    joining_date: Optional[date] = None
    bank_name: Optional[str] = None
    account_holder_name: Optional[str] = None
    account_no: Optional[str] = None
    ifsc_code: Optional[str] = None
    paid_leave_balance: Optional[Decimal] = None
    half_first_work_hours: Optional[float] = None
    half_first_start_time: Optional[str] = None
    half_first_end_time: Optional[str] = None
    half_first_allowed_breaks: Optional[str] = None
    half_second_work_hours: Optional[float] = None
    half_second_start_time: Optional[str] = None
    half_second_end_time: Optional[str] = None
    half_second_allowed_breaks: Optional[str] = None
    half_day_ot_buffer_hours: Optional[float] = None
    short_leave_ot_buffer_hours: Optional[float] = None
    short_leave_can_cover: Optional[int] = None


class UserStatusUpdate(BaseModel):
    user_status: int


class PasswordResetRequest(BaseModel):
    new_password: str
    current_password: Optional[str] = None
