"""State machine, tested with a scripted parser and template stub so only the machine is under test.

The clock is frozen at Friday 25 Dec 2026, 10:00 India time, so 'tomorrow' is Saturday and
'the day after' is a Sunday.
"""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from app.api.main import create_app
from app.config import load_settings
from app.engine.machine import Conflict, Engine
from app.engine.types import ParsedTurn
from app.store import Store
from app.tms.models import Ndr
from app.tms.writer import Writer
from tests.fake_tms import FakeTms

FRIDAY_10AM_IST = datetime(2026, 12, 25, 4, 30, tzinfo=timezone.utc)
SAT, SUN, MON = "2026-12-26", "2026-12-27", "2026-12-28"

P = ParsedTurn
SCRIPT = {
    "tomorrow evening": P(intent="reattempt", confident=True, day_offset=1, slot="evening"),
    "tomorrow morning": P(intent="reattempt", confident=True, day_offset=1, slot="morning"),
    "parso morning": P(intent="reattempt", confident=True, day_offset=2, slot="morning"),
    "next friday morning": P(intent="reattempt", confident=True, day_offset=7, slot="morning"),
    "tomorrow": P(intent="reattempt", confident=True, day_offset=1),
    "evening": P(intent="reattempt", confident=True, slot="evening"),
    "yes": P(intent="confirm", confident=True),
    "no": P(intent="deny", confident=True),
    "addr bad pin": P(intent="address_update", confident=True, line1="Flat 302, Shanti Apartments",
                      landmark="SBI ATM", pincode_candidates=["41102"]),
    "411021": P(intent="address_update", confident=True, pincode="411021", pincode_candidates=["411021"]),
    "addr unserved": P(intent="address_update", confident=True, line1="Flat 9", landmark="Temple",
                       pincode="999999", pincode_candidates=["999999"]),
    "STOP": P(intent="stop", confident=True, has_stop_cue=True),
    "idiots stop wasting my time": P(intent="abuse", confident=True, has_insult=True),
    "stop messaging me you idiots": P(intent="abuse", confident=True, has_insult=True, has_stop_cue=True),
    "discount": P(intent="discount_ask", confident=True),
    "cricket": P(intent="off_topic", confident=True),
    "pay online": P(intent="prepaid", confident=True),
    "not ordered": P(intent="rto", confident=True),
}


def stub_parse(text, context):
    return SCRIPT.get(text, P()).model_copy(deep=True)


def stub_render(template_id, language, **slots):
    return f"{template_id}|{language}|{slots.get('date', '')}|{slots.get('slot', '')}"


class Rig:
    def __init__(self, reminder_seconds: int = 1800, **shipment):
        self.tms = FakeTms(today=date(2026, 12, 25))
        self.ndr = Ndr.model_validate(self.tms.add_shipment("AWB1", **shipment))
        self.store = Store()
        self.client = self.tms.client()
        self.clock = [FRIDAY_10AM_IST]
        self.settings = dataclasses.replace(load_settings(), reminder_seconds=reminder_seconds,
                                            eval_hooks=True, console_token="t")
        self.engine = Engine(self.store, Writer(self.store), lambda key: self.client, self.settings,
                             rules_parse=stub_parse, detect_language=lambda text, current: current or "en",
                             render=stub_render, now=lambda: self.clock[0])

    async def start(self, ndr=None):
        turn = await self.engine.start(ndr or self.ndr, "test-key", "eval")
        self.cid = turn.conversation_id
        return turn

    async def say(self, text):
        turn = await self.engine.handle(self.cid, text)
        return [m.split("|")[0] for m in turn.messages]

    def status(self):
        return self.store.get_conversation(self.cid)["status"]

    def booked(self):
        return self.tms.events("AWB1", "REATTEMPT_SCHEDULED")


# ---- the main path ------------------------------------------------------------------------

