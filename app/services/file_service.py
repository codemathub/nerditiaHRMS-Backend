import re
import time
import uuid
from pathlib import Path
from typing import List
from fastapi import HTTPException, UploadFile
from app.config import settings

ALLOWED_UPLOAD_EXTENSIONS = {
    "jpg", "jpeg", "png", "webp", "gif", "heic", "heif",
    "pdf", "doc", "docx", "xls", "xlsx", "txt", "csv",
}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


async def save_upload_file(upload: UploadFile, subdir: str, index: int = 0) -> str:
    """Validate and save an UploadFile under upload_path/{subdir}/ and return relative path."""
    clean_subdir = "/".join(p for p in Path(subdir).parts if p not in ("", ".", ".."))
    target_dir = (settings.upload_path / clean_subdir).resolve()
    upload_root = settings.upload_path.resolve()
    if target_dir != upload_root and upload_root not in target_dir.parents:
        raise HTTPException(status_code=400, detail="Invalid upload directory")
    target_dir.mkdir(parents=True, exist_ok=True)

    original = Path(upload.filename or "file").name
    ext = Path(original).suffix.lstrip(".").lower()
    if not ext or ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '.{ext or 'unknown'}'. Allowed: images, PDF, Office docs, txt/csv.",
        )

    content = await upload.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File exceeds 10 MB upload size limit")

    safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(original).stem)[:50] or "file"
    ts = int(time.time())
    uid = uuid.uuid4().hex[:6]
    safe_name = f"{ts}_{uid}_{index}_{safe_stem}.{ext}"
    dest = target_dir / safe_name

    dest.write_bytes(content)
    return f"{clean_subdir}/{safe_name}" if clean_subdir else safe_name


async def save_multiple_files(files: List[UploadFile], subdir: str) -> List[str]:
    saved = []
    for idx, f in enumerate(files):
        if f and f.filename:
            rel = await save_upload_file(f, subdir, idx)
            saved.append(rel)
    return saved
