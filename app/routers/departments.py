from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.department import Department, Designation
from app.models.user import User, UserRole

router = APIRouter(tags=["Departments & Designations"])


class DepartmentCreate(BaseModel):
    name: str
    description: Optional[str] = None


class DesignationCreate(BaseModel):
    department_id: int
    name: str


@router.get("/departments")
async def list_departments(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    depts_res = await db.execute(select(Department).order_by(Department.name.asc()))
    desigs_res = await db.execute(select(Designation).order_by(Designation.name.asc()))
    desigs = desigs_res.scalars().all()
    by_dept: dict[int, list] = {}
    for d in desigs:
        by_dept.setdefault(d.department_id, []).append({"id": d.id, "department_id": d.department_id, "name": d.name})

    return [
        {
            "id": dept.id,
            "name": dept.name,
            "description": dept.description,
            "designations": by_dept.get(dept.id, []),
        }
        for dept in depts_res.scalars().all()
    ]


@router.post("/departments", status_code=201)
async def create_department(
    payload: DepartmentCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    name = payload.name.strip()
    dup = await db.execute(select(Department).where(Department.name == name))
    if dup.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Department already exists")
    dept = Department(name=name, description=payload.description)
    db.add(dept)
    await db.commit()
    await db.refresh(dept)
    return dept


@router.delete("/departments/{dept_id}")
async def delete_department(
    dept_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN)),
):
    res = await db.execute(select(Department).where(Department.id == dept_id))
    dept = res.scalar_one_or_none()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    await db.delete(dept)
    await db.commit()
    return {"message": "Department deleted"}


@router.get("/designations")
async def list_designations(
    department_id: Optional[int] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(Designation).order_by(Designation.name.asc())
    if department_id is not None:
        stmt = stmt.where(Designation.department_id == department_id)
    res = await db.execute(stmt)
    return res.scalars().all()


@router.post("/designations", status_code=201)
async def create_designation(
    payload: DesignationCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    dept_res = await db.execute(select(Department).where(Department.id == payload.department_id))
    if not dept_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Department not found")
    name = payload.name.strip()
    dup = await db.execute(
        select(Designation).where(
            Designation.department_id == payload.department_id,
            Designation.name == name,
        )
    )
    if dup.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Designation already exists in this department")
    desig = Designation(department_id=payload.department_id, name=name)
    db.add(desig)
    await db.commit()
    await db.refresh(desig)
    return desig


@router.delete("/designations/{desig_id}")
async def delete_designation(
    desig_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.HR)),
):
    res = await db.execute(select(Designation).where(Designation.id == desig_id))
    desig = res.scalar_one_or_none()
    if not desig:
        raise HTTPException(status_code=404, detail="Designation not found")
    await db.delete(desig)
    await db.commit()
    return {"message": "Designation deleted"}