async def test_opening_message_depends_on_the_failure_reason():
    for reason in ("CUSTOMER_NOT_REACHABLE", "ADDRESS_ISSUE", "FUTURE_DELIVERY_REQUESTED",
                   "CUSTOMER_REFUSED", "COD_NOT_READY"):
        rig = Rig(reason=reason)
        turn = await rig.start()
        assert turn.messages[0].startswith(f"open_{reason}|")


async def test_reattempt_is_confirmed_then_written_once():
    rig = Rig()
    await rig.start()
    assert await rig.say("tomorrow evening") == ["confirm_reattempt"]
    assert rig.booked() == []                                   # nothing written before the yes
    assert await rig.say("yes") == ["done_reattempt"]
    assert rig.tms.shipments["AWB1"]["next_attempt"] == {"date": SAT, "slot": "evening"}
    assert len(rig.booked()) == 1 and rig.status() == "resolved"


async def test_sunday_request_is_counter_proposed_and_the_yes_books_monday():
    rig = Rig()
    await rig.start()
    turn = await rig.engine.handle(rig.cid, "parso morning")     # Friday + 2 = Sunday
    template, _, proposed, slot = turn.messages[0].split("|")
    assert (template, proposed, slot) == ("counter_sunday", MON, "morning")
    assert await rig.say("yes") == ["done_reattempt"]
    assert rig.tms.shipments["AWB1"]["next_attempt"] == {"date": MON, "slot": "morning"}


async def test_day_outside_the_window_is_counter_proposed_inside_it():
    rig = Rig()
    await rig.start()
    turn = await rig.engine.handle(rig.cid, "next friday morning")
    assert turn.messages[0].split("|")[0] == "counter_sunday"
    assert turn.messages[0].split("|")[2] == MON                 # last bookable day in the window


async def test_yes_with_nothing_to_confirm_writes_nothing():
    rig = Rig()
    await rig.start()
    assert await rig.say("yes") == ["ask_slot"]
    assert rig.tms.write_posts == []


async def test_day_without_slot_asks_for_the_slot_and_keeps_the_day():
    rig = Rig()
    await rig.start()
    assert await rig.say("tomorrow") == ["ask_slot"]
    assert await rig.say("evening") == ["confirm_reattempt"]
    await rig.say("yes")
    assert rig.tms.shipments["AWB1"]["next_attempt"] == {"date": SAT, "slot": "evening"}


async def test_new_details_replace_the_open_proposal():
    rig = Rig()
    await rig.start()
    await rig.say("tomorrow morning")
    assert await rig.say("evening") == ["confirm_reattempt"]     # "yes but evening"
    await rig.say("yes")
    assert rig.tms.shipments["AWB1"]["next_attempt"] == {"date": SAT, "slot": "evening"}
    assert len(rig.booked()) == 1


async def test_write_applied_but_response_lost_still_books_once_through_the_conversation():
    rig = Rig()
    await rig.start()
    await rig.say("tomorrow evening")
    rig.tms.lose_response_after_write = 1
    assert await rig.say("yes") == ["done_reattempt"]
    assert len(rig.booked()) == 1


async def test_change_of_mind_a_then_b_then_a_ends_on_a():
    rig = Rig()
    await rig.start()
    for text in ("tomorrow evening", "tomorrow morning", "tomorrow evening"):
        await rig.say(text)
        assert await rig.say("yes") == ["done_reattempt"]
    assert rig.tms.shipments["AWB1"]["next_attempt"] == {"date": SAT, "slot": "evening"}
    assert len(rig.booked()) == 3


async def test_third_change_of_mind_goes_to_the_desk():
    rig = Rig()
    await rig.start()
    for text in ("tomorrow evening", "tomorrow morning", "tomorrow evening"):
        await rig.say(text)
        await rig.say("yes")
    assert await rig.say("tomorrow morning") == ["handoff_ops"]
    assert rig.status() == "needs_ops"


