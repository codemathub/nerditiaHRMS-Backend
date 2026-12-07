import calendar
from datetime import date
from decimal import Decimal
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_hr_feature, require_role, user_has_hr_feature
from app.models.petty_cash import PettyCash, PettyCashDeposit, PettyCashOwnerExpense
from app.models.user import User, UserRole
from app.services.file_service import save_upload_file
from app.services.notification_service import create_notification, notify_admins_and_permitted_hr

router = APIRouter(tags=["Petty Cash"])


def _normalize_bill_path(p: Optional[str]) -> Optional[str]:
    if not p:
        return None
    clean = p.lstrip("/")
    if clean.startswith("uploads/"):
        clean = clean[len("uploads/"):]
    return clean


class BulkStatusUpdate(BaseModel):
    ids: List[int]
    status: str


class DepositCreate(BaseModel):
    user_id: int
    amount: Decimal
    notes: Optional[str] = None


@router.get("/petty-cash")
async def list_petty_cash(
    month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    user_id: Optional[int] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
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
    if status_filter:
        stmt = stmt.where(PettyCash.status == status_filter)

    res = await db.execute(stmt.order_by(PettyCash.id.desc()))
    return [
        {
            "id": pc.id,
            "user_id": pc.user_id,
            "user_name": uname,
            "employee_id": emp_id,
            "entered_by": pc.entered_by,
            "amount": float(pc.amount),
            "item_name": pc.item_name,
            "purchase_date": pc.purchase_date,
            "bill_path": _normalize_bill_path(pc.bill_path),
            "status": pc.status,
            "created_at": pc.created_at,
        }
        for pc, uname, emp_id in res.all()
    ]


@router.get("/petty-cash/my")
async def my_petty_cash(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(PettyCash).where(PettyCash.user_id == current_user.user_id).order_by(PettyCash.id.desc())
    )
    dep_res = await db.execute(
        select(PettyCashDeposit)
        .where(PettyCashDeposit.user_id == current_user.user_id)
        .order_by(PettyCashDeposit.id.desc())
    )
    return {
        "balance": float(current_user.petty_cash_balance),
        "expenses": res.scalars().all(),
        "deposits": dep_res.scalars().all(),
    }


@router.post("/petty-cash", status_code=201)
async def create_petty_cash(
    item_name: str = Form(...),
    amount: Decimal = Form(...),
    purchase_date: Optional[date] = Form(default=None),
    user_id: Optional[int] = Form(default=None),
    bill: Optional[UploadFile] = File(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than zero")
    can_manage_pc = await user_has_hr_feature(db, current_user, "manage_petty_cash")
    target_uid = user_id if (user_id and can_manage_pc) else current_user.user_id
    bill_path = await save_upload_file(bill, "petty_cash") if (bill and bill.filename) else None

    pc = PettyCash(
        user_id=target_uid,
        entered_by=current_user.user_id,
        amount=amount,
        item_name=item_name.strip(),
        purchase_date=purchase_date or date.today(),
        bill_path=bill_path,
        status="pending",
    )
    db.add(pc)
    await db.flush()
    await notify_admins_and_permitted_hr(
        db,
        from_employee_id=current_user.employee_id,
        notif_type="petty_cash_submitted",
        title="New Petty Cash Claim",
        message=f"{current_user.user_name} submitted ₹{amount} for '{pc.item_name}'.",
        reference_id=pc.id,
        hr_permission_key="manage_petty_cash",
    )
    await db.commit()
    await db.refresh(pc)
    return pc


@router.patch("/petty-cash/bulk-status")
async def bulk_update_petty_cash_status(
    payload: BulkStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_petty_cash")),
):
    """Fixed SQL injection from petty-cash-list.php: uses parameterized SQLAlchemy query."""
    if payload.status not in ("pending", "approved", "rejected", "paid"):
        raise HTTPException(status_code=400, detail="Invalid status")
    if not payload.ids:
        return {"updated": 0}

    res = await db.execute(select(PettyCash).where(PettyCash.id.in_(payload.ids)))
    items = res.scalars().all()
    user_ids = {item.user_id for item in items if item.user_id}
    u_map = {}
    if user_ids:
        u_res = await db.execute(select(User).where(User.user_id.in_(user_ids)))
        u_map = {u.user_id: u for u in u_res.scalars().all()}

    for item in items:
        old_status = item.status
        item.status = payload.status
        u = u_map.get(item.user_id)
        # Deduct from user's petty cash balance when marked paid (if not already paid)
        if payload.status == "paid" and old_status != "paid" and u:
            u.petty_cash_balance = Decimal(u.petty_cash_balance) - Decimal(item.amount)
        if u and u.employee_id and u.employee_id != current_user.employee_id:
            await create_notification(
                db,
                from_employee_id=current_user.employee_id,
                to_employee_id=u.employee_id,
                notif_type="petty_cash_status",
                title=f"Petty Cash {payload.status.title()}",
                message=f"Your petty cash claim '{item.item_name}' (₹{item.amount}) was marked {payload.status}.",
                reference_id=item.id,
            )

    if items:
        await notify_admins_and_permitted_hr(
            db,
            from_employee_id=current_user.employee_id,
            notif_type="petty_cash_status",
            title=f"Petty Cash Marked {payload.status.title()}",
            message=f"{current_user.user_name} marked {len(items)} petty cash claim(s) as {payload.status}.",
            reference_id=items[0].id,
            hr_permission_key="manage_petty_cash",
        )

    await db.commit()
    return {"updated": len(items), "status": payload.status}


@router.post("/petty-cash/deposit", status_code=201)
async def create_deposit(
    payload: DepositCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_hr_feature("manage_petty_cash")),
):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Deposit amount must be greater than zero")
    u_res = await db.execute(select(User).where(User.user_id == payload.user_id))
    u = u_res.scalar_one_or_none()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")

    dep = PettyCashDeposit(
        user_id=payload.user_id,
        amount=payload.amount,
        notes=payload.notes,
        entered_by=current_user.user_id,
    )
    db.add(dep)
    u.petty_cash_balance = Decimal(u.petty_cash_balance) + Decimal(payload.amount)

    await db.commit()
    await db.refresh(dep)
    return {"deposit": dep, "new_balance": float(u.petty_cash_balance)}


@router.get("/owner-expenses")
async def list_owner_expenses(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    res = await db.execute(select(PettyCashOwnerExpense).order_by(PettyCashOwnerExpense.id.desc()))
    return res.scalars().all()


@router.post("/owner-expenses", status_code=201)
async def create_owner_expense(
    item_name: str = Form(...),
    amount: Decimal = Form(...),
    expense_date: date = Form(...),
    payment_mode: str = Form(default="petty_cash"),
    status: str = Form(default="paid"),
    bill: Optional[UploadFile] = File(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than zero")
    bill_path = await save_upload_file(bill, "petty_cash") if (bill and bill.filename) else None
    exp = PettyCashOwnerExpense(
        user_id=current_user.user_id,
        amount=amount,
        item_name=item_name.strip(),
        expense_date=expense_date,
        payment_mode=payment_mode,
        status=status,
        bill_path=bill_path,
        entered_by=current_user.user_id,
    )
    db.add(exp)
    await db.commit()
    await db.refresh(exp)
    return exp


@router.patch("/owner-expenses/bulk-status")
async def bulk_update_owner_expenses(
    payload: BulkStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    if payload.status not in ("paid", "pending"):
        raise HTTPException(status_code=400, detail="Invalid status")
    res = await db.execute(select(PettyCashOwnerExpense).where(PettyCashOwnerExpense.id.in_(payload.ids)))
    items = res.scalars().all()
    for item in items:
        item.status = payload.status
    await db.commit()
    return {"updated": len(items)}
