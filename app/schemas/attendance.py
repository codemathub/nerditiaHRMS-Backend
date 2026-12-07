from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional
from pydantic import BaseModel


class MarkInRequest(BaseModel):
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None
    location_name: Optional[str] = None
    accuracy: Optional[float] = None


class MarkOutRequest(BaseModel):
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None
    location_name: Optional[str] = None
    accuracy: Optional[float] = None


class BreakRequest(BaseModel):
    break_type: str  # "lunch", "power1", "power2"
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None
    accuracy: Optional[float] = None


class BreakEndRequest(BaseModel):
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None
    accuracy: Optional[float] = None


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
    half_slot: Optional[str] = None
    short_start_time: Optional[str] = None
    short_end_time: Optional[str] = None
    short_leave_hours: Optional[float] = 0.0
    leave_type: Optional[str] = None
    leave_reason: Optional[str] = None
    leave_status: Optional[str] = None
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
    lunch_seconds: Optional[int] = 0
    power1_seconds: Optional[int] = 0
    power2_seconds: Optional[int] = 0
    active_break_type: Optional[str] = None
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
    half_slot: Optional[str] = None
    short_start_time: Optional[str] = None
    short_end_time: Optional[str] = None
    short_leave_hours: Optional[float] = 0.0
    leave_type: Optional[str] = None
    leave_reason: Optional[str] = None
    leave_status: Optional[str] = None
    is_absent: int = 0
    in_location: Optional[str] = None
    out_location: Optional[str] = None
    missed_punch_warning_no: Optional[int] = 0
    missed_punch_penalty_hours: Optional[float] = 0.0
    break_deduction_hours: Optional[float] = 0.0
    break_deduction_reason: Optional[str] = None

    model_config = {"from_attributes": True}