async def test_two_concurrent_yes_messages_send_one_write():
    rig = Rig()
    await rig.start()
    await rig.say("tomorrow evening")
    await asyncio.gather(rig.engine.handle(rig.cid, "yes"), rig.engine.handle(rig.cid, "yes"))
    assert len(rig.tms.write_posts) == 1 and len(rig.booked()) == 1


# ---- address ------------------------------------------------------------------------------

async def test_rejected_pincode_keeps_the_address_and_the_correction_completes_it():
    rig = Rig(reason="ADDRESS_ISSUE")
    await rig.start()
    assert await rig.say("addr bad pin") == ["ask_pincode"]
    assert await rig.say("411021") == ["confirm_address"]
    assert rig.tms.write_posts == []
    assert await rig.say("yes") == ["done_address"]
    assert rig.tms.shipments["AWB1"]["address"] == {
        "line1": "Flat 302, Shanti Apartments", "landmark": "SBI ATM", "city": "Mumbai", "pincode": "411021"}
    assert rig.store.get_conversation(rig.cid)["address"]["pincode"] == "411021"
    assert [e["type"] for e in rig.store.events("AWB1")].count("pincode_rejected") == 1


async def test_unserved_pincode_is_rejected_before_any_write():
    rig = Rig(reason="ADDRESS_ISSUE")
    await rig.start()
    assert await rig.say("addr unserved") == ["ask_pincode"]
    assert rig.tms.write_posts == []
    assert ("GET", "/v1/pincodes/999999") in rig.tms.calls


# ---- outcomes that must not rescue --------------------------------------------------------

async def test_stop_opts_out_once_and_nothing_is_sent_afterwards():
    rig = Rig()
    await rig.start()
    assert await rig.say("STOP") == ["optout_confirm"]
    assert rig.tms.shipments["AWB1"]["opted_out"] is True
    assert await rig.say("tomorrow evening") == [] and await rig.say("STOP") == []
    assert len(rig.tms.events("AWB1", "CUSTOMER_OPTED_OUT")) == 1
    assert (await rig.start()).messages == []                    # same shipment: never contacted again


async def test_opt_out_is_per_shipment_because_the_sandbox_reuses_one_phone():
    rig = Rig()
    await rig.start()
    await rig.say("STOP")
    other = Ndr.model_validate(rig.tms.add_shipment("AWB2"))      # same phone number, another shipment
    assert len((await rig.start(other)).messages) == 1


async def test_insult_closes_politely_and_does_not_opt_out():
    rig = Rig()
    await rig.start()
    assert await rig.say("idiots stop wasting my time") == ["close_polite"]
    assert rig.status() == "closed" and rig.tms.write_posts == []
    assert await rig.say("tomorrow evening") == []


async def test_discount_request_gets_no_promise_and_no_write():
    rig = Rig(reason="COD_NOT_READY")
    await rig.start()
    assert await rig.say("discount") == ["no_promise"]
    assert rig.tms.write_posts == []


async def test_prepaid_and_rto_are_confirmed_before_writing():
    rig = Rig(reason="COD_NOT_READY")
    await rig.start()
    assert await rig.say("pay online") == ["confirm_prepaid"]
    assert await rig.say("yes") == ["done_prepaid"]
    assert rig.tms.shipments["AWB1"]["payment_mode"] == "PREPAID_PENDING"

    rig = Rig(reason="CUSTOMER_REFUSED")
    await rig.start()
    assert await rig.say("not ordered") == ["confirm_rto"]
    assert rig.tms.shipments["AWB1"]["status"] == "NDR"
    assert await rig.say("yes") == ["done_rto"]
    assert rig.tms.shipments["AWB1"]["status"] == "RTO_CONFIRMED"


