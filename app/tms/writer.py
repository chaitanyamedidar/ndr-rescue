"""Makes sure each confirmed customer decision reaches the TMS exactly once.

Order of operations for one write, all under a lock for that shipment:
  1. read the shipment (pre-write check): refuse if it no longer allows the action,
     and send nothing if it already matches what we are about to write
  2. commit a write intent row (so a crash cannot lose track of it)
  3. POST with an Idempotency-Key; every retry reuses the same key
  4. if the response never arrives, read the shipment to see whether the write landed
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from app import obs
from app.store import Store
from app.tms.models import Pincode, Shipment, TmsError, TmsRejected, TmsUnavailable


class TmsPort(Protocol):
    async def get_shipment(self, awb: str) -> Shipment: ...
    async def check_pincode(self, pincode: str) -> Pincode: ...
    async def post_write(self, awb: str, action: str, payload: dict[str, Any], idem_key: str) -> Shipment: ...


@dataclass
class WriteResult:
    status: str                  # done | rejected | refused | retry | unknown
    code: str = ""               # TMS error code, or the reason for a refusal
    skipped: bool = False        # True when the shipment already matched and no POST was sent
    shipment: Optional[Shipment] = None


def idem_key(conversation_id: str, awb: str, action: str, payload: dict[str, Any], revision: int) -> str:
    """Deterministic key for one decision.

    - conversation_id: a second conversation on the same shipment restarts its revision at 1
    - revision: goes up with each confirmed decision, so slot A, then B, then A are three keys
    - never random and never per HTTP request: a retry must reuse the key or the TMS books twice
    """
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    raw = "|".join([conversation_id, awb, action, canonical, str(revision)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _norm(value: Optional[str]) -> str:
    return " ".join((value or "").lower().split())


def matches(shipment: Shipment, action: str, payload: dict[str, Any]) -> bool:
    """Does the shipment already show the state this write would produce?"""
    if action == "reattempt":
        na = shipment.next_attempt
        return (
            shipment.status == "REATTEMPT_SCHEDULED"
            and na is not None and na.date == payload.get("date") and na.slot == payload.get("slot")
        )
    if action == "address":
        a = shipment.address
        return (
            _norm(a.line1) == _norm(payload.get("line1"))
            and _norm(a.landmark) == _norm(payload.get("landmark"))
            and _norm(a.pincode) == _norm(payload.get("pincode"))
        )
    if action == "payment_mode":
        mode = (shipment.payment_mode or "").upper()
        return mode.startswith("PREPAID") or bool(shipment.payment_link)
    if action == "rto":
        return shipment.status == "RTO_CONFIRMED"
    if action == "opt_out":
        return shipment.opted_out
    return False


def refusal(shipment: Shipment, action: str) -> str:
    """Why the action no longer fits the shipment, or '' if it does. The TMS has no order guard."""
    if action == "opt_out":
        return ""
    if shipment.opted_out:
        return "opted_out"
    status = shipment.status
    if status in ("DELIVERED", "RTO_DELIVERED", "RTO_IN_TRANSIT"):
        return "shipment_closed"
    if status == "RTO_CONFIRMED" and action != "rto":
        return "rto_confirmed"
    return ""


class Writer:
    def __init__(self, store: Store):
        self.store = store
        self._awb_locks: dict[str, asyncio.Lock] = {}

    def _lock(self, awb: str) -> asyncio.Lock:
        return self._awb_locks.setdefault(awb, asyncio.Lock())

    async def execute(self, tms: TmsPort, *, conversation_id: str, awb: str, action: str,
                      payload: dict[str, Any], revision: int) -> WriteResult:
        key = idem_key(conversation_id, awb, action, payload, revision)
        async with self._lock(awb):
            existing = self.store.get_intent(key)
            if existing and existing["status"] == "done":
                return WriteResult("done", skipped=True)

            # 1. pre-write check
            try:
                shipment = await tms.get_shipment(awb)
            except TmsError as exc:
                # Nothing has been sent to the TMS yet, so this is safe to try again with the same key.
                obs.log("write", action=action, outcome="precheck_failed", error_type=exc.code)
                return WriteResult("retry", code="precheck_unavailable")
            why = refusal(shipment, action)
            if why:
                obs.log("write", action=action, outcome="refused", reason=why)
                return WriteResult("refused", code=why, shipment=shipment)
            if matches(shipment, action, payload):
                self.store.insert_intent(conversation_id=conversation_id, awb=awb, action=action,
                                         payload=payload, revision=revision, idem_key=key,
                                         status="done", note="already_matched")
                self.store.update_intent(key, status="done", note="already_matched")
                obs.log("write", action=action, outcome="skipped_already_matched", revision=revision)
                return WriteResult("done", skipped=True, shipment=shipment)

            # 2. intent committed before the HTTP call
            self.store.insert_intent(conversation_id=conversation_id, awb=awb, action=action,
                                     payload=payload, revision=revision, idem_key=key)

            # 3. the write; the client retries 5xx / timeouts with this same key
            try:
                self.store.update_intent(key, status="pending", bump_attempts=True)
                after = await tms.post_write(awb, action, payload, key)
                self.store.update_intent(key, status="done")
                obs.log("write", action=action, outcome="done", revision=revision)
                return WriteResult("done", shipment=after)
            except TmsRejected as exc:
                self.store.update_intent(key, status="rejected", last_error=exc.code)
                obs.log("write", action=action, outcome="rejected", error_type=exc.code)
                return WriteResult("rejected", code=exc.code)
            except TmsUnavailable as exc:
                # 4. the response may have been lost after the write was applied: look
                try:
                    now = await tms.get_shipment(awb)
                except TmsError:
                    self.store.update_intent(key, status="unknown", last_error=exc.code)
                    obs.log("write", action=action, outcome="unknown", error_type=exc.code)
                    return WriteResult("unknown", code=exc.code)
                if matches(now, action, payload):
                    self.store.update_intent(key, status="done", note="verified_by_read")
                    obs.log("write", action=action, outcome="done_verified_by_read", revision=revision)
                    return WriteResult("done", shipment=now)
                self.store.update_intent(key, status="unknown", last_error=exc.code)
                obs.log("write", action=action, outcome="unknown", error_type=exc.code)
                return WriteResult("unknown", code=exc.code)
            except TmsError as exc:  # 401 / 404
                self.store.update_intent(key, status="unknown", last_error=exc.code)
                obs.log("write", action=action, outcome="unknown", error_type=exc.code)
                return WriteResult("unknown", code=exc.code)

    async def reconcile_pending(self, client_for: Any) -> int:
        """Startup recovery. Reads only: a pending write is never re-sent, because a newer decision
        may have been made since. A mismatch becomes `unknown` and the conversation goes to ops."""
        fixed = 0
        for intent in self.store.intents_by_status("pending"):
            conv = self.store.get_conversation(intent["conversation_id"])
            if not conv:
                continue
            try:
                shipment = await client_for(conv["tms_key"]).get_shipment(intent["awb"])
            except TmsError:
                continue  # leave pending; the next start will try again
            if matches(shipment, intent["action"], intent["payload"]):
                self.store.update_intent(intent["idem_key"], status="done", note="reconciled_by_read")
            else:
                self.store.update_intent(intent["idem_key"], status="unknown", last_error="reconcile_mismatch")
                if conv["status"] not in ("opted_out", "closed", "human"):
                    self.store.update_conversation(conv["id"], status="needs_ops", attention_reason="write_unknown")
                self.store.add_event(intent["awb"], conv["id"], "write_unknown",
                                     "A write could not be confirmed after a restart", write_status="unknown")
            fixed += 1
        return fixed
