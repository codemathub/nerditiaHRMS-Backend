import time
from pathlib import Path
from typing import List
from fastapi import UploadFile
from app.config import settings


async def save_upload_file(upload: UploadFile, subdir: str, index: int = 0) -> str:
    """Save an UploadFile to backend/uploads/{subdir}/ and return relative path."""
    target_dir = settings.upload_path / subdir
    target_dir.mkdir(parents=True, exist_ok=True)

    original = Path(upload.filename or "file").name
    ext = Path(original).suffix.lstrip(".").lower() or "bin"
    ts = int(time.time())
    safe_name = f"{ts}_{ext}_{index}_{original}"
    dest = target_dir / safe_name

    content = await upload.read()
    dest.write_bytes(content)
    return f"{subdir}/{safe_name}"


async def save_multiple_files(files: List[UploadFile], subdir: str) -> List[str]:
    saved = []
    for idx, f in enumerate(files):
        if f and f.filename:
            rel = await save_upload_file(f, subdir, idx)
            saved.append(rel)
    return saved
