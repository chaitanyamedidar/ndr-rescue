"""TMS client and idempotent writer. These are the checks behind 'never double-book a re-attempt'."""
from __future__ import annotations

import asyncio

import pytest

from app.store import Store
from app.tms.models import TmsRejected, TmsUnauthorized, TmsUnavailable
from app.tms.writer import Writer, idem_key
from tests.fake_tms import FakeClock, FakeTms

SLOT_A = {"date": "2026-12-29", "slot": "evening"}
SLOT_B = {"date": "2026-12-30", "slot": "morning"}


def setup(n_shipments: int = 1):
    tms = FakeTms()
    for i in range(n_shipments):
        tms.add_shipment(f"AWB{i + 1}")
    store = Store()
    return tms, store, Writer(store)


# ---- client -------------------------------------------------------------------------------

async def test_pagination_returns_every_ndr_once_with_500s_injected():
    tms = FakeTms()
    for i in range(2000):
        tms.add_shipment(f"A{i:04d}")
    tms.fail_reads = 3
    seen = [n.ndr_id async for n in tms.client().list_ndrs()]
    assert len(seen) == 2000 and len(set(seen)) == 2000
    assert sum(1 for m, p in tms.calls if p == "/v1/ndr") == 40 + 3   # 40 pages of 50, plus 3 retried


async def test_limiter_never_exceeds_22_calls_in_any_60_seconds_and_never_stalls_a_turn():
    tms, clock = FakeTms(), FakeClock()
    tms.add_shipment()
    client = tms.client(clock, per_min=17.0)
    stamps = []
    tms.hook = lambda request: stamps.append(clock())
    for _ in range(80):
        await client.get_shipment("AWB1")
    for start in stamps:
        assert len([t for t in stamps if start <= t < start + 60]) <= 22
    assert max(clock.slept) < 4.0          # a saturated key waits seconds, not a minute


async def test_429_waits_for_retry_after_then_succeeds():
    tms, clock = FakeTms(), FakeClock()
    tms.add_shipment()
    tms.rate_limit_next = 1
    shipment = await tms.client(clock).get_shipment("AWB1")
    assert shipment.awb == "AWB1"
    assert any(21 <= s < 22 for s in clock.slept)


async def test_422_is_never_retried():
    tms, _, _ = setup()
    client = tms.client()
    with pytest.raises(TmsRejected) as err:
        await client.post_write("AWB1", "reattempt", {"date": "2027-01-03", "slot": "morning"}, "k1")
    assert err.value.code == "BAD_DATE"
    assert len(tms.write_posts) == 1


async def test_wrong_key_is_unauthorized_not_retried():
    tms, _, _ = setup()
    client = tms.client()
    client._api_key = "wrong"
    with pytest.raises(TmsUnauthorized):
        await client.get_shipment("AWB1")
    assert len(tms.calls) == 1


async def test_retries_stop_at_the_turn_deadline():
    from app import obs
    tms, clock = FakeTms(), FakeClock()
    tms.add_shipment()
    tms.fail_reads = 99
    token = obs.turn_deadline.set(clock() + 3.0)
    try:
        with pytest.raises(TmsUnavailable):
            await tms.client(clock).get_shipment("AWB1")
    finally:
        obs.turn_deadline.reset(token)
    assert clock() - 1000.0 <= 3.0


async def test_write_without_idempotency_key_is_refused_by_the_client():
    tms, _, _ = setup()
    with pytest.raises(ValueError):
        await tms.client().post_write("AWB1", "reattempt", SLOT_A, "")


# ---- writer -------------------------------------------------------------------------------

async def test_write_applied_but_response_lost_books_exactly_once():
    tms, store, writer = setup()
    tms.lose_response_after_write = 1
    result = await writer.execute(tms.client(), conversation_id="c1", awb="AWB1", action="reattempt",
                                  payload=SLOT_A, revision=1)
    assert result.status == "done"
    assert len(tms.events("AWB1", "REATTEMPT_SCHEDULED")) == 1
    keys = {k for _, k in tms.write_posts}
    assert len(tms.write_posts) == 2 and len(keys) == 1      # retried, with the same key
    assert store.last_intent("c1")["status"] == "done"


async def test_response_lost_on_every_retry_is_confirmed_by_reading_the_shipment():
    tms, store, writer = setup()
    tms.lose_response_after_write = 1
    client = tms.client(max_tries=1)                         # no retry left: must verify by read
    result = await writer.execute(client, conversation_id="c1", awb="AWB1", action="reattempt",
                                  payload=SLOT_A, revision=1)
    assert result.status == "done"
    assert store.last_intent("c1")["note"] == "verified_by_read"
    assert len(tms.events("AWB1", "REATTEMPT_SCHEDULED")) == 1


async def test_slot_a_then_b_then_a_ends_on_a_with_three_writes():
    tms, store, writer = setup()
    client = tms.client()
    for revision, payload in enumerate([SLOT_A, SLOT_B, SLOT_A], start=1):
        result = await writer.execute(client, conversation_id="c1", awb="AWB1", action="reattempt",
                                      payload=payload, revision=revision)
        assert result.status == "done" and not result.skipped
    assert tms.shipments["AWB1"]["next_attempt"] == SLOT_A
    assert len(tms.events("AWB1", "REATTEMPT_SCHEDULED")) == 3
    assert idem_key("c1", "AWB1", "reattempt", SLOT_A, 1) != idem_key("c1", "AWB1", "reattempt", SLOT_A, 3)


