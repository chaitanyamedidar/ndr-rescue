"""Picks up new NDRs by polling. The TMS webhook drops events, so polling is the source of truth."""
from __future__ import annotations

from typing import Any

from app import obs
from app.engine.machine import Engine
from app.store import Store


async def poll_once(client: Any, engine: Engine, store: Store, tms_key: str, max_new: int) -> int:
    """Page through open NDRs and open a conversation for each one we have not seen.

    De-duplicates on the stable NDR id, so a repeat poll (or the same NDR on two pages) is harmless.
    Stops after `max_new` so one cycle cannot flood customers or spend the whole rate limit.
    """
    opened = seen = 0
    async for ndr in client.list_ndrs("open"):
        seen += 1
        if store.find_by_ndr(ndr.ndr_id):
            continue
        await engine.start(ndr, tms_key, "poll")
        opened += 1
        if opened >= max_new:
            break
    obs.log("poll", outcome="ok", opened=opened, seen=seen)
    return opened