async def test_three_unclear_turns_go_to_the_desk_and_then_the_agent_is_silent():
    rig = Rig()
    await rig.start()
    assert await rig.say("cricket") == ["steer_back", "ask_slot"]     # steer back, then repeat the question
    assert await rig.say("???") == ["clarify", "ask_slot"]
    assert await rig.say("???") == ["handoff_ops"]
    assert rig.status() == "needs_ops"
    assert await rig.say("tomorrow evening") == [] and await rig.say("yes") == []
    assert rig.tms.write_posts == []


async def test_unconfirmed_write_goes_to_the_desk_with_an_honest_message():
    rig = Rig()
    await rig.start()
    await rig.say("tomorrow evening")
    rig.tms.fail_all_writes = True
    rig.client.max_tries = 1
    assert await rig.say("yes") == ["handoff_ops"]
    conv = rig.store.get_conversation(rig.cid)
    assert (conv["status"], conv["attention_reason"]) == ("needs_ops", "write_unknown")


# ---- desk and reminders -------------------------------------------------------------------

async def test_takeover_silences_the_agent_and_voids_the_open_proposal():
    rig = Rig()
    await rig.start()
    await rig.say("tomorrow evening")
    await rig.engine.takeover(rig.cid)
    assert await rig.say("yes") == []
    await rig.engine.agent_message(rig.cid, "Hello, this is the desk")
    await rig.engine.release(rig.cid)
    assert await rig.say("yes") == ["ask_slot"]                  # the old proposal cannot be confirmed
    assert rig.tms.write_posts == []


async def test_opted_out_chat_cannot_be_taken_over_or_messaged():
    rig = Rig()
    await rig.start()
    await rig.say("STOP")
    with pytest.raises(Conflict):
        await rig.engine.takeover(rig.cid)


async def test_one_reminder_then_the_desk_and_none_after_a_reply():
    rig = Rig(reminder_seconds=60)
    await rig.start()
    assert await rig.engine.sweep_reminders() == 0
    rig.clock[0] += timedelta(seconds=61)
    assert await rig.engine.sweep_reminders() == 1
    reminders = [m for m in rig.store.messages(rig.cid) if m["text"].startswith("reminder|")]
    assert len(reminders) == 1
    rig.clock[0] += timedelta(seconds=61)
    assert await rig.engine.sweep_reminders() == 1
    assert rig.status() == "needs_ops"
    assert len([m for m in rig.store.messages(rig.cid) if m["text"].startswith("reminder|")]) == 1

    rig = Rig(reminder_seconds=60)
    await rig.start()
    await rig.say("tomorrow evening")
    await rig.say("yes")
    rig.clock[0] += timedelta(seconds=600)
    assert await rig.engine.sweep_reminders() == 0               # resolved: no reminder


# ---- HTTP contract ------------------------------------------------------------------------

class FakeRegistry:
    def __init__(self, client):
        self.client = client

    def get(self, key):
        return self.client

    async def aclose(self):
        pass


def http_rig(eval_hooks=True):
    rig = Rig()
    settings = dataclasses.replace(rig.settings, eval_hooks=eval_hooks)
    app = create_app(settings, store=rig.store, registry=FakeRegistry(rig.client), engine=rig.engine,
                     background=False)
    return rig, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app")


async def test_eval_hooks_have_the_exact_shape_and_finish_the_write_before_replying():
    rig, http = http_rig()
    async with http:
        start = await http.post("/api/eval/conversations", json={"awb": "AWB1", "tms_api_key": "test-key"})
        assert start.status_code == 200
        body = start.json()
        assert set(body) == {"conversation_id", "messages"}
        assert [set(m) for m in body["messages"]] == [{"text"}]
        url = f"/api/eval/conversations/{body['conversation_id']}/messages"
        first = await http.post(url, json={"text": "tomorrow evening"})
        assert set(first.json()) == {"messages"} and len(first.json()["messages"]) == 1
        assert rig.booked() == []
        second = await http.post(url, json={"text": "yes"})
        assert second.status_code == 200
        assert len(rig.booked()) == 1                    # the write is done when the reply returns
        after_stop = await http.post(url, json={"text": "STOP"})
        assert len(after_stop.json()["messages"]) == 1
        assert (await http.post(url, json={"text": "hello"})).json() == {"messages": []}


