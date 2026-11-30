from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional
from pydantic import BaseModel


class MarkInRequest(BaseModel):
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None


class BreakRequest(BaseModel):
    break_type: str  # "lunch", "power1", "power2"


class AdminAttendanceUpdate(BaseModel):
    employee_id: str
    in_time: Optional[datetime] = None
    out_time: Optional[datetime] = None
    lunch_minutes: int = 0
    power1_minutes: int = 0
    power2_minutes: int = 0
    ot_in: Optional[datetime] = None
    ot_out: Optional[datetime] = None
    is_paid_leave: int = 0
    leave_duration: Optional[str] = "full"
    leave_type: Optional[str] = None
    leave_reason: Optional[str] = None
    is_absent: int = 0


class AttendanceOut(BaseModel):
    id: int
    employee_id: Optional[str] = None
    att_date: Optional[date] = None
    in_time: Optional[datetime] = None
    out_time: Optional[datetime] = None
    lunch_minutes: int = 0
    power1_minutes: int = 0
    power2_minutes: int = 0
    worked_hours: float = 0.0
    productive_hours: float = 0.0
    additional_hours: float = 0.0
    ot_in: Optional[datetime] = None
    ot_out: Optional[datetime] = None
    break_started_at: Optional[datetime] = None
    break_ended_at: Optional[datetime] = None
    break_total_seconds: int = 0
    break_used_seconds: int = 0
    auto_ot_hours: Decimal = Decimal("0.00")
    manual_ot_hours: Decimal = Decimal("0.00")
    total_ot_hours: Decimal = Decimal("0.00")
    is_paid_leave: int = 0
    leave_duration: Optional[str] = "full"
    leave_type: Optional[str] = None
    leave_reason: Optional[str] = None
    is_absent: int = 0
    in_location: Optional[str] = None
    out_location: Optional[str] = None

    model_config = {"from_attributes": True}