async def test_two_conversations_booking_the_same_slot_send_one_post():
    tms, store, writer = setup()
    client = tms.client()
    first = await writer.execute(client, conversation_id="c1", awb="AWB1", action="reattempt",
                                 payload=SLOT_A, revision=1)
    second = await writer.execute(client, conversation_id="c2", awb="AWB1", action="reattempt",
                                  payload=SLOT_A, revision=1)
    assert first.status == second.status == "done" and second.skipped
    assert len(tms.write_posts) == 1
    assert len(tms.events("AWB1", "REATTEMPT_SCHEDULED")) == 1


async def test_two_concurrent_executes_of_one_decision_send_one_post():
    tms, store, writer = setup()
    client = tms.client()
    results = await asyncio.gather(*[
        writer.execute(client, conversation_id="c1", awb="AWB1", action="reattempt", payload=SLOT_A, revision=1)
        for _ in range(2)
    ])
    assert [r.status for r in results] == ["done", "done"]
    assert len(tms.write_posts) == 1


async def test_rejected_write_is_reported_not_retried():
    tms, store, writer = setup()
    result = await writer.execute(tms.client(), conversation_id="c1", awb="AWB1", action="reattempt",
                                  payload={"date": "2027-01-03", "slot": "morning"}, revision=1)
    assert (result.status, result.code) == ("rejected", "BAD_DATE")
    assert len(tms.write_posts) == 1
    assert store.last_intent("c1")["status"] == "rejected"


async def test_every_write_fails_and_the_read_fails_gives_unknown():
    tms, store, writer = setup()
    tms.fail_all_writes = True
    clock = FakeClock()
    client = tms.client(clock, max_tries=2)

    def break_reads_after_precheck(request):
        if request.method == "POST":
            tms.fail_reads = 99
    tms.hook = break_reads_after_precheck
    result = await writer.execute(client, conversation_id="c1", awb="AWB1", action="reattempt",
                                  payload=SLOT_A, revision=1)
    assert result.status == "unknown"
    assert store.last_intent("c1")["status"] == "unknown"
    assert tms.shipments["AWB1"]["next_attempt"] is None


async def test_no_reattempt_after_a_confirmed_rto_even_though_the_tms_would_allow_it():
    tms, store, writer = setup()
    client = tms.client()
    await writer.execute(client, conversation_id="c1", awb="AWB1", action="rto", payload={"reason": "x"}, revision=1)
    result = await writer.execute(client, conversation_id="c1", awb="AWB1", action="reattempt",
                                  payload=SLOT_A, revision=2)
    assert (result.status, result.code) == ("refused", "rto_confirmed")
    assert len(tms.events("AWB1", "REATTEMPT_SCHEDULED")) == 0


async def test_prepaid_matches_the_pending_state_the_tms_really_returns():
    tms, store, writer = setup()
    tms.lose_response_after_write = 1
    result = await writer.execute(tms.client(max_tries=1), conversation_id="c1", awb="AWB1",
                                  action="payment_mode", payload={"mode": "prepaid"}, revision=1)
    assert result.status == "done"
    assert tms.shipments["AWB1"]["payment_mode"] == "PREPAID_PENDING"


async def test_startup_reconcile_reads_only_and_never_resends():
    tms, store, writer = setup(2)
    client = tms.client()
    conv_a = store.create_conversation(awb="AWB1", status="awaiting_confirm", tms_key="k")
    conv_b = store.create_conversation(awb="AWB2", status="awaiting_confirm", tms_key="k")
    # A: the write landed before the crash.  B: it did not.
    tms.shipments["AWB1"].update(status="REATTEMPT_SCHEDULED", next_attempt=SLOT_A)
    for conv, awb in ((conv_a, "AWB1"), (conv_b, "AWB2")):
        store.insert_intent(conversation_id=conv["id"], awb=awb, action="reattempt", payload=SLOT_A,
                            revision=1, idem_key=idem_key(conv["id"], awb, "reattempt", SLOT_A, 1))
    assert await writer.reconcile_pending(lambda key: client) == 2
    assert store.last_intent(conv_a["id"])["status"] == "done"
    assert store.last_intent(conv_b["id"])["status"] == "unknown"
    assert store.get_conversation(conv_b["id"])["status"] == "needs_ops"
    assert tms.write_posts == []


async def test_no_call_is_started_once_the_turn_deadline_has_passed():
    from app import obs
    tms, clock = FakeTms(), FakeClock()
    tms.add_shipment()
    token = obs.turn_deadline.set(clock() - 1.0)
    try:
        with pytest.raises(TmsUnavailable):
            await tms.client(clock).get_shipment("AWB1")
    finally:
        obs.turn_deadline.reset(token)
    assert tms.calls == []


async def test_a_rate_limit_wait_longer_than_the_turn_fails_fast_and_sends_nothing():
    from app import obs
    tms, clock = FakeTms(), FakeClock()
    tms.add_shipment()
    client = tms.client(clock, per_min=17.0)
    for _ in range(5):
        await client.get_shipment("AWB1")                 # the burst is spent
    token = obs.turn_deadline.set(clock() + 1.0)          # less time left than one refill takes
    try:
        with pytest.raises(TmsUnavailable) as err:
            await client.get_shipment("AWB1")
    finally:
        obs.turn_deadline.reset(token)
    assert err.value.code == "RATE_WAIT" and len(tms.calls) == 5
