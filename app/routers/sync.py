import asyncio
import json
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse

from app.dependencies import get_current_user
from app.models.user import User
from app.services.sync_service import get_sync_snapshot, subscribe_sync, unsubscribe_sync

router = APIRouter(prefix="/sync", tags=["Sync"])


@router.get("/state")
async def get_sync_state(
    response: Response,
    current_user: User = Depends(get_current_user),
):
    """Lightweight version pulse used by Web & Mobile clients to auto-refresh on any change."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return get_sync_snapshot()


@router.get("/stream")
async def stream_sync_events(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Server-Sent Events (SSE) stream pushing real-time domain version updates."""
    entry = subscribe_sync()
    _, q = entry

    async def event_generator():
        try:
            initial = json.dumps(get_sync_snapshot())
            yield f"data: {initial}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    snap = await asyncio.wait_for(q.get(), timeout=20.0)
                    if snap is None:
                        break
                    yield f"data: {json.dumps(snap)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            unsubscribe_sync(entry)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
