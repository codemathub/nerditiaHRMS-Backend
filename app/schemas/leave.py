from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from pydantic import BaseModel


class LeaveRequestCreate(BaseModel):
    from_date: date
    to_date: date
    reason: str
    leave_type: str = "full"  # full, half, short
    is_paid: int = 1


class IssuePaidLeaveRequest(BaseModel):
    employee_id: str
    leave_date: date
    leave_duration: str = "full"  # full, half
    reason: Optional[str] = "HR Issued Paid Leave"


class TakePaidLeaveRequest(BaseModel):
    leave_date: Optional[date] = None
    leave_duration: str = "full"
    reason: Optional[str] = "Self Paid Leave"


class LeaveRequestOut(BaseModel):
    id: int
    employee_id: str
    from_date: date
    to_date: date
    reason: str
    status: str
    hr_employee_id: Optional[str] = None
    processed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    leave_type: Optional[str] = "full"
    is_paid: int = 1
    employee_name: Optional[str] = None

    model_config = {"from_attributes": True}


class HolidayCreate(BaseModel):
    holiday_date: date
    title: str
    type: str = "festival"  # festival, weekly_off, emergency


class HolidayOut(BaseModel):
    id: int
    holiday_date: date
    title: str
    type: Optional[str] = None

    model_config = {"from_attributes": True}
