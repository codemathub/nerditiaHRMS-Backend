import json
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import require_role
from app.models.graphic_upload import GraphicUpload
from app.models.user import User, UserRole
from app.services.file_service import is_b2_enabled, read_b2_file, save_multiple_files

router = APIRouter(prefix="/graphics", tags=["Graphics"])


def _parse_images(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    items: List[str] = []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            items = [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    if not items:
        items = [x.strip() for x in raw.split(",") if x.strip()]
    # Normalize legacy bare filenames (stored in banners/) and strip leading uploads/
    normalized = []
    for item in items:
        clean = item.lstrip("/")
        if clean.startswith("uploads/"):
            clean = clean[len("uploads/"):]
        if "/" not in clean:
            clean = f"banners/{clean}"
        normalized.append(clean)
    return normalized


@router.post("/upload", status_code=201)
async def upload_graphics(
    title: str = Form(...),
    remark: Optional[str] = Form(default=None),
    files: List[UploadFile] = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.GRAPHIC_EXEC)),
):
    saved = await save_multiple_files(files, "banners")
    g = GraphicUpload(
        title=title.strip(),
        images=json.dumps(saved),
        uploaded_by=current_user.employee_id,
        status="unused",
        remark=remark,
    )
    db.add(g)
    await db.commit()
    await db.refresh(g)
    return {
        "id": g.id,
        "title": g.title,
        "images": saved,
        "uploaded_by": g.uploaded_by,
        "status": g.status,
        "remark": g.remark,
        "created_at": g.created_at,
    }


@router.get("")
async def list_graphics(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.GRAPHIC_EXEC, UserRole.SOCIAL_EXEC)),
):
    res = await db.execute(select(GraphicUpload).order_by(GraphicUpload.id.desc()))
    return [
        {
            "id": g.id,
            "title": g.title,
            "images": _parse_images(g.images),
            "uploaded_by": g.uploaded_by,
            "status": g.status,
            "remark": g.remark,
            "created_at": g.created_at,
        }
        for g in res.scalars().all()
    ]


@router.patch("/{graphic_id}/mark-used")
async def mark_graphic_used(
    graphic_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.SOCIAL_EXEC)),
):
    res = await db.execute(select(GraphicUpload).where(GraphicUpload.id == graphic_id))
    g = res.scalar_one_or_none()
    if not g:
        raise HTTPException(status_code=404, detail="Graphic not found")
    g.status = "used"
    await db.commit()
    return {"id": g.id, "status": g.status}


@router.get("/{graphic_id}/download")
async def download_graphic(
    graphic_id: int,
    index: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.MASTER_ADMIN, UserRole.GRAPHIC_EXEC, UserRole.SOCIAL_EXEC)),
):
    res = await db.execute(select(GraphicUpload).where(GraphicUpload.id == graphic_id))
    g = res.scalar_one_or_none()
    if not g:
        raise HTTPException(status_code=404, detail="Graphic not found")
    imgs = _parse_images(g.images)
    if index < 0 or not imgs or index >= len(imgs):
        raise HTTPException(status_code=404, detail="Image file not found")
    upload_root = settings.upload_path.resolve()
    file_path = (upload_root / imgs[index]).resolve()
    if upload_root not in file_path.parents:
        raise HTTPException(status_code=404, detail="File not found")
    if file_path.is_file():
        return FileResponse(path=str(file_path), filename=file_path.name)
    if is_b2_enabled():
        b2_obj = await read_b2_file(imgs[index])
        if b2_obj is not None:
            data, ctype = b2_obj
            return Response(
                content=data,
                media_type=ctype,
                headers={"Content-Disposition": f'attachment; filename="{file_path.name}"'},
            )
    raise HTTPException(status_code=404, detail="File missing")
