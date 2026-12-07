import asyncio
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import List, Optional, Tuple
from fastapi import HTTPException, UploadFile
from app.config import settings

ALLOWED_UPLOAD_EXTENSIONS = {
    "jpg", "jpeg", "png", "webp", "gif", "heic", "heif",
    "pdf", "doc", "docx", "xls", "xlsx", "txt", "csv",
}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB

_s3_client = None


def is_b2_enabled() -> bool:
    return bool(
        settings.B2_ENDPOINT
        and settings.B2_KEY_ID
        and settings.B2_APP_KEY
        and settings.B2_BUCKET_NAME
    )


def _get_s3_client():
    global _s3_client
    if _s3_client is None:
        import inspect
        import boto3
        from botocore.config import Config

        cfg_kwargs = {
            "signature_version": "s3v4",
            "s3": {"addressing_style": "path"},
        }
        sig = inspect.signature(Config)
        if "request_checksum_calculation" in sig.parameters:
            cfg_kwargs["request_checksum_calculation"] = "when_required"
        if "response_checksum_validation" in sig.parameters:
            cfg_kwargs["response_checksum_validation"] = "when_required"

        _s3_client = boto3.client(
            "s3",
            endpoint_url=settings.B2_ENDPOINT.strip(),
            region_name=(settings.B2_REGION or "us-east-005").strip(),
            aws_access_key_id=settings.B2_KEY_ID.strip(),
            aws_secret_access_key=settings.B2_APP_KEY.strip(),
            config=Config(**cfg_kwargs),
        )
    return _s3_client


def _build_b2_key(rel_path: str) -> str:
    clean_rel = "/".join(p for p in Path(rel_path).parts if p not in ("", ".", ".."))
    folder = (settings.B2_FOLDER or "").strip().strip("/")
    return f"{folder}/{clean_rel}" if folder else clean_rel


async def read_b2_file(rel_path: str) -> Optional[Tuple[bytes, str]]:
    """Fetch a file from Backblaze B2 by relative path, returning (bytes, content_type) or None."""
    if not is_b2_enabled():
        return None
    key = _build_b2_key(rel_path)

    def _fetch():
        client = _get_s3_client()
        resp = client.get_object(Bucket=settings.B2_BUCKET_NAME.strip(), Key=key)
        data = resp["Body"].read()
        ctype = resp.get("ContentType") or mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
        return data, ctype

    try:
        return await asyncio.to_thread(_fetch)
    except Exception:
        return None


async def save_upload_file(upload: UploadFile, subdir: str, index: int = 0) -> str:
    """Validate and save an UploadFile to Backblaze B2 (when configured) or local upload_path, returning relative path."""
    clean_subdir = "/".join(p for p in Path(subdir).parts if p not in ("", ".", ".."))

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
    rel_path = f"{clean_subdir}/{safe_name}" if clean_subdir else safe_name

    if is_b2_enabled():
        key = _build_b2_key(rel_path)
        ctype = upload.content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"

        def _put():
            client = _get_s3_client()
            client.put_object(
                Bucket=settings.B2_BUCKET_NAME.strip(),
                Key=key,
                Body=content,
                ContentType=ctype,
            )

        try:
            await asyncio.to_thread(_put)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Cloud storage upload failed: {exc}")
        return rel_path

    target_dir = (settings.upload_path / clean_subdir).resolve()
    upload_root = settings.upload_path.resolve()
    if target_dir != upload_root and upload_root not in target_dir.parents:
        raise HTTPException(status_code=400, detail="Invalid upload directory")
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / safe_name
    dest.write_bytes(content)
    return rel_path


async def save_multiple_files(files: List[UploadFile], subdir: str) -> List[str]:
    saved = []
    for idx, f in enumerate(files):
        if f and f.filename:
            rel = await save_upload_file(f, subdir, idx)
            saved.append(rel)
    return saved
