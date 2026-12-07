from datetime import date
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import require_hr_feature
from app.models.user import User
from app.services.performance_service import (
    compute_employee_performance_detail,
    compute_performance_summary,
)

router = APIRouter(prefix="/performance", tags=["Performance & Discipline"])


def _parse_month(month: Optional[str]) -> tuple[int, int]:
    if not month:
        today = date.today()
        return today.year, today.month
    y, m = map(int, month.split("-"))
    if m < 1 or m > 12:
        raise HTTPException(status_code=400, detail="Invalid month format (expected YYYY-MM)")
    return y, m


@router.get("/summary")
async def get_performance_summary(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    department_id: Optional[int] = Query(default=None),
    employee_id: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("view_hr_performance")),
):
    """Real discipline & output metrics for HR & Master Admin (leaves, breaks, punctuality, EODs, tasks)."""
    year, mon = _parse_month(month)
    return await compute_performance_summary(
        db,
        year,
        mon,
        department_id=department_id,
        employee_id=employee_id,
    )


@router.get("/employee/{employee_id}")
async def get_employee_performance_detail(
    employee_id: str,
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("view_hr_performance")),
):
    """Per-employee daily attendance, break, punctuality, and EOD breakdown for HR & Master Admin."""
    year, mon = _parse_month(month)
    detail = await compute_employee_performance_detail(db, employee_id, year, mon)
    if not detail:
        raise HTTPException(status_code=404, detail="Employee not found or inactive")
    return detail