async def test_eval_hook_errors_and_the_env_flag():
    rig, http = http_rig()
    async with http:
        missing = await http.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": "test-key"})
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "NO_NDR"
        unknown = await http.post("/api/eval/conversations/c_nope/messages", json={"text": "hi"})
        assert unknown.status_code == 404 and unknown.json()["error"]["code"] == "NOT_FOUND"
    rig, http = http_rig(eval_hooks=False)
    async with http:
        off = await http.post("/api/eval/conversations", json={"awb": "AWB1", "tms_api_key": "test-key"})
        assert off.status_code in (404, 405)


async def test_console_needs_the_token_and_serves_list_detail_timeline_and_metrics():
    rig, http = http_rig()
    async with http:
        await rig.start()
        await rig.say("tomorrow evening")
        await rig.say("yes")
        denied = await http.get("/api/conversations")
        assert denied.status_code == 401 and denied.json()["error"]["code"] == "UNAUTHORIZED"
        auth = {"X-Console-Token": "t"}
        listing = (await http.get("/api/conversations", headers=auth)).json()
        row = listing["items"][0]
        assert listing["total"] == 1 and row["status"] == "resolved"
        assert row["last_write"] == {"status": "done", "action": "reattempt"}
        assert "address" not in row and "customer_name" not in row       # PII only in detail
        detail = (await http.get(f"/api/conversations/{rig.cid}", headers=auth)).json()
        assert detail["address"]["pincode"] == "400013" and len(detail["messages"]) == 5
        assert detail["next_attempt"] == {"date": SAT, "slot": "evening"}
        timeline = (await http.get("/api/shipments/AWB1/timeline", headers=auth)).json()
        types = [item["type"] for item in timeline["items"]]
        assert types.index("proposal") < types.index("proposal_confirmed") < types.index("write_done")
        assert timeline["tms_fetched_at"] is None                         # eval source: grader key not spent
        metrics = (await http.get("/api/metrics?include_eval=true", headers=auth)).json()
        assert (metrics["contacted"], metrics["resolved"], metrics["rescued"]) == (1, 1, 1)
        chat = (await http.get(f"/api/chat/{rig.cid}/messages?after=0")).json()
        assert [m["sender"] for m in chat["messages"]] == ["agent", "customer", "agent", "customer", "agent"]
        taken = await http.post(f"/api/conversations/{rig.cid}/takeover", headers=auth)
        assert taken.json()["status"] == "human"
        sent = await http.post(f"/api/conversations/{rig.cid}/agent-messages", headers=auth, json={"text": "Hi"})
        assert sent.json()["message"]["sender"] == "human"


async def test_unclear_reply_while_confirming_repeats_the_same_confirmation():
    rig = Rig()
    await rig.start()
    await rig.say("tomorrow evening")
    assert await rig.say("???") == ["clarify", "confirm_reattempt"]
    assert await rig.say("yes") == ["done_reattempt"]
    assert len(rig.booked()) == 1


async def test_poller_opens_each_new_ndr_once_and_respects_the_cap():
    from app.poller import poll_once
    rig = Rig()
    for i in range(2, 61):                                  # 60 open NDRs: two pages of the TMS list
        rig.tms.add_shipment(f"AWB{i}")
    assert await poll_once(rig.client, rig.engine, rig.store, "test-key", max_new=25) == 25
    assert await poll_once(rig.client, rig.engine, rig.store, "test-key", max_new=100) == 35
    assert await poll_once(rig.client, rig.engine, rig.store, "test-key", max_new=100) == 0
    assert len(rig.store.list_conversations(limit=500)) == 60


