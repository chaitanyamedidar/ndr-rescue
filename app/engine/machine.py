"""The conversation state machine: one customer message in, at most one reply and one TMS write out.

Nothing here is decided by a model. A parser (rules first, the LLM only when rules are unsure) says
what the customer meant; this code decides what to do about it, validates it, asks the customer to
confirm, and only then writes to the TMS.

States: awaiting_reply -> awaiting_confirm -> resolved, plus needs_ops, human, closed, opted_out.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from app import obs
from app.config import Settings
from app.engine import validate
from app.engine.types import KnownPii, ParseContext, ParsedTurn
from app.store import Store, now_iso
from app.tms.models import Ndr, TmsError
from app.tms.writer import TmsPort, Writer

SILENT = ("opted_out", "closed", "human", "needs_ops")     # the agent neither replies nor writes
OPEN = ("awaiting_reply", "awaiting_confirm", "resolved")
MAX_RETRIES = 2      # unclear / off-topic / bad-detail turns before the desk gets it
MAX_CHANGES = 2      # changes of mind after a confirmed write before the desk gets it
EXPECTING_BY_REASON = {
    "CUSTOMER_NOT_REACHABLE": "slot",
    "FUTURE_DELIVERY_REQUESTED": "slot",
    "ADDRESS_ISSUE": "address",
    "CUSTOMER_REFUSED": "choice",
    "COD_NOT_READY": "choice",
}
DONE_TEMPLATE = {"reattempt": "done_reattempt", "address": "done_address",
                 "payment_mode": "done_prepaid", "rto": "done_rto"}
# A digit next to a locality word ("14 Residency Road, 3rd floor") is treated as an address even when
# nobody asked for one, so it is never sent to the model.
_LOCALITY = re.compile(
    r"\b(road|rd|street|st|floor|flat|house|apartment|apt|nagar|colony|sector|lane|gali|block|plot|society|"
    r"main|cross|marg|chowk|layout|phase|tower|villa|building|bldg|door|h\.?\s?no|makan|ghar no)\b"
    r"|मकान|गली|नगर|फ्लैट|सेक्टर|கதவு|தெரு|சாலை|நகர்", re.IGNORECASE)


def looks_like_address(text: str) -> bool:
    return bool(_LOCALITY.search(text)) and any(ch.isdigit() for ch in text)


TAMIL_CITIES = {"chennai", "coimbatore", "madurai", "salem", "tiruchirappalli"}


@dataclass
class Turn:
    conversation_id: str
    messages: list[str] = field(default_factory=list)
    status: str = ""


class NotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, code: str, message: str, status: str = ""):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


class Engine:
    def __init__(
        self,
        store: Store,
        writer: Writer,
        client_for: Callable[[str], TmsPort],
        settings: Settings,
        *,
        rules_parse: Callable[[str, ParseContext], ParsedTurn],
        detect_language: Callable[[str, Optional[str]], str],
        render: Callable[..., str],
        mask: Optional[Callable[[str, KnownPii], tuple[str, dict[str, str]]]] = None,
        llm_parse: Optional[Callable[[str, ParseContext], Awaitable[Optional[ParsedTurn]]]] = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.store, self.writer, self.client_for, self.settings = store, writer, client_for, settings
        self.rules_parse, self.detect_language, self.render = rules_parse, detect_language, render
        self.mask, self.llm_parse, self.now = mask, llm_parse, now
        self._locks: dict[str, asyncio.Lock] = {}

    # ---- helpers --------------------------------------------------------------------------

    def _lock(self, cid: str) -> asyncio.Lock:
        return self._locks.setdefault(cid, asyncio.Lock())

    def phone_hash(self, phone: str) -> str:
        return hashlib.sha256((self.settings.phone_salt + "|" + phone).encode()).hexdigest()

    def _conv(self, cid: str) -> dict[str, Any]:
        conv = self.store.get_conversation(cid)
        if conv is None:
            raise NotFound(cid)
        return conv

    def _say(self, conv: dict[str, Any], template_id: str, *, expecting: Optional[str] = None,
             out: list[str], **slots: Any) -> None:
        """Render a template in the conversation's language, store it, and remember what was asked."""
        today = validate.now_ist(self.now()).date()
        base = {"brand": conv.get("brand") or "", "item": conv.get("item") or "your order",
                "today": today, "ops_contact": self.settings.ops_contact}
        text = self.render(template_id, conv["language"], **{**base, **slots})
        self.store.add_message(conv["id"], "agent", text, template_id)
        self.store.update_conversation(conv["id"], last_question=template_id, expecting=expecting)
        conv["last_question"], conv["expecting"] = template_id, expecting
        out.append(text)

    def _event(self, conv: dict[str, Any], type_: str, summary: str, **kw: Any) -> None:
        self.store.add_event(conv["awb"], conv["id"], type_, summary, **kw)

    def _to_ops(self, conv: dict[str, Any], reason: str, out: list[str], *, tell: bool = True) -> None:
        self.store.close_open_proposals(conv["id"])
        self.store.update_conversation(conv["id"], status="needs_ops", attention_reason=reason,
                                       reminder_due_at=None)
        conv["status"] = "needs_ops"
        self._event(conv, "handed_to_ops", f"Handed to the desk: {reason}")
        obs.log("route", decision="needs_ops", reason=reason)
        if tell:
            self._say(conv, "handoff_ops", out=out)

    def _nudge(self, conv: dict[str, Any], template_id: str, out: list[str], **slots: Any) -> None:
        """A reply that does not move the conversation forward. Three in a row go to the desk."""
        retries = (conv.get("retries") or 0) + 1
        self.store.update_conversation(conv["id"], retries=retries)
        conv["retries"] = retries
        if retries > MAX_RETRIES:
            self._to_ops(conv, "retries_exhausted", out)
            return
        expecting = slots.setdefault("expecting", conv.get("expecting"))
        self._say(conv, template_id, out=out, **slots)
        if template_id in ("steer_back", "clarify"):
            self._restate(conv, expecting, out)      # steer back to the delivery: repeat what we need

    def _restate(self, conv: dict[str, Any], expecting: Optional[str], out: list[str]) -> None:
        """Second message after 'sorry, I did not understand': the question that is still open."""
        proposal = self.store.open_proposal(conv["id"])
        if conv["status"] == "awaiting_confirm" and proposal:
            payload = proposal["payload"]
            if proposal["action"] == "reattempt":
                self._say(conv, "confirm_reattempt", expecting="confirm", out=out,
                          date=date.fromisoformat(payload["date"]), slot=payload["slot"])
            elif proposal["action"] == "address":
                self._say(conv, "confirm_address", expecting="confirm", out=out, line1=payload["line1"],
                          landmark=payload["landmark"], pincode=payload["pincode"])
            else:
                template = "confirm_prepaid" if proposal["action"] == "payment_mode" else "confirm_rto"
                self._say(conv, template, expecting="confirm", out=out)
            return
        template = {"slot": "ask_slot", "address": "ask_address", "landmark": "ask_landmark"}.get(expecting or "")
        if template:
            self._say(conv, template, expecting=expecting, out=out)
        elif expecting == "pincode":
            self._say(conv, "ask_pincode", expecting="pincode", out=out, reason="missing")
        else:                                        # a choice was asked: repeat the opening question
            self._say(conv, f"open_{conv['reason_code']}", expecting=expecting, out=out)

    def _schedule_reminder(self, cid: str) -> None:
        conv = self.store.get_conversation(cid)
        if not conv:
            return
        due = None
        if conv["status"] in ("awaiting_reply", "awaiting_confirm") and (conv["reminder_stage"] or 0) < 2:
            due = self.now().timestamp() + self.settings.reminder_seconds
        self.store.update_conversation(cid, reminder_due_at=due)

    # ---- start ----------------------------------------------------------------------------

    async def start(self, ndr: Ndr, tms_key: str, source: str) -> Turn:
        """Open a conversation for one NDR and send the opening message for its failure reason."""
        pref = (ndr.customer.preferred_language or "").lower()
        city = (ndr.address.city or "").lower()
        language = pref if pref in ("en", "hi", "ta") else ("ta" if city in TAMIL_CITIES else "en")
        phone_hash = self.phone_hash(ndr.customer.phone)
        opted_out = self.store.is_opted_out(phone_hash, ndr.awb)
        reason = ndr.reason_code if ndr.reason_code in EXPECTING_BY_REASON else "CUSTOMER_NOT_REACHABLE"
        conv = self.store.create_conversation(
            ndr_id=ndr.ndr_id, awb=ndr.awb, brand=ndr.brand, reason_code=reason,
            courier_remark=ndr.courier_remark, item=(ndr.items[0].name if ndr.items else ""),
            language=language, lang_locked=1 if pref in ("en", "hi", "ta") else 0,
            status="opted_out" if opted_out else "awaiting_reply", source=source,
            phone_hash=phone_hash, tms_key=tms_key, customer_name=ndr.customer.name,
            address=ndr.address.model_dump(),
        )
        obs.conversation_id.set(conv["id"])
        out: list[str] = []
        if opted_out:
            self._event(conv, "skipped_opted_out", "Customer opted out earlier; nothing sent")
            return Turn(conv["id"], out, "opted_out")
        self._event(conv, "ndr_received", f"Delivery failed: {reason}", detail={"attempt_no": ndr.attempt_no})
        self._say(conv, f"open_{reason}", expecting=EXPECTING_BY_REASON[reason], out=out)
        self._event(conv, "contacted", "Opening message sent")
        self._schedule_reminder(conv["id"])
        obs.log("start", reason=reason, language=language, source=source)
        return Turn(conv["id"], out, "awaiting_reply")

    # ---- one customer message -------------------------------------------------------------

    async def handle(self, cid: str, text: str) -> Turn:
        async with self._lock(cid):
            conv = self._conv(cid)
            obs.conversation_id.set(cid)
            token = obs.turn_deadline.set(time.monotonic() + self.settings.turn_deadline_s)
            started = time.monotonic()
            out: list[str] = []
            try:
                await self._turn(conv, (text or "").strip(), out)
            finally:
                obs.turn_deadline.reset(token)
            self._schedule_reminder(cid)
            status = self._conv(cid)["status"]
            obs.log("turn", status=status, replies=len(out), ms=int((time.monotonic() - started) * 1000))
            return Turn(cid, out, status)

    async def _turn(self, conv: dict[str, Any], text: str, out: list[str]) -> None:
        cid = conv["id"]
        self.store.add_message(cid, "customer", text)
        self._event(conv, "customer_message", "Customer replied")
        update: dict[str, Any] = {"reminder_due_at": None}
        if not conv.get("replied_at"):
            update["replied_at"] = now_iso()
        self.store.update_conversation(cid, **update)
        if conv["status"] == "opted_out":
            return

        ctx = ParseContext(
            reason_code=conv["reason_code"], status=conv["status"],
            open_action=(self.store.open_proposal(cid) or {}).get("action"),
            last_question=conv.get("last_question"), expecting=conv.get("expecting"),
        )
        parsed = self.rules_parse(text, ctx)

        # Reply language follows the customer, and is settled before any reply (the opt-out one too).
        if text:
            # The current language (the record's, or our guess from the city) is kept for short or
            # neutral replies such as "STOP" or "ok"; a clear message in another language replaces it.
            language = self.detect_language(text, conv["language"])
            if language != conv["language"] or not conv.get("lang_locked"):
                self.store.update_conversation(cid, language=language, lang_locked=1)
                conv["language"], conv["lang_locked"] = language, 1

        # STOP is honoured in every state, including human, closed and needs_ops.
        # A real stop cue wins even next to an insult: the customer must never be messaged again.
        if parsed.has_stop_cue:
            await self._opt_out(conv, out)
            return
        if conv["status"] in SILENT:
            return

        parsed = await self._maybe_llm(conv, text, ctx, parsed)
        if parsed.intent == "stop":
            await self._opt_out(conv, out)
            return
        if parsed.has_insult or parsed.intent == "abuse":
            self.store.close_open_proposals(cid)
            self.store.update_conversation(cid, status="closed")
            conv["status"] = "closed"
            self._say(conv, "close_polite", out=out)
            self._event(conv, "closed_politely", "Closed politely after a hostile message; nothing written")
            return

        intent = parsed.intent
        if conv["status"] == "resolved" and intent in ("confirm", "deny", "unclear", "off_topic"):
            return                                  # already done; "ok thanks" needs no reply
        if intent == "confirm":
            await self._on_yes(conv, out)
        elif intent == "deny":
            self._on_no(conv, out)
        elif intent == "reattempt":
            self._on_reattempt(conv, parsed, out)
        elif intent == "address_update":
            await self._on_address(conv, parsed, out)
        elif intent == "prepaid":
            self._propose(conv, "payment_mode", {"mode": "prepaid"}, "confirm_prepaid", out)
        elif intent == "rto":
            self._propose(conv, "rto", {"reason": "customer_declined"}, "confirm_rto", out)
        elif intent == "discount_ask":
            self._nudge(conv, "no_promise", out)
            self._event(conv, "no_promise", "Customer asked for a price change; none offered")
        elif intent == "off_topic":
            self._nudge(conv, "steer_back", out)
        else:
            self._nudge(conv, "clarify", out)
        if conv.pop("_restated_same", False):
            await self._on_yes(conv, out)

    async def _maybe_llm(self, conv: dict[str, Any], text: str, ctx: ParseContext,
                         parsed: ParsedTurn) -> ParsedTurn:
        """Second step of the cascade. Addresses never go to the model."""
        address_involved = (
            ctx.expecting in ("address", "pincode", "landmark") or parsed.intent == "address_update"
            or bool(parsed.pincode) or bool(parsed.pincode_candidates) or looks_like_address(text)
        )
        if parsed.confident:
            reason = "rules_confident"
        elif address_involved:
            reason = "address_expected"
        elif not self.llm_parse or not text:
            reason = "rules_unsure_no_llm"
        else:
            reason = "rules_unsure_llm"
            try:
                masked = text
                if self.mask:
                    address = conv.get("address") or {}
                    masked, _ = self.mask(text, KnownPii(name=conv.get("customer_name"),
                                                         address_line1=address.get("line1"),
                                                         pincode=address.get("pincode")))
                llm = await self.llm_parse(masked, ctx)
                if llm is not None:
                    llm.has_stop_cue, llm.has_insult = parsed.has_stop_cue, parsed.has_insult
                    llm.line1 = llm.landmark = llm.pincode = None      # never trusted from a model
                    llm.pincode_candidates = []
                    parsed = llm
                else:
                    reason = "llm_error"
            except Exception as exc:  # noqa: BLE001 - any model failure falls back to the rules result
                reason = "llm_error"
                obs.log("llm", outcome="error", error_type=type(exc).__name__)
        parsed.route_reason = reason
        obs.log("route", decision=parsed.intent, reason=reason, parser=parsed.parser,
                confident=parsed.confident, prompt_version=parsed.prompt_version)
        return parsed

    # ---- intents --------------------------------------------------------------------------

    def _propose(self, conv: dict[str, Any], action: str, payload: dict[str, Any], template_id: str,
                 out: list[str], **slots: Any) -> None:
        """Store what we are about to do and ask the customer to confirm it. Nothing is written yet."""
        cid = conv["id"]
        current = self.store.open_proposal(cid)
        if (conv["status"] == "awaiting_confirm" and current and current["action"] == action
                and current["payload"] == payload):
            # "Cancel it" ... "is that right?" ... "yes, cancel it": the same decision said again
            # is the confirmation. Nothing new is proposed.
            conv["_restated_same"] = True
            return
        if conv["status"] == "resolved":
            changes = (conv.get("changes") or 0) + 1
            self.store.update_conversation(cid, changes=changes)
            conv["changes"] = changes
            if changes > MAX_CHANGES:
                self._to_ops(conv, "too_many_changes", out)
                return
        revision = (conv.get("revision") or 0) + 1
        self.store.add_proposal(cid, revision, action, payload)
        self.store.update_conversation(cid, status="awaiting_confirm", revision=revision, retries=0)
        conv["status"], conv["revision"], conv["retries"] = "awaiting_confirm", revision, 0
        safe = {k: v for k, v in payload.items() if k in ("date", "slot", "mode")}
        self._event(conv, "proposal", f"Proposed {action}" + (f" {safe}" if safe else ""), revision=revision)
        self._say(conv, template_id, expecting="confirm", out=out, **slots)

    def _on_reattempt(self, conv: dict[str, Any], parsed: ParsedTurn, out: list[str]) -> None:
        now = validate.now_ist(self.now())
        today = now.date()
        draft = dict(conv.get("draft") or {})
        wanted = validate.resolve_date(parsed, today)
        if wanted:
            draft["date"] = wanted.isoformat()
        slot = parsed.slot or (validate.slot_from_hour(parsed.hour) if parsed.hour is not None else None)
        if slot:
            draft["slot"] = slot
        self.store.update_conversation(conv["id"], draft=draft)
        conv["draft"] = draft
        if not draft.get("slot"):
            self._nudge(conv, "ask_slot", out, expecting="slot")
            return
        if not draft.get("date"):
            # A slot with no day ("evening is fine"): ask for the day rather than assume tomorrow.
            # A wrong assumption plus a quick "yes" would send the courier on the wrong day.
            self._nudge(conv, "ask_slot", out, expecting="slot")
            return
        self._propose_reattempt(conv, date.fromisoformat(draft["date"]), draft["slot"], out)

    def _propose_reattempt(self, conv: dict[str, Any], requested: date, slot: str, out: list[str]) -> None:
        now = validate.now_ist(self.now())
        problem = validate.date_problem(requested, slot, now)
        final = requested if not problem else validate.next_valid_date(requested, slot, now)
        if final is None:
            self._to_ops(conv, "retries_exhausted", out)
            return
        draft = {**(conv.get("draft") or {}), "date": final.isoformat(), "slot": slot}
        self.store.update_conversation(conv["id"], draft=draft)
        conv["draft"] = draft
        payload = {"date": final.isoformat(), "slot": slot}
        if problem:
            # Never shift a day silently: say why, and let the customer's yes confirm the new day.
            obs.log("route", decision="counter_propose", reason=problem)
            self._propose(conv, "reattempt", payload, "counter_sunday", out,
                          requested_date=requested, date=final, slot=slot)
        else:
            self._propose(conv, "reattempt", payload, "confirm_reattempt", out, date=final, slot=slot)

    async def _on_address(self, conv: dict[str, Any], parsed: ParsedTurn, out: list[str]) -> None:
        cid = conv["id"]
        stored = conv.get("address") or {}
        draft = dict(conv.get("draft") or {})
        for part in ("line1", "landmark"):
            if getattr(parsed, part):
                draft[part] = getattr(parsed, part)
        bad_pincode = bool(parsed.pincode_candidates) and not parsed.pincode
        if parsed.pincode:
            draft["pincode"] = parsed.pincode
        self.store.update_conversation(cid, draft=draft)       # kept even when the pincode is rejected
        conv["draft"] = draft
        if bad_pincode:
            self._event(conv, "pincode_rejected", "Pincode rejected: not 6 digits")
            self._nudge(conv, "ask_pincode", out, expecting="pincode", reason="not 6 digits")
            return
        line1 = draft.get("line1") or stored.get("line1")
        landmark = draft.get("landmark")
        pincode = draft.get("pincode")
        if not pincode and "landmark" in (conv.get("courier_remark") or "").lower():
            pincode = stored.get("pincode")                 # the courier only needed a landmark
        if not line1:
            self._nudge(conv, "ask_address", out, expecting="address")
            return
        if not pincode:
            self._nudge(conv, "ask_pincode", out, expecting="pincode", reason="missing")
            return
        if not landmark:
            self._nudge(conv, "ask_landmark", out, expecting="landmark")
            return
        try:
            check = await self.client_for(conv["tms_key"]).check_pincode(pincode)
        except TmsError as exc:
            check = None                                    # the address write itself rejects bad pincodes
            obs.log("pincode_check", outcome="unavailable", error_type=exc.code)
        if check is not None and not (check.valid and check.serviceable):
            draft.pop("pincode", None)
            self.store.update_conversation(cid, draft=draft)
            conv["draft"] = draft
            reason = "not serviceable" if check.valid else "not 6 digits"
            self._event(conv, "pincode_rejected", f"Pincode rejected: {reason}")
            self._nudge(conv, "ask_pincode", out, expecting="pincode", reason=reason)
            return
        payload = {"line1": line1, "landmark": landmark, "city": stored.get("city"), "pincode": pincode}
        self._propose(conv, "address", payload, "confirm_address", out,
                      line1=line1, landmark=landmark, pincode=pincode)

    def _on_no(self, conv: dict[str, Any], out: list[str]) -> None:
        proposal = self.store.open_proposal(conv["id"])
        if conv["status"] == "awaiting_confirm" and proposal:
            self.store.set_proposal_status(proposal["id"], "rejected")
            self.store.update_conversation(conv["id"], status="awaiting_reply")
            conv["status"] = "awaiting_reply"
            self._event(conv, "proposal_rejected", f"Customer said no to {proposal['action']}",
                        revision=proposal["revision"])
            template, expecting = {"reattempt": ("ask_slot", "slot"),
                                   "address": ("ask_address", "address")}.get(proposal["action"],
                                                                              ("clarify", "choice"))
            self._nudge(conv, template, out, expecting=expecting)
            return
        self._nudge(conv, "clarify", out)

    async def _on_yes(self, conv: dict[str, Any], out: list[str]) -> None:
        cid = conv["id"]
        proposal = self.store.open_proposal(cid)
        if conv["status"] != "awaiting_confirm" or not proposal:
            # A yes with nothing to confirm never writes anything.
            if conv.get("expecting") == "slot":
                self._nudge(conv, "ask_slot", out, expecting="slot")
            else:
                self._nudge(conv, "clarify", out)
            return
        action, payload, revision = proposal["action"], proposal["payload"], proposal["revision"]
        if action == "reattempt":                       # second validation: the yes may arrive a day later
            requested, slot = date.fromisoformat(payload["date"]), payload["slot"]
            if validate.date_problem(requested, slot, validate.now_ist(self.now())):
                self._propose_reattempt(conv, requested, slot, out)
                return
        self._event(conv, "proposal_confirmed", f"Customer confirmed {action}", revision=revision)
        result = await self.writer.execute(self.client_for(conv["tms_key"]), conversation_id=cid,
                                           awb=conv["awb"], action=action, payload=payload, revision=revision)
        if result.status == "done":
            self.store.set_proposal_status(proposal["id"], "confirmed")
            fields: dict[str, Any] = {"status": "resolved", "attention_reason": None, "retries": 0}
            if not conv.get("resolved_at"):
                fields["resolved_at"] = now_iso()
            self.store.update_conversation(cid, **fields)
            conv["status"] = "resolved"
            note = " (already in place, no new write sent)" if result.skipped else ""
            self._event(conv, "write_done", f"TMS updated: {action}{note}", write_status="done", revision=revision)
            if action == "address":                      # the console must show the address now on file
                self.store.update_conversation(cid, address={**(conv.get("address") or {}), **payload})
            slots = {}
            if action == "reattempt":
                slots = {"date": date.fromisoformat(payload["date"]), "slot": payload["slot"]}
            self._say(conv, DONE_TEMPLATE[action], out=out, **slots)
            return
        if result.status == "retry":
            # The TMS could not be read before the write, so nothing was sent. Keep the proposal and
            # ask for the yes again; the same idempotency key will be used.
            self._event(conv, "write_deferred", f"TMS busy before {action}; customer asked to confirm again",
                        revision=revision)
            self._say(conv, "try_again", expecting="confirm", out=out)
            return
        self.store.set_proposal_status(proposal["id"], "rejected")
        if result.status == "rejected":
            self._event(conv, "write_rejected", f"TMS rejected {action}: {result.code}",
                        write_status="rejected", revision=revision)
            self.store.update_conversation(cid, status="awaiting_reply")
            conv["status"] = "awaiting_reply"
            if result.code in ("BAD_DATE", "SUNDAY", "BAD_SLOT") and action == "reattempt":
                self._nudge(conv, "ask_slot", out, expecting="slot")
            elif result.code in ("NOT_SERVICEABLE", "BAD_PINCODE"):
                draft = dict(conv.get("draft") or {})
                draft.pop("pincode", None)
                self.store.update_conversation(cid, draft=draft)
                reason = "not serviceable" if result.code == "NOT_SERVICEABLE" else "not 6 digits"
                self._nudge(conv, "ask_pincode", out, expecting="pincode", reason=reason)
            elif result.code == "OPTED_OUT":
                self.store.update_conversation(cid, status="opted_out")
            else:
                self._to_ops(conv, "precheck_failed", out)
            return
        if result.status == "refused":
            self._event(conv, "write_refused", f"Not written: shipment is {result.code}", revision=revision)
            if result.code == "opted_out":
                self.store.update_conversation(cid, status="opted_out", reminder_due_at=None)
                return
            self._to_ops(conv, "precheck_failed", out)
            return
        self._event(conv, "write_unknown", f"TMS did not confirm {action}; desk to check",
                    write_status="unknown", revision=revision)
        self._to_ops(conv, "write_unknown", out)

    async def _opt_out(self, conv: dict[str, Any], out: list[str]) -> None:
        """STOP: record it locally first, confirm once, tell the TMS, and never message again."""
        cid = conv["id"]
        self.store.add_optout(conv["phone_hash"], conv["awb"])
        self.store.close_open_proposals(cid)
        revision = (conv.get("revision") or 0) + 1
        self.store.update_conversation(cid, status="opted_out", reminder_due_at=None, revision=revision)
        conv["status"] = "opted_out"
        self._say(conv, "optout_confirm", out=out)
        self._event(conv, "opted_out", "Customer opted out; one confirmation sent")
        result = await self.writer.execute(self.client_for(conv["tms_key"]), conversation_id=cid,
                                           awb=conv["awb"], action="opt_out", payload={}, revision=revision)
        if result.status == "done":
            self._event(conv, "write_done", "TMS updated: opt_out", write_status="done", revision=revision)
        else:
            # Locally the customer is already opted out. The TMS call is retried in the background.
            self.store.update_conversation(cid, attention_reason="write_unknown")
            self._event(conv, "write_unknown", "TMS did not confirm the opt-out; desk to check",
                        write_status=result.status, revision=revision)

    # ---- desk -----------------------------------------------------------------------------

    async def takeover(self, cid: str) -> dict[str, Any]:
        async with self._lock(cid):
            conv = self._conv(cid)
            if conv["status"] == "opted_out":
                raise Conflict("OPTED_OUT", "The customer opted out; this chat cannot be taken over.", conv["status"])
            if conv["status"] != "human":
                self.store.close_open_proposals(cid)      # a later yes must not write an old proposal
                self.store.update_conversation(cid, status="human", taken_over_at=now_iso(),
                                               reminder_due_at=None, attention_reason=None)
                self._event(conv, "takeover", "Desk took over the conversation")
            return self._conv(cid)

    async def release(self, cid: str) -> dict[str, Any]:
        async with self._lock(cid):
            conv = self._conv(cid)
            if conv["status"] != "human":
                raise Conflict("NOT_HUMAN", "This chat is not with the desk.", conv["status"])
            self.store.update_conversation(cid, status="awaiting_reply", taken_over_at=None, retries=0,
                                           expecting=EXPECTING_BY_REASON.get(conv["reason_code"]))
            self._event(conv, "released", "Desk handed the conversation back to the agent")
            self._schedule_reminder(cid)
            return self._conv(cid)

    async def agent_message(self, cid: str, text: str) -> dict[str, Any]:
        async with self._lock(cid):
            conv = self._conv(cid)
            if conv["status"] == "opted_out":
                raise Conflict("OPTED_OUT", "The customer said STOP; no more messages can be sent.", conv["status"])
            if conv["status"] != "human":
                raise Conflict("NOT_HUMAN", "Take over the chat before sending a message.", conv["status"])
            message = self.store.add_message(cid, "human", text.strip())
            self._event(conv, "desk_message", "Desk sent a message")
            return message

    async def retry_optouts(self) -> int:
        """An opt-out the TMS did not confirm is sent again (same key) until it lands."""
        done = 0
        for conv in self.store.list_conversations(status="opted_out", limit=500):
            if conv.get("attention_reason") != "write_unknown":
                continue
            async with self._lock(conv["id"]):
                obs.conversation_id.set(conv["id"])
                result = await self.writer.execute(self.client_for(conv["tms_key"]), conversation_id=conv["id"],
                                                   awb=conv["awb"], action="opt_out", payload={},
                                                   revision=conv["revision"])
                if result.status == "done":
                    self.store.update_conversation(conv["id"], attention_reason=None)
                    self._event(conv, "write_done", "TMS updated: opt_out (retried)", write_status="done",
                                revision=conv["revision"])
                    done += 1
        return done

    # ---- reminders ------------------------------------------------------------------------

    async def sweep_reminders(self) -> int:
        """One reminder when the customer is silent; if that is ignored too, the desk gets it."""
        acted = 0
        now = self.now().timestamp()
        for row in self.store.due_reminders(now):
            async with self._lock(row["id"]):
                conv = self._conv(row["id"])
                due = conv.get("reminder_due_at")
                if due is None or due > now or conv["status"] not in ("awaiting_reply", "awaiting_confirm"):
                    continue
                obs.conversation_id.set(conv["id"])
                if (conv.get("reminder_stage") or 0) == 0:
                    out: list[str] = []
                    self._say(conv, "reminder", expecting=conv.get("expecting"), out=out)
                    self.store.update_conversation(conv["id"], reminder_stage=1,
                                                   reminder_due_at=now + self.settings.reminder_seconds)
                    self._event(conv, "reminder_sent", "No reply; one reminder sent")
                else:
                    self.store.update_conversation(conv["id"], reminder_stage=2)
                    self._to_ops(conv, "reminder_unanswered", [], tell=False)
                acted += 1
        return acted
