"""Structured logging: one JSON line per step. Ids and metadata only, never message text or PII."""
from __future__ import annotations

import contextvars
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
conversation_id: contextvars.ContextVar[str] = contextvars.ContextVar("conversation_id", default="-")
# Monotonic time by which the current turn must finish. Read by the TMS client.
turn_deadline: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar("turn_deadline", default=None)

_lock = threading.Lock()
_path: Optional[Path] = None

# Keys that must never be written, whatever a caller passes.
_FORBIDDEN = {"text", "phone", "address", "line1", "landmark", "pincode", "name", "api_key", "tms_key", "authorization"}


def configure(path: str) -> None:
    global _path
    _path = Path(path)
    _path.parent.mkdir(parents=True, exist_ok=True)


def new_request_id() -> str:
    rid = uuid.uuid4().hex[:12]
    request_id.set(rid)
    return rid


def log(step: str, **fields: Any) -> None:
    """Write one record. Forbidden keys are dropped so PII cannot be logged by accident."""
    record = {
        "ts": round(time.time(), 3),
        "request_id": request_id.get(),
        "conversation_id": conversation_id.get(),
        "step": step,
    }
    for key, value in fields.items():
        if key.lower() in _FORBIDDEN:
            continue
        record[key] = value
    line = json.dumps(record, ensure_ascii=False, default=str)
    if _path is None:
        return
    with _lock:
        with _path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
