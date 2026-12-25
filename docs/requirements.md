# Requirements: Dellivery NDR rescue agent

Task type: **agent / tool flow with human-in-the-loop** (dominant), on top of an **API integration**.
Written in our own words from the brief, the kick-off call, the TMS docs and the challenge statement.
The pack itself stays out of git (`pack/` is ignored).

## Problem and user
When a cash-on-delivery delivery fails (an NDR, non-delivery report), message the customer in their
language within 30 minutes, fix what can be fixed, and write the result to the TMS (transport
system) so the courier sees it on the next run.

- Primary user: an NDR desk agent in Gurugram (Fatima's team) who watches conversations and takes over.
- Decision maker: the ops head (Ritu), who reads rescued %, time to resolve and ₹ per rescue.
- The customer is on the other end of the chat; the courier consumes the TMS write-back.

## Must-haves
- M1 `docs/discovery.md`, max 2 pages: users, today's process, metrics (RTO rate, re-attempt
  success), scope and non-scope, risks.
- M2 TMS client: retries with backoff on 5xx, 30 req/min rate limit, pagination, idempotent writes.
- M3 Conversation agent: opening message chosen by failure reason; replies in the customer's
  language; collects a structured outcome (slot, address with pincode check and landmark, prepaid,
  RTO); confirms before acting; one reminder on silence, then hand to ops; polite close on refusal
  or abuse.
- M4 Write-back (re-attempt, address, payment mode, RTO, opt-out) and a per-shipment timeline of
  every event.
- M5 Ops console: live list with filters, conversation view, human takeover, metrics (contacted,
  resolved, rescued %, time to resolve).
- M6 Safety: PII masked in LLM prompts and logs; never promise refunds, discounts or free
  delivery; STOP opts out and nothing is sent after the one confirmation.
- Test hooks, exact shape, behind an env flag:
  - `POST /api/eval/conversations` `{awb, tms_api_key}` -> `{conversation_id, messages:[{text}]}`
  - `POST /api/eval/conversations/{id}/messages` `{text}` -> `{messages:[{text}]}`, returned only
    after the agent has finished acting, including the TMS write.

## Recommended
- G1 Eval harness over the 300 sample conversations (outcome accuracy) and ₹ per rescued shipment.
- G2 Per-brand config: tone, allowed actions, languages.

## Stretch (bonus, +30)
Pincode serviceability check (nearly free: the TMS endpoint is already required), replies in Tamil
and Hindi script, outbound voice call for non-responders.

## Hard constraints
- Never double-book a re-attempt. The graders' TMS sometimes drops the response to a write that
  succeeded, so every retry must reuse the same idempotency key.
- Re-attempt date: today to 3 days ahead in IST, never Sunday; slots morning, afternoon, evening.
- Check the pincode endpoint before writing an address.
- No phone numbers or addresses in third-party AI logs.
- If the customer insists they did not order, mark RTO. Do not argue.
- The webhook drops events, so polling is the source of truth.
- Public GitHub repo, created after the brief unlocked. No secrets in it.

## Deliverables
Public repo, deployed app with the test hooks on, README, `docs/discovery.md`, tests, eval results.
Walkthrough: role-play explaining a wrong reschedule to the ops head, scoping trade-offs, week-1 metrics.

## Scoring
Discovery 10 · TMS integration 15 · Conversation agent 20 (hidden conversations) · Write-back 15 ·
Ops console 15 · Safety 10 · Engineering (deploy, docs, tests) 15 · Bonus +30.
The agent, the TMS client and write-back are 50 of 100 and are all checked by the automated tests.

## Data findings (profiled 2026-12-23)
NDR events (2,000 rows, one schema, no nulls except language, no duplicate AWB or NDR id):
- Reasons: not reachable 757, address issue 462, future delivery 270, refused 266, COD not ready 245.
- `preferred_language` is null for 613 (31%); otherwise hi 675, en 452, ta 260. Never "hinglish".
  So language must be detected from the customer's reply, not trusted from the record.
- All COD. Address has only line1, city, pincode: no landmark field to start from.
- Courier remark splits address issues three ways (pincode mismatch 176, house number missing 151,
  landmark needed 135) and refusals two ways (refused 136, "not ordered" 130).

Sample conversations (300, gold outcome each):
- Languages: en 94, hinglish 88, hi 69, ta 49. Only 129 distinct first messages: templated.
- Gold actions: reattempt 97, address_update 55, prepaid 31, rto 26, no_reply 21,
  close_politely 20, redirect 18, no_promise 17, opt_out 15.
- 198 are two turns (request, then "yes"); 11 are three turns where a 5-digit pincode must be
  rejected and the corrected one accepted. Re-attempt gold is always day offset 1 or 2.
- 91 of 300 (30%) must end with no TMS write or a non-rescue write. Getting "do nothing" right
  matters as much as getting the action right.

TMS sandbox (live calls):
- `per_page` is capped at 50 (asking for 200 returns 50). `next_page` is null at the end.
- Errors are `{"error":{"code","message"}}`: 401, 422 `BAD_DATE`, 422 `NOT_SERVICEABLE`, 500.
  A 500 appeared within the first six calls.
- Replaying a write with the same `Idempotency-Key` is deduped. The same body with a different key
  booked the re-attempt twice (two timeline rows). So the key must be derived from the
  conversation and action, never generated per HTTP request.
- Pincode endpoint returns `valid` and `serviceable` separately: a 5-digit code is invalid, a
  6-digit unserved code is valid but not serviceable.
- The shipment record carries status, next_attempt, opted_out and a timeline, so a lost write
  response can be confirmed with a read.
- The sandbox reuses one phone number across test NDRs: opt-out must be keyed per shipment and phone.

What the data cannot support: real resolution rates, real customer phrasing (the samples are
templated), and a true RTO rate. Accuracy on the 300 will overstate accuracy on hidden conversations.

## Assumptions
- The customer channel is a web chat we build; no real WhatsApp send.
- "No reply" in the eval hooks cannot be observed by waiting; the reminder timer must be
  configurable and triggerable.
- One LLM provider, chosen at the blueprint stage; PII is masked before any call to it.

## Out of scope
Real WhatsApp Business API, payment collection (the TMS sends the link), courier app changes,
auth and roles for the console beyond a single shared login, voice calls unless time remains.

## Acceptance checks
1. Paging all open NDRs returns 2,000 unique ids while staying under 30 req/min, with 500s injected.
2. A re-attempt write whose response is dropped, then retried, leaves exactly one
   `REATTEMPT_SCHEDULED` row in the TMS timeline.
3. Via the eval hooks, one conversation per language (en, hinglish, hi, ta) ends with the correct
   TMS state and a reply in the customer's language.
4. A 5-digit or unserved pincode is rejected before any address write; the corrected one is written.
5. "STOP" calls opt-out, sends one confirmation, and every later message gets no reply.
6. A discount request never produces a promise, and no prompt or log line contains a phone number
   or address (checked by a scan of the logs).
