import asyncio
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
import time
from typing import Dict, Iterable, Set, Tuple
import uuid

ALL_DOMAINS: Tuple[str, ...] = (
    "attendance",
    "leaves",
    "missed_punch",
    "tasks",
    "eod",
    "petty_cash",
    "owner_expenses",
    "holidays",
    "users",
    "graphics",
    "notifications",
    "settings",
    "reports",
)

_PREFIX_DOMAIN_MAP: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("/api/attendance", ("attendance", "reports")),
    ("/api/admin/attendance", ("attendance", "reports")),
    ("/api/leaves", ("leaves", "attendance", "reports", "notifications", "users")),
    ("/api/missed-punch", ("missed_punch", "attendance", "reports", "notifications")),
    ("/api/tasks", ("tasks", "notifications")),
    ("/api/eod", ("eod", "notifications")),
    ("/api/petty-cash", ("petty_cash", "users", "notifications")),
    ("/api/owner-expenses", ("owner_expenses",)),
    ("/api/holidays", ("holidays", "reports")),
    ("/api/users", ("users", "reports")),
    ("/api/departments", ("users",)),
    ("/api/designations", ("users",)),
    ("/api/auth/profile", ("users",)),
    ("/api/graphics", ("graphics",)),
    ("/api/notifications", ("notifications",)),
    ("/api/reports", ("reports",)),
    ("/api/admin/settings", ("settings", "reports", "attendance")),
    ("/api/admin-settings", ("settings", "reports", "attendance")),
    ("/api/admin/hr-permissions", ("settings", "users")),
)

_BOOT_ID = uuid.uuid4().hex[:12]
_SHARED_SYNC_FILE = Path(tempfile.gettempdir()) / "nerditia_sync_state.json"
_lock = Lock()
_seq = 1
_domain_versions: Dict[str, int] = {d: 1 for d in ALL_DOMAINS}
_updated_at_ms = int(time.time() * 1000)
_subscribers: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()


def _read_shared_state_locked() -> None:
    global _seq, _updated_at_ms
    try:
        if not _SHARED_SYNC_FILE.exists():
            return
        raw = json.loads(_SHARED_SYNC_FILE.read_text(encoding="utf-8"))
        file_seq = int(raw.get("seq") or 0)
        if file_seq > _seq:
            _seq = file_seq
            _updated_at_ms = int(raw.get("updated_at") or _updated_at_ms)
            incoming_domains = raw.get("domains") or {}
            for d in ALL_DOMAINS:
                v = int(incoming_domains.get(d) or _domain_versions[d])
                if v > _domain_versions[d]:
                    _domain_versions[d] = v
    except Exception:
        pass


def _write_shared_state_locked(snap: dict) -> None:
    try:
        tmp = _SHARED_SYNC_FILE.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(snap), encoding="utf-8")
        os.replace(tmp, _SHARED_SYNC_FILE)
    except Exception:
        pass


def subscribe_sync() -> Tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=32)
    entry = (loop, q)
    with _lock:
        _subscribers.add(entry)
    return entry


def unsubscribe_sync(entry: Tuple[asyncio.AbstractEventLoop, asyncio.Queue]) -> None:
    with _lock:
        _subscribers.discard(entry)


def signal_shutdown() -> None:
    """Wake all active SSE streams with None so uvicorn --reload shuts down immediately."""
    with _lock:
        subs = list(_subscribers)
    for loop, q in subs:
        try:
            def _stop(queue=q):
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                queue.put_nowait(None)

            loop.call_soon_threadsafe(_stop)
        except RuntimeError:
            pass


def _notify_subscribers_locked(snapshot: dict) -> None:
    for loop, q in list(_subscribers):
        try:
            def _put(queue=q, data=snapshot):
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                queue.put_nowait(data)

            loop.call_soon_threadsafe(_put)
        except RuntimeError:
            _subscribers.discard((loop, q))


def domains_for_path(path: str) -> Tuple[str, ...]:
    """Return all sync domains affected by a mutation at the given API path."""
    norm = path or ""
    for prefix, domains in _PREFIX_DOMAIN_MAP:
        if norm == prefix or norm.startswith(prefix + "/"):
            return domains
    return ()


def bump_domains(*domains: Iterable[str] | str) -> int:
    """Increment monotonic sequence numbers for one or more changed domains."""
    global _seq, _updated_at_ms
    flat: list[str] = []
    for item in domains:
        if isinstance(item, str):
            flat.append(item)
        else:
            flat.extend(item)
    valid = [d for d in flat if d in _domain_versions]
    with _lock:
        _read_shared_state_locked()
        _seq += 1
        for d in valid:
            _domain_versions[d] += 1
        _updated_at_ms = int(time.time() * 1000)
        snap = {
            "boot_id": _BOOT_ID,
            "seq": _seq,
            "updated_at": _updated_at_ms,
            "domains": dict(_domain_versions),
        }
        _write_shared_state_locked(snap)
        _notify_subscribers_locked(snap)
        return _seq


def bump_for_path(path: str) -> Tuple[str, ...]:
    """Resolve and bump domains matching a mutated endpoint path."""
    matched = domains_for_path(path)
    if matched:
        bump_domains(*matched)
    return matched


def get_sync_snapshot() -> dict:
    """Return a lightweight JSON snapshot of current domain change versions."""
    with _lock:
        _read_shared_state_locked()
        return {
            "boot_id": _BOOT_ID,
            "seq": _seq,
            "updated_at": _updated_at_ms,
            "domains": dict(_domain_versions),
        }
