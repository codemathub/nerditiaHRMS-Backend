from datetime import date
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.user import User, UserRole
from app.services.salary_service import compute_employee_monthly_report

router = APIRouter(prefix="/reports", tags=["Reports"])


def _parse_month(month: Optional[str]) -> tuple[int, int]:
    if month and len(month) == 7 and "-" in month:
        y, m = month.split("-")
        return int(y), int(m)
    today = date.today()
    return today.year, today.month


@router.get("/my-attendance")
async def my_attendance_report(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    year, mon = _parse_month(month)
    return await compute_employee_monthly_report(db, current_user, year, mon)


@router.get("/admin-report")
async def admin_salary_report(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    employee_id: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    year, mon = _parse_month(month)
    stmt = select(User).where(User.user_type != UserRole.MASTER_ADMIN, User.user_status == 1)
    if employee_id:
        stmt = stmt.where(User.employee_id == employee_id)
    stmt = stmt.order_by(User.user_name.asc())

    res = await db.execute(stmt)
    employees = res.scalars().all()

    reports = []
    grand_total_salary = 0
    for emp in employees:
        rep = await compute_employee_monthly_report(db, emp, year, mon)
        grand_total_salary += rep["total_salary"]
        reports.append(rep)

    return {
        "month": f"{year:04d}-{mon:02d}",
        "employee_count": len(reports),
        "grand_total_salary": grand_total_salary,
        "employees": reports,
    }
