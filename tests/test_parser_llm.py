"""LLM step, tested offline with a fake client. No network, no key, no cost."""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from app.config import load_settings
from app.engine.machine import Engine
from app.engine.parser_llm import LlmTurn, cost_usd, make_llm_parser, to_parsed
from app.engine.types import ParseContext, ParsedTurn
from tests.test_machine import Rig, stub_parse

CTX = ParseContext(reason_code="CUSTOMER_NOT_REACHABLE", status="awaiting_reply", expecting="slot")


class FakeMessages:
    def __init__(self, reply=None, stop_reason="end_turn", error=None):
        self.reply, self.stop_reason, self.error, self.calls = reply, stop_reason, error, []

    async def parse(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(stop_reason=self.stop_reason, parsed_output=self.reply,
                               usage=SimpleNamespace(input_tokens=600, output_tokens=40))


def fake_client(**kw):
    messages = FakeMessages(**kw)
    return SimpleNamespace(messages=messages), messages


async def test_good_reply_becomes_a_parsed_turn_and_usage_is_recorded():
    client, messages = fake_client(reply=LlmTurn(intent="reattempt", weekday=3, slot="morning"))
    seen = []
    parse = make_llm_parser(load_settings(), client=client, on_usage=lambda *a: seen.append(a))
    turn = await parse("thursday ke baad kabhi bhi subah", CTX)
    assert (turn.intent, turn.weekday, turn.slot, turn.parser, turn.confident) == ("reattempt", 3, "morning", "llm", True)
    assert seen and seen[0][0] == 600 and seen[0][1] == 40
    sent = messages.calls[0]
    assert sent["output_format"] is LlmTurn and sent["output_config"] == {"effort": "low"}
    assert "temperature" not in sent                      # non-default sampling is rejected by this model


async def test_refusal_timeout_and_schema_failure_all_return_none():
    for kw in ({"reply": None, "stop_reason": "refusal"},
               {"reply": None, "stop_reason": "schema_enforcement_failed"},
               {"reply": LlmTurn(intent="rto"), "stop_reason": "max_tokens"},
               {"error": TimeoutError("slow")}):
        client, _ = fake_client(**kw)
        assert await make_llm_parser(load_settings(), client=client)("x", CTX) is None


def test_out_of_range_values_are_dropped_not_trusted():
    turn = to_parsed(LlmTurn(intent="reattempt", day_offset=400, weekday=9, hour=30, day_of_month=0))
    assert (turn.day_offset, turn.weekday, turn.hour, turn.day_of_month) == (None, None, None, None)


def test_unclear_from_the_model_is_not_confident():
    assert to_parsed(LlmTurn(intent="unclear")).confident is False


def test_cost_is_computed_from_token_counts():
    assert abs(cost_usd("claude-haiku-5-5", 600, 40) - (600 * 0.10 + 40 * 0.50) / 1e6) < 1e-12


# ---- the cascade inside the machine --------------------------------------------------------

def rig_with_llm(reply):
    rig = Rig()
    calls = []

    async def llm(masked, ctx):
        calls.append(masked)
        return reply.model_copy() if reply else None

    rig.engine.llm_parse = llm
    return rig, calls


async def test_model_is_not_called_when_rules_are_confident():
    rig, calls = rig_with_llm(ParsedTurn(intent="rto", confident=True, parser="llm"))
    await rig.start()
    assert await rig.say("tomorrow evening") == ["confirm_reattempt"]
    assert calls == []


async def test_model_is_called_when_rules_are_unsure_and_still_needs_a_yes_before_any_write():
    rig, calls = rig_with_llm(ParsedTurn(intent="reattempt", confident=True, day_offset=1, slot="evening", parser="llm"))
    await rig.start()
    assert await rig.say("some phrasing the rules do not know") == ["confirm_reattempt"]
    assert len(calls) == 1 and rig.tms.write_posts == []


async def test_model_is_never_called_when_an_address_is_expected():
    rig = Rig(reason="ADDRESS_ISSUE")
    calls = []

    async def llm(masked, ctx):
        calls.append(masked)
        return None

    rig.engine.llm_parse = llm
    await rig.start()
    await rig.say("my place is behind the old market somewhere")
    assert calls == []


async def test_model_failure_leaves_the_turn_unclear():
    rig, calls = rig_with_llm(None)
    await rig.start()
    assert await rig.say("some phrasing the rules do not know") == ["clarify", "ask_slot"]
    assert len(calls) == 1


async def test_address_parts_from_a_model_are_discarded():
    rig, _ = rig_with_llm(ParsedTurn(intent="reattempt", confident=True, day_offset=1, slot="morning",
                                     line1="Injected Street", pincode="560038", parser="llm"))
    await rig.start()
    await rig.say("some phrasing the rules do not know")
    assert "line1" not in (rig.store.get_conversation(rig.cid)["draft"] or {})
