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
    half_slot: Optional[str] = None  # first_half, second_half
    short_start_time: Optional[str] = None  # HH:MM
    short_end_time: Optional[str] = None  # HH:MM
    short_hours: Optional[float] = None
    attachment_url: Optional[str] = None


class IssuePaidLeaveRequest(BaseModel):
    employee_id: str
    leave_date: date
    leave_duration: str = "full"  # full, half
    half_slot: Optional[str] = None
    reason: Optional[str] = "HR Issued Paid Leave"


class TakePaidLeaveRequest(BaseModel):
    leave_date: Optional[date] = None
    leave_duration: str = "full"
    half_slot: Optional[str] = None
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
    half_slot: Optional[str] = None
    short_start_time: Optional[str] = None
    short_end_time: Optional[str] = None
    short_hours: Optional[float] = 0.0
    attachment_url: Optional[str] = None
    employee_name: Optional[str] = None
    message_count: Optional[int] = 0

    model_config = {"from_attributes": True}


class LeaveMessageOut(BaseModel):
    id: int
    leave_id: int
    sender_employee_id: str
    sender_name: Optional[str] = None
    sender_role: int
    sender_role_label: Optional[str] = None
    message: Optional[str] = None
    attachment_url: Optional[str] = None
    created_at: datetime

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
