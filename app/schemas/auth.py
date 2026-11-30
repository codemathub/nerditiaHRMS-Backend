from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from pydantic import BaseModel


class LoginRequest(BaseModel):
    login_user_name: str
    password: str
    client_type: Optional[str] = "web"  # "web" or "mobile"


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
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class LoginResponse(BaseModel):
    message: str
    access_token: str
    user: UserOut
