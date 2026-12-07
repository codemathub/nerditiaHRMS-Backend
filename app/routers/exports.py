import calendar
import csv
import io
from datetime import date
from typing import Optional
from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import require_hr_feature
from app.models.petty_cash import PettyCash
from app.models.user import User

router = APIRouter(prefix="/export", tags=["Exports"])


@router.get("/petty-cash-csv")
async def export_petty_cash_csv(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    user_id: Optional[int] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_petty_cash")),
):
    stmt = select(PettyCash, User.user_name, User.employee_id).join(User, User.user_id == PettyCash.user_id)
    if month:
        y, m = map(int, month.split("-"))
        last_d = calendar.monthrange(y, m)[1]
        stmt = stmt.where(and_(PettyCash.purchase_date >= date(y, m, 1), PettyCash.purchase_date <= date(y, m, last_d)))
    if user_id:
        stmt = stmt.where(PettyCash.user_id == user_id)

    res = await db.execute(stmt.order_by(PettyCash.id.desc()))

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Employee ID", "Employee Name", "Item Name", "Amount", "Purchase Date", "Status", "Created At"])

    def _safe_csv_cell(val: object) -> str:
        s = "" if val is None else str(val)
        return f"'{s}" if s and s[0] in ("=", "+", "-", "@", "\t", "\r") else s

    for pc, uname, emp_id in res.all():
        writer.writerow([
            pc.id,
            _safe_csv_cell(emp_id),
            _safe_csv_cell(uname),
            _safe_csv_cell(pc.item_name),
            f"{float(pc.amount):.2f}",
            pc.purchase_date.isoformat() if pc.purchase_date else "",
            _safe_csv_cell(pc.status),
            pc.created_at.isoformat() if pc.created_at else "",
        ])

    output.seek(0)
    filename = f"petty_cash_{month or 'all'}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
