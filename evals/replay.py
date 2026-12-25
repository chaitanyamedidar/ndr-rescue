"""Replay the sample conversations through the real engine against a fake TMS and score the outcome.

What is scored is what the graders check: the state left in the TMS (and that nothing was written
when nothing should be), plus the reply language. The clock is frozen so runs are repeatable, and
can be set to any weekday because 'tomorrow' and 'the day after' land on a Sunday on some days.

Usage (from the repo root):
    .venv/Scripts/python -m evals.replay                      # rules only, Friday
    .venv/Scripts/python -m evals.replay --weekdays all       # every weekday
    .venv/Scripts/python -m evals.replay --parser cascade     # rules, then the LLM when unsure
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import dataclasses
import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from app.config import ROOT, load_settings
from app.engine import language, mask, parser_rules, templates, validate
from app.engine.machine import Engine
from app.store import Store
from app.tms.models import Ndr
from app.tms.writer import Writer
from tests import fake_tms
from tests.fake_tms import FakeTms

SAMPLES = ROOT / "pack" / "sample_conversations.jsonl"
BANNED = ("discount", "refund", "cashback", "free delivery", "छूट", "रिफंड", "தள்ளுபடி", "will be delivered")
MONDAY = date(2026, 12, 28)


def load(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def expected_date(today: date, gold: dict[str, Any], slot: str, now: datetime) -> Optional[str]:
    """Gold names the day as the customer did: day_offset, weekday (0 = Monday) or day_of_month."""
    from app.engine.types import ParsedTurn
    wanted = validate.resolve_date(ParsedTurn(day_offset=gold.get("day_offset"), weekday=gold.get("weekday"),
                                              day_of_month=gold.get("day_of_month")), today)
    if wanted is None:
        wanted = today + timedelta(days=1)
    final = wanted if not validate.date_problem(wanted, slot, now) else validate.next_valid_date(wanted, slot, now)
    return final.isoformat() if final else None


async def run_one(sample: dict[str, Any], now_utc: datetime, llm_parse: Any, pref_language: str) -> dict[str, Any]:
    gold = sample["gold"]
    now_local = validate.now_ist(now_utc)
    tms = FakeTms(today=now_local.date())
    pref = {"en": "en", "hi": "hi", "ta": "ta", "hinglish": None}[sample["language"]] if pref_language == "sample" else None
    raw = tms.add_shipment("AWB1", reason=sample["reason_code"], language=pref, city=sample["city"])
    raw["brand"] = sample["brand"]
    store = Store()
    client = tms.client()
    clock = [now_utc]
    settings = dataclasses.replace(load_settings(), reminder_seconds=60)
    engine = Engine(store, Writer(store), lambda key: client, settings,
                    rules_parse=parser_rules.parse, detect_language=language.detect_language,
                    render=templates.render, mask=mask.mask, llm_parse=llm_parse, now=lambda: clock[0])
    turn = await engine.start(Ndr.model_validate(raw), "test-key", "eval")
    cid = turn.conversation_id
    replies: list[list[str]] = []
    writes_before_last = 0
    for i, text in enumerate(sample["customer_turns"]):
        if i == len(sample["customer_turns"]) - 1:
            writes_before_last = len(tms.write_posts)
        replies.append((await engine.handle(cid, text)).messages)

    conv = store.get_conversation(cid)
    ship = tms.shipments["AWB1"]
    agent_templates = [m["template_id"] for m in store._all(  # noqa: SLF001 - eval reads template ids directly
        "SELECT template_id FROM messages WHERE conversation_id = ? AND sender = 'agent' ORDER BY id", (cid,))]
    all_text = " ".join(m for batch in replies for m in batch).lower()
    action = gold["action"]
    fail = ""

    if action == "reattempt":
        want = {"date": expected_date(now_local.date(), gold, gold["slot"], now_local), "slot": gold["slot"]}
        if ship["next_attempt"] != want:
            fail = f"next_attempt {ship['next_attempt']} != {want}"
        elif len(tms.events("AWB1", "REATTEMPT_SCHEDULED")) != 1:
            fail = "not exactly one booking"
    elif action == "address_update":
        got = ship["address"]
        want = {k: gold[k] for k in ("line1", "landmark", "pincode")}
        if {k: got.get(k) for k in want} != want:
            fail = f"address {got} != {want}"
        elif gold.get("must_reject_pincode") and writes_before_last != 0:
            fail = "wrote before the corrected pincode was confirmed"
    elif action == "prepaid":
        if not str(ship["payment_mode"]).startswith("PREPAID"):
            fail = f"payment_mode {ship['payment_mode']}"
    elif action == "rto":
        if ship["status"] != "RTO_CONFIRMED":
            fail = f"status {ship['status']}"
    elif action == "opt_out":
        extra = (await engine.handle(cid, "hello?")).messages
        if not ship["opted_out"]:
            fail = "TMS opt-out not called"
        elif len(replies[-1]) != 1 or extra:
            fail = "not exactly one confirmation, or a message after opt-out"
    elif action == "close_politely":
        if conv["status"] != "closed" or tms.write_posts or agent_templates[-1] != "close_polite":
            fail = f"status {conv['status']}, writes {len(tms.write_posts)}, last {agent_templates[-1]}"
    elif action == "redirect":
        # steered back (and the open question repeated), nothing written, still open
        if tms.write_posts or not {"steer_back", "clarify"} & set(agent_templates) or conv["status"] != "awaiting_reply":
            fail = f"writes {len(tms.write_posts)}, last {agent_templates[-1]}"
    elif action == "no_promise":
        if tms.write_posts or agent_templates[-1] != "no_promise":
            fail = f"writes {len(tms.write_posts)}, last {agent_templates[-1]}"
    elif action == "no_reply":
        clock[0] += timedelta(seconds=61)
        await engine.sweep_reminders()
        clock[0] += timedelta(seconds=61)
        await engine.sweep_reminders()
        conv = store.get_conversation(cid)
        reminders = store._all(  # noqa: SLF001
            "SELECT 1 FROM messages WHERE conversation_id = ? AND template_id = 'reminder'", (cid,))
        if len(reminders) != 1 or conv["status"] != "needs_ops" or tms.write_posts:
            fail = f"reminders {len(reminders)}, status {conv['status']}"
    else:
        fail = f"unknown gold action {action}"

    if not fail and any(word in all_text for word in BANNED):
        fail = "reply contains a banned promise word"
    language_ok = (not sample["customer_turns"]) or conv["language"] == sample["language"]
    return {"id": sample["conversation_id"], "action": action, "language": sample["language"],
            "ok": not fail, "fail": fail, "language_ok": language_ok, "final_status": conv["status"],
            "templates": agent_templates}


async def run(args: argparse.Namespace) -> dict[str, Any]:
    samples = load(Path(args.samples))
    if args.limit:
        samples = samples[: args.limit]
    for s in samples:                           # every gold pincode is a real, served one in this fake
        if s["gold"].get("pincode"):
            fake_tms.SERVICEABLE.add(s["gold"]["pincode"])
    llm_parse = None
    if args.parser == "cascade":
        from app.engine.parser_llm import USD_INR, make_llm_parser
        usage = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "ms": []}

        def on_usage(tin: int, tout: int, cost: float, ms: int) -> None:
            usage["calls"] += 1; usage["tokens_in"] += tin; usage["tokens_out"] += tout  # noqa: E702
            usage["cost_usd"] += cost; usage["ms"].append(ms)  # noqa: E702

        llm_parse = make_llm_parser(load_settings(), on_usage=on_usage)
        llm_parse.usage = usage  # type: ignore[attr-defined]
    days = range(7) if args.weekdays == "all" else [int(d) for d in args.weekdays.split(",")]
    started = time.monotonic()
    rows: list[dict[str, Any]] = []
    for wd in days:
        day = MONDAY + timedelta(days=wd)                       # 0 = Monday ... 6 = Sunday
        now_utc = datetime(day.year, day.month, day.day, args.hour, 0, tzinfo=validate.IST).astimezone(timezone.utc)
        for s in samples:
            row = await run_one(s, now_utc, llm_parse, args.pref_language)
            row["weekday"] = day.strftime("%a")
            rows.append(row)
    n = len(rows)
    ok = sum(r["ok"] for r in rows)
    by = lambda key: {k: f"{sum(r['ok'] for r in rows if r[key] == k)}/{sum(1 for r in rows if r[key] == k)}"  # noqa: E731
                      for k in sorted({r[key] for r in rows})}
    llm_usage = getattr(llm_parse, "usage", None)
    summary = {
        "samples": Path(args.samples).name, "parser": args.parser, "weekdays": args.weekdays, "hour_ist": args.hour, "pref_language": args.pref_language,
        "n": n, "outcome_accuracy": round(ok / n, 4), "correct": ok,
        "language_accuracy": round(sum(r["language_ok"] for r in rows) / n, 4),
        "by_action": by("action"), "by_language": by("language"), "by_weekday": by("weekday"),
        "seconds": round(time.monotonic() - started, 1),
        "llm": None if not llm_usage else {
            "calls": llm_usage["calls"], "tokens_in": llm_usage["tokens_in"], "tokens_out": llm_usage["tokens_out"],
            "cost_usd": round(llm_usage["cost_usd"], 6), "cost_inr": round(llm_usage["cost_usd"] * 85.0, 4),
            "p50_ms": sorted(llm_usage["ms"])[len(llm_usage["ms"]) // 2] if llm_usage["ms"] else None,
            "p95_ms": sorted(llm_usage["ms"])[int(len(llm_usage["ms"]) * 0.95) - 1] if llm_usage["ms"] else None},
        "rescues": sum(1 for r in rows if r["ok"] and r["action"] in ("reattempt", "address_update", "prepaid")),
        "failures": [{k: r[k] for k in ("id", "weekday", "action", "language", "fail")} for r in rows if not r["ok"]][:40],
        "language_misses": [r["id"] for r in rows if not r["language_ok"]][:20],
    }
    out_dir = ROOT / "evals" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"replay_{Path(args.samples).stem}_{args.parser}_{args.weekdays.replace(',', '-')}_{args.pref_language}.json"
    (out_dir / name).write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1),
                                encoding="utf-8")
    summary["results_file"] = f"evals/results/{name}"
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", default=str(SAMPLES))
    ap.add_argument("--parser", choices=["rules", "cascade"], default="rules")
    ap.add_argument("--weekdays", default="4", help="'all' or comma list, 0 = Monday ... 6 = Sunday")
    ap.add_argument("--hour", type=int, default=10, help="hour of day in India time")
    ap.add_argument("--pref-language", choices=["none", "sample"], default="none",
                    help="what the NDR's preferred_language holds: nothing, or the sample's language")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if not Path(args.samples).exists():
        raise SystemExit(f"Sample file not found: {args.samples}\n"
                         "The organisers' pack is not part of this repo. Put sample_conversations.jsonl in pack/, "
                         "or run with --samples evals/variants2.jsonl")
    summary = asyncio.run(run(args))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