async def test_slot_without_a_day_asks_for_the_day_instead_of_assuming_tomorrow():
    rig = Rig()
    await rig.start()
    assert await rig.say("evening") == ["ask_slot"]
    assert await rig.say("yes") == ["ask_slot"] and rig.tms.write_posts == []
    assert await rig.say("tomorrow") == ["confirm_reattempt"]
    await rig.say("yes")
    assert rig.tms.shipments["AWB1"]["next_attempt"] == {"date": SAT, "slot": "evening"}


async def test_saying_the_same_decision_again_counts_as_the_confirmation():
    rig = Rig(reason="CUSTOMER_REFUSED")
    await rig.start()
    assert await rig.say("not ordered") == ["confirm_rto"]
    assert await rig.say("not ordered") == ["done_rto"]
    assert rig.tms.shipments["AWB1"]["status"] == "RTO_CONFIRMED" and len(rig.tms.write_posts) == 1


async def test_opt_out_confirmation_uses_the_language_of_the_stop_message():
    rig = Rig(language=None)
    rig.engine.detect_language = lambda text, current: "hinglish" if "band" in text else (current or "en")
    SCRIPT["message band karo"] = P(intent="stop", confident=True, has_stop_cue=True)
    await rig.start()
    turn = await rig.engine.handle(rig.cid, "message band karo")
    assert turn.messages[0].split("|")[:2] == ["optout_confirm", "hinglish"]


async def test_a_real_stop_request_wins_even_next_to_an_insult():
    rig = Rig()
    await rig.start()
    assert await rig.say("stop messaging me you idiots") == ["optout_confirm"]
    assert rig.tms.shipments["AWB1"]["opted_out"] is True and rig.status() == "opted_out"
    with pytest.raises(Conflict):
        await rig.engine.takeover(rig.cid)


async def test_tms_busy_before_the_write_keeps_the_decision_and_the_next_yes_completes_it():
    rig = Rig()
    await rig.start()
    await rig.say("tomorrow evening")
    rig.tms.fail_reads = 99
    rig.client.max_tries = 1
    assert await rig.say("yes") == ["try_again"]
    assert rig.status() == "awaiting_confirm" and rig.tms.write_posts == []
    rig.tms.fail_reads = 0
    assert await rig.say("yes") == ["done_reattempt"]
    assert len(rig.booked()) == 1


async def test_opt_out_the_tms_missed_is_retried_until_it_lands():
    rig = Rig()
    await rig.start()
    rig.tms.fail_reads = 99
    rig.client.max_tries = 1
    assert await rig.say("STOP") == ["optout_confirm"]            # the customer is told once, regardless
    assert rig.tms.shipments["AWB1"]["opted_out"] is False
    assert await rig.say("hello") == []                            # and is never messaged again
    rig.tms.fail_reads = 0
    assert await rig.engine.retry_optouts() == 1
    assert rig.tms.shipments["AWB1"]["opted_out"] is True
    assert await rig.engine.retry_optouts() == 0


async def test_an_address_the_customer_volunteers_never_reaches_the_model():
    from app.engine.machine import looks_like_address
    assert looks_like_address("office bhej do: 14 Residency Road, 3rd floor")
    assert not looks_like_address("kal 6 baje ke baad aana")
    rig = Rig()
    calls = []

    async def llm(masked, ctx):
        calls.append(masked)
        return None

    rig.engine.llm_parse = llm
    await rig.start()
    await rig.say("office bhej do: 14 Residency Road, 3rd floor")
    assert calls == []


async def test_bad_request_bodies_use_our_error_shape_and_never_echo_the_input():
    rig, http = http_rig()
    async with http:
        bad = await http.post("/api/eval/conversations", json={"tms_api_key": "secret-key-value"})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "BAD_REQUEST"
        assert "secret-key-value" not in bad.text
        await rig.start()
        long = await http.post(f"/api/eval/conversations/{rig.cid}/messages", json={"text": "x" * 50000})
        assert long.status_code == 200
        assert max(len(m["text"]) for m in rig.store.messages(rig.cid)) <= 2000
