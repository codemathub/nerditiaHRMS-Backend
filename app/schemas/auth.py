from datetime import date, datetime
from decimal import Decimal
from typing import Dict, Optional
from pydantic import BaseModel


class LoginRequest(BaseModel):
    login_user_name: str
    password: str
    client_type: Optional[str] = "web"  # "web" or "mobile"


class ProfileUpdateRequest(BaseModel):
    user_name: Optional[str] = None
    user_email: Optional[str] = None
    phone_no: Optional[str] = None
    profile_image: Optional[str] = None


class UserOut(BaseModel):
    user_id: int
    employee_id: str
    login_user_name: str
    user_name: str
    user_email: str
    phone_no: Optional[str] = None
    salary: Decimal
    productive_time: Decimal
    user_type: int
    user_status: int
    designation: Optional[str] = None
    department_id: Optional[int] = None
    designation_id: Optional[int] = None
    joining_date: Optional[date] = None
    bank_name: Optional[str] = None
    account_holder_name: Optional[str] = None
    account_no: Optional[str] = None
    ifsc_code: Optional[str] = None
    paid_leave_balance: Decimal
    petty_cash_balance: Decimal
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
    hr_permissions: Optional[Dict[str, bool]] = None
    profile_image: Optional[str] = None
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class LoginResponse(BaseModel):
    message: str
    access_token: str
    user: UserOut
