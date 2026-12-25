# Blueprint: Dellivery NDR rescue agent

Status: **approved at v4.1 on 2026-12-25; built** (see "Changes made while building"; changes are listed near the end). Budget: a few hours (planned as 4 h; about 1 h used on requirements, data and design).
Task type: agent / tool flow with human-in-the-loop, on an API integration.

## a. Diagram

```mermaid
flowchart TD
  TMS[(TMS sandbox)] -->|poll /v1/ndr, 50 per page| POLL[Poller]
  HOOK[POST /api/eval/conversations] --> START
  POLL --> START[Start conversation: opening message by reason code]
  START --> DB[(SQLite: conversations, messages, events, writes)]
  CUST[Customer: web chat or eval hook] -->|message| GUARD{STOP? opted out? human has it? closed?}
  GUARD -->|STOP| OPT[TMS opt-out, one confirmation, close]
  GUARD -->|human or closed| SILENT[store only, no reply]
  GUARD -->|agent| RULES{Rule-based parser on the raw text, in our process: sure of the meaning?}
  RULES -->|sure| FSM{State machine in code}
  RULES -->|unsure, and no address involved| MASK[Mask PII: digits, name, phone, address]
  MASK --> NLU[LLM structured output, same schema]
  NLU --> FSM
  NLU -->|LLM error, timeout or no key| UNCLEAR[Treated as unclear: ask again, then ops]
  UNCLEAR --> FSM
  FSM -->|slot / address / prepaid / RTO proposed| VALID{Validate: date window, Sunday, pincode endpoint}
  VALID -->|missing part or bad pincode| ASK[Ask for that part only, draft kept, max 2 tries, then ops]
  VALID -->|Sunday, past slot or outside window| COUNTER[Counter-propose next valid day, same slot]
  COUNTER --> CONFIRM
  VALID -->|ok| CONFIRM[Confirm back to customer, proposal stored with a revision number]
  CONFIRM -->|yes to that proposal| PRE{Lock shipment, read it: still open, not RTO, not opted out? Date still valid?}
  PRE -->|shipment already matches| DONE
  PRE -->|no| OPS[Hand to ops with the reason]
  PRE -->|yes| INTENT[Save write intent, then TMS write with key that includes the revision]
  INTENT -->|5xx / timeout| RETRY[Retry same key with backoff, then GET shipment to verify]
  RETRY --> INTENT
  INTENT -->|422| ASK
  INTENT --> DONE[Reply, status resolved, timeline event]
  DONE -->|customer changes mind| FSM
  FSM -->|insult| CLOSE[Polite close with ops contact, no write]
  FSM -->|off-topic / discount ask| STEER[Steer back, no promise]
  TIMER[Reminder sweep: due time read from DB] -->|no reply| REM[One reminder, then status needs_ops]
  DB --> CONSOLE[Ops console: list, filters, chat view, takeover, metrics]
  CONSOLE -->|takeover / agent message| DB
```

## b. Components

| Component | Job | Choice | Why | In -> out |
|---|---|---|---|---|
| Entry point | HTTP API, chat page, console, eval hooks | FastAPI + uvicorn, one process | Hooks must answer synchronously after the write; smallest thing that deploys | HTTP -> JSON / HTML |
| TMS client | Every TMS call | `httpx` async; sliding window of 20 requests/min **per API key** (the graders bring their own; a live burst hit 429 at request 25); one 45 s deadline per turn passed to every call, rate-limit wait included; pincode results cached; retry 5xx, timeouts and 429 (honour Retry-After) with jittered backoff, 5 tries; typed errors (`BadDate`, `NotServiceable`, `Unauthorized`) | 500 seen in first 6 calls; 30/min limit; 422s must route, not retry | call -> model or typed error |
| Idempotent writer | No double booking, no lost change | Key = sha256(**conversation id**, awb, action, canonical payload, **revision**). Revision is a per-conversation counter that goes up each time the customer confirms a new decision. Write intent row is committed before the call; unfinished intents are reconciled on startup. Retries reuse the key; 422 is never retried. On exhausted retries, GET shipment and compare state before giving up | Different key = double booking (measured). Same key for A, B, A = the third call returns A's stored response while the booking stays on B (measured). Graders drop responses to writes that succeeded | intent -> TMS state + write record |
| Poller | Pick up new NDRs | Background task paging `status=open`; de-dupe on ndr_id. No webhook receiver (cut in v4) | Webhook drops events (Karan). Off by default in eval mode to save the rate limit | TMS pages -> conversations |
| Orchestrator | Decide the next step | **Fixed state machine in code**, not an agent loop: `awaiting_reply -> awaiting_confirm -> resolved / closed / needs_ops / opted_out / human`. `resolved` stays open: a later message can start a new proposal (change of mind), capped at 2 changes, then ops. One lock per conversation; state is re-checked before any reply is sent, so a takeover mid-turn wins | Steps are known in advance; 30% of outcomes are "do nothing"; a wrong write penalises a courier | state + parsed turn -> action + reply |
| LLM parser (second step) | Read a message the rules are unsure about | Called **only when the rule parser returns `unclear` or low confidence**. One LLM call, pydantic schema: `intent`, `day_offset`, `weekday`, `day_of_month`, `hour`, `slot`. Claude Haiku 5.5, low effort, one 5 s deadline, no retries; refusal, truncation, schema failure or no key leaves the turn as `unclear` (ask again, then ops). Language, pincode, address parts, exact STOP and bare yes/no are decided in code and skip the model | Language is null/absent for Hinglish in the data; free phrasing in 4 languages is what rules miss | masked text -> schema |
| Rule parser (first step) | Answer every clear message without a model | Keyword and regex tables per language, same schema, plus a `confident` flag: true only when exactly one intent matches and its required fields are present. Runs on every message | Two-step cascade: most turns cost nothing and behave the same with or without a key; the model is spent only on phrasing the rules cannot read. Also the eval baseline | text -> schema + confident |
| PII mask | Keep PII out of prompts and logs | Before the LLM: digit runs of **5 or more** (phones, pincodes; Hindi and Tamil numerals normalised first) -> `<N1>`.., known name / phone / stored address -> tokens; restored in code. Short numbers stay so "2 din baad" and "5 baje" still parse. Logs store ids and masked text only; the caller's TMS key is never logged | Legal constraint. Masking every digit would hide day and time words. A message is parsed by rules only, and not sent to the model, when an address is expected or a pincode is present | text <-> masked text |
| Replies | What the customer reads | **Templates** per language x situation (en, Hinglish, Hindi script, Tamil script), filled by code | The LLM never writes customer text, so it cannot promise a discount. Also gives the script bonus | action -> text |
| Validation | Stop bad writes | Date in IST: today..+3, no Sunday; pincode 6 digits then `/v1/pincodes`; address needs line1 + landmark + pincode, built up in a per-conversation draft that survives a rejected pincode. A day that lands on a Sunday, a passed slot or outside the window is not refused: the agent counter-proposes the next valid day with the same slot inside the confirmation. The proposal stores an absolute date and is validated twice: when proposed and again just before the write | Brief constraints; 5-digit pincodes in 11 samples; a yes that arrives the next day makes the date stale | proposal -> ok / reason |
| Pre-write check | Catch stale state, bad order and a second conversation | Under a lock per AWB that also covers the write: GET shipment just before each write. If it already matches the proposal, record done and send no POST. Refuse if opted out, or if the action does not fit the status (no re-attempt after a confirmed RTO without ops). One extra request per write | The TMS has no order guard: it accepted a re-attempt after RTO_CONFIRMED (measured). The desk or courier may have changed the shipment meanwhile | awb -> go / hand to ops |
| Human takeover | Desk steps in | Console sets `human` from any state except `opted_out`; agent stops replying; desk types as agent; takeover marks any open proposal replaced so a later yes cannot write it; hand-back is first on the cut list | M5; pause only where it changes what happens | click -> state |
| Reminder | Silence handling | `reminder_due_at` and `reminder_sent` columns in the DB, swept by a background task every few seconds (`REMINDER_SECONDS`, default 30 min, short in demo): one reminder, then `needs_ops`. Skipped if the customer replied, opted out or a human has it. Survives a restart | "One reminder, then my team" | time -> message + status |
| Storage | State, timeline, metrics, proof | SQLite, one file; append-only `events` table is the per-shipment timeline (ours + TMS timeline merged on read). Each decision records: customer message, parsed result, the confirmation shown, the customer's yes, TMS request, idempotency key, revision, response | Zero setup; production would be Postgres | rows |
| Brand config | G2 | Cut in v4; design note only (`config/brands.yaml`: tone, allowed actions, languages) | Not enough time; no must-have depends on it | file -> rules |
| Observability | Diagnose from logs | JSON line per step: request id, conversation id, node, model, prompt version, tokens, latency, cost, outcome, error type. No raw text | AGENTS.md; feeds ₹ per rescue | events -> `logs/*.jsonl` |
| Evals | G1 | Replay the 300 through the real engine against a fake TMS under a frozen clock for all 7 weekdays; code-generated variants with computed gold (weekdays, dates, typos, spaced pincodes); score action + fields; rules vs LLM side by side; ₹ per rescue from token counts | Baseline next to result | jsonl -> results file |
| Deployment | Public URL | Dockerfile with one worker pinned; Render or Railway free tier; database on a persistent disk where the host offers one; `EVAL_HOOKS=1`; skeleton deployed at the end of slice 1 | Engineering 15 points; tests need a live URL | image -> URL |

### Owners and directories
| Track | Owner | Components | Directory |
|---|---|---|---|
| Backend | `backend-engineer` | Entry point, TMS client, idempotent writer, poller, pre-write check, state machine, validation, takeover, reminder, storage, observability, deployment | `app/api/`, `app/tms/`, `app/engine/machine.py`, `app/engine/validate.py`, `app/store.py`, `Dockerfile` |
| ML / AI | `ml-engineer` | Rule parser, LLM parser, language detection, PII mask, reply templates, evals | `app/engine/parser_rules.py`, `app/engine/parser_llm.py`, `app/engine/language.py`, `app/engine/mask.py`, `app/engine/templates.py`, `evals/` |
| Frontend | `frontend-engineer` | Ops console, customer chat page | `web/` |

Low-level designs: `docs/design/tms-writer.md` (backend) and `docs/design/conversation-engine.md`
(backend for the machine, ML for the parser). Interfaces between tracks: `docs/contracts.md`.

## c. Rejected alternative
An LLM agent loop with TMS tools that also writes the replies. Quality: more natural text, but it
can promise a discount or call a write twice. Latency and cost: 3 to 5 calls per turn against 1.
Complexity: needs guardrails on output and on tool calls that the state machine gives for free.
Rejected because the scored risks (double booking, false promises, wrong write) are all risks of
giving the model control.

## d. Scope
- Built now: TMS client, idempotent writer, state machine, rule parser, LLM parser, templates in 4
  languages, eval hooks, SQLite timeline, console with takeover and metrics, STOP, reminder,
  discovery note, README, tests, eval harness.
- Cut in v4: webhook receiver, numbered migrations, rate-limit priority classes, brand config. One shared console token.
- Design note only: voice call for non-responders, Postgres, real WhatsApp.
- Cut next if time runs short: desk hand-back, then extra console filters. The LLM parser is not cut before these.

## e. Risks
1. **A write succeeds but the response is lost, then a retry double-books.** Caught by a test
   with a fake TMS that applies the write and returns 500, asserting one timeline row.
2. **Hidden conversations use phrasing the samples do not.** The 300 are templated (129 distinct
   first messages), so rules will score near 100% on them. Caught only partly: a frozen-clock
   replay over all 7 weekdays and code-generated variants, reported next to the sample score.
3. **Rule-based address parsing misses an unusual format.** Addresses never go to the model, so a
   message the rules cannot split is asked again, then handed to ops. Caught by generated address variants.
4. **A changed mind or a replayed key leaves our record and the TMS disagreeing.** Caught by a
   test that books A, then B, then A and asserts the fake TMS ends on A with three writes.
5. **No LLM key exists on this machine yet.** The system runs on rules without one; the LLM
   slice and the deployment need an Anthropic API key from you.

## f. Spec coverage
M1 discovery note · M2 TMS client + idempotent writer + poller · M3 state machine + NLU +
templates + reminder · M4 writer + events table · M5 console · M6 PII mask + templates + STOP
guard · hooks: entry point · G1 evals · G2 brand config · bonus: pincode check and native-script
replies come with the core design.

## g. Numbers (assumed where the brief gives none)
| Requirement | Number | Source | Met by |
|---|---|---|---|
| First contact after a failed attempt | under 30 min | brief | poll every 20 s |
| Pilot load | 400 NDR/day, peak 60/hour | 2,000 events span 5 days in the pack | one process |
| TMS budget | 30 requests/min per key documented; 429 seen at request 25 | TMS docs, live probe | sliding window of 20/min |
| Hook reply, normal case | under 10 s (assumed) | graders wait on it | 1 LLM call + at most 3 TMS calls |
| Hook reply, worst case | under 45 s (assumed) | host proxy limits | one deadline per turn |
| Double bookings | 0 | brief | idempotent writer |
| Cost per rescued shipment | under ₹10 | Ritu | estimate below; measured in the eval |

Estimates:
- TMS calls per resolved conversation: pincode check 1 (address only) + pre-write read 1 + write 1
  = 2 to 3, plus 1 read to open a conversation through the eval hook.
- Capacity: polling takes 3/min of the 20, leaving 17/min, so about 5 resolved conversations a
  minute, or 300/hour, against a peak need of 60/hour. **The TMS rate limit is the first bottleneck.**
- At 10 times the load (600 conversations an hour = 10 a minute, at 3 calls each = 30 calls a
  minute) one key is not enough. Fix in order: ask for a higher quota, drop the pre-write read where the last read is
  under a minute old, queue writes with the customer told "confirming".
- LLM cost (estimate, to be replaced by measured tokens): about 600 tokens in and 150 out per
  message at Haiku 5.5 prices ($0.10 and $0.50 per million) = $0.000135 a message; 3 messages a
  conversation = $0.0004, about ₹0.035 at ₹85 to the dollar. At a 50% rescue rate that is about
  ₹0.07 per rescued shipment.
- Storage: 400 conversations a day at about 15 rows each = 6,000 rows a day. SQLite is enough.

## h. Interfaces
| Endpoint | Caller | Request -> response | Errors |
|---|---|---|---|
| `POST /api/eval/conversations` | graders | `{awb, tms_api_key}` -> `{conversation_id, messages:[{text}]}` | 404 hooks off or AWB has no NDR; 401 bad TMS key; 502 TMS down after retries |
| `POST /api/eval/conversations/{id}/messages` | graders | `{text}` -> `{messages:[{text}]}` (empty list when opted out, closed or human has it) | 404 unknown id |
| `POST /api/conversations/{id}/messages` | chat page | `{text}` -> `{messages:[{text}]}` | 404 |
| `GET /api/chat/{id}/messages?after=` | chat page, no token | -> messages only (id, sender, text, created_at), so desk messages and reminders show up | 404 |
| `GET /api/shipments/{awb}/timeline` | console, on open and on Refresh | -> our events merged with the TMS timeline, cached 60 s; our events only for eval conversations | 401, 404 |
| `GET /api/conversations?status&reason&brand&language&q` | console | -> list with last message and status | 401 |
| `GET /api/conversations/{id}?after=` | console | -> detail, messages, open proposal, last write status (no TMS call) | 401, 404 |
| `POST /api/conversations/{id}/takeover` and `/release` | console | -> new status | 401, 409 already closed |
| `POST /api/conversations/{id}/agent-messages` | console | `{text}` -> stored message | 401, 409 not in `human` |
| `GET /api/metrics` | console | -> contacted, resolved, rescued %, median time to resolve, cost | 401 |
| `GET /healthz` | host | -> `{ok}` | |

Console endpoints need a shared token (`CONSOLE_TOKEN`). The eval hooks exist only when `EVAL_HOOKS=1`.
Field-level shapes, error shape and one example each are in `docs/contracts.md`.

## i. Data
- **Source of truth for the shipment** (status, next attempt, address, opted out): the TMS.
- **Source of truth for the conversation** (messages, proposals, what the customer agreed to): our DB.
- **Derived:** metrics (computed from `events` on request), the merged timeline.
- Access patterns: conversation by id (every turn), by ndr_id (de-dupe on poll), list by status and
  filters (console, every few seconds), events by awb (timeline), reminders by due time (sweep),
  opt-out by phone hash and AWB (before any send). All are single-key lookups or small scans, which is
  why one SQLite file with five indexes is enough. Tables are in `docs/design/conversation-engine.md`.

## j. Key flows

Re-attempt through the eval hook (normal case):
```mermaid
sequenceDiagram
  participant G as Grader
  participant A as App
  participant L as LLM
  participant T as TMS
  G->>A: POST /api/eval/conversations {awb, key}
  A->>T: GET /v1/ndr?awb=
  T-->>A: NDR (reason, language, address)
  A-->>G: opening message for that reason
  G->>A: "parso subah theek hai"
  A->>L: masked text
  L-->>A: {intent: reattempt, day_offset: 2, slot: morning, language: hinglish}
  A->>A: validate date (IST, not Sunday), store proposal rev 1
  A-->>G: "Parso subah, sahi hai?"
  G->>A: "Haan sahi hai"
  A->>T: GET /v1/shipments/{awb} (pre-write check)
  A->>A: commit write intent (key includes rev 1)
  A->>T: POST /reattempt + Idempotency-Key
  T-->>A: 200 REATTEMPT_SCHEDULED
  A-->>G: confirmation in Hinglish
```

Failure: the write succeeds but the response is lost:
```mermaid
sequenceDiagram
  participant A as App
  participant T as TMS
  A->>A: commit write intent (status pending, key K)
  A->>T: POST /reattempt, key K
  Note over T: booking applied
  T--xA: 500 or timeout
  A->>T: POST /reattempt, key K (after backoff)
  T-->>A: 200, stored response (no second booking)
  A->>A: mark intent done, add timeline event
  Note over A,T: if every retry fails before the turn deadline
  A->>T: GET /v1/shipments/{awb}
  alt next_attempt matches the proposal
    A->>A: mark done, reply as success
  else does not match or read fails
    A->>A: mark intent unknown, status needs_ops, tell the customer the desk will confirm
  end
```

## k. Reliability
| Dependency | Timeout | Retry | When it is down |
|---|---|---|---|
| TMS reads | 10 s | 5xx, timeout, 429 (Retry-After); jittered backoff; inside the 45 s turn deadline | Opening: hook returns 502. Pre-write: no write, conversation to `needs_ops` |
| TMS writes | 10 s | same, always with the same key; never on 4xx | Verify by read; if still unknown, `needs_ops` and an honest message |
| LLM | 5 s total | none | The rule parser's `unclear` result stands, so the customer is asked again; the log records `parser=rules, reason=llm_error` |
| SQLite | local | none | Request fails with 500; nothing is sent to the TMS before the intent row commits |

Lost on a crash: an in-flight turn. Recovered on start by reading the shipment for every write intent
still marked `pending`; a mismatch becomes `unknown` and goes to ops. A write is never re-sent on recovery. The customer may need to resend one message.

## l. Consistency
- Strong, inside one conversation: a per-conversation lock, a per-shipment lock around the pre-write
  read and the write, and short transactions (message, intent, result) with none held across a network call.
- Eventual, between our DB and the TMS: for the seconds between a write and its confirmation our
  status is `pending`. The console shows that state; it never shows "scheduled" before the TMS says so.
- The desk can see a conversation a few seconds late (console polls every 3 s).

## m. Security and privacy
- Our own secrets live in env only. A TMS key that arrives through the eval hook is stored with its
  conversation, because later messages need it and must survive a restart. It is never logged or
  returned by any endpoint. Stored unencrypted in the pilot (stated limit).
- Phone numbers are stored as a salted hash for opt-out lookup; the raw number stays in the TMS.
- Customer text is data: the model returns a fixed schema, code maps `intent` to an allowed action
  list per brand, and no model text reaches the customer or the TMS.
- Console behind a shared token; no roles in the pilot (stated limit).

## n. Observability
Request id per HTTP call, conversation id on every log line. The four signals that say it is broken:
TMS error rate by code, write intents stuck in `pending` or `unknown`, share of turns answered by
the rule parser, and conversations in `needs_ops` older than 30 minutes.
Week-1 rollout metrics: contact rate, reply rate, rescued %, re-attempt success, median time to
resolve, wrong-write rate (desk corrections per write), and RTO rate against the 31% baseline.

## Changes made while building (2026-12-25)
Each one came from a test, a live probe or a review, and departs from the approved text above.
1. **Rate limiter is a token bucket, not a sliding window**: a burst of 5, then one call every
   3.5 s, at most 22 in any minute. A strict 20-per-minute window made the 21st call wait a full
   minute, longer than a turn may take. (`app/tms/client.py`, `RateLimiter`)
2. **A slot with no day is asked about, not assumed to be tomorrow.** Assuming plus a quick "yes"
   would send the courier on a day the customer never named. (`machine.py`, `_on_reattempt`)
3. **A real stop request wins even next to an insult.** v4 said an insult wins. Legal requires that
   a customer who asks to stop is never messaged again, so "stop messaging me, idiots" opts out.
   "Stop wasting my time" has no stop request in it and still closes politely.
4. **New write outcome `retry`.** If the shipment cannot be read before a write, nothing has been
   sent, so the proposal stays open and the customer is asked to say yes again. Before, this went
   to the desk for good. (`writer.py`, `machine.py` `_on_yes`)
5. **Saying the same decision twice counts as the yes** ("cancel it" ... "yes, cancel it").
6. **An opt-out the TMS did not confirm is retried in the background** with the same key. Locally
   the customer is opted out at once.
7. **An address the customer volunteers is kept from the model too**: a digit next to a locality
   word skips the LLM step. A name the customer types unprompted cannot be masked (known limit).
8. **After "I did not understand", the open question is repeated** as a second message.
9. **Opening language when the record has none**: Tamil for Tamil Nadu cities, English otherwise,
   then whatever the customer writes.
10. **The turn deadline is enforced on the HTTP call itself**, not only between retries.
11. Not done from the design: the shipment's `opted_out` flag is not read from the TMS when a
    conversation starts (it would cost one more rate-limited call per conversation). Opt-outs are
    held in our database, so they do not survive losing that database.

## Change in v4.1 (2026-12-25)
Parser order reversed to a two-step cascade: rules answer first, and the LLM is called only when
the rules are unsure. Before, the LLM read every free-text message and rules were its fallback.
Gains: fewer model calls, lower latency inside the graders' request, and identical behaviour with
or without a key on clear messages. Cost: a confident-but-wrong rule is never corrected by the
model, so the `confident` flag is strict and the eval reports how often each step answered.
Every routing decision is logged with its reason (`rules_confident`, `rules_unsure_llm`,
`address_expected`, `llm_error`).

## Changes in v4 (2026-12-25, after five reviews)
Reviewed by `backend-engineer`, `ml-engineer`, `frontend-engineer`, `judge` and a live TMS probe by `scout`.
1. A requested day that lands on a Sunday or outside the window is counter-proposed (next valid
   day, same slot) inside the confirmation, so a scripted "yes" confirms a real proposal.
2. Opt-out is keyed on phone and shipment; the sandbox reuses one phone number.
3. A lock per shipment covers the pre-write read and the write; if the shipment already matches
   the proposal no POST is sent. This closes double booking across two conversations.
4. Short transactions (message, intent, result). None is held across a network call.
5. A per-conversation draft keeps address parts across a rejected pincode.
6. A stop cue with no insult opts out; an insult closes politely.
7. Rate budget is a sliding window of 20/min per key (a live burst hit 429 at request 25).
8. The TMS timeline is fetched when a conversation is opened and cached 60 s, never polled.
9. One 45 s deadline per turn replaces the 40 s ceiling per call.
10. Day fields widened (weekday, day of month, hour). Language, pincode, address parts, exact STOP
    and bare yes/no are decided in code. Addresses never reach the model.
11. `needs_ops` no longer replies or writes. Takeover replaces any open proposal.
12. Startup recovery reads only; it never re-sends a write.
13. New endpoints for the chat page and the timeline; field shapes in `docs/contracts.md`.
14. Live TMS facts folded in: prepaid becomes `PREPAID_PENDING`; an address without a landmark
    clears it, so the full address is always sent; opt-out blocks later re-attempts with 409.
15. Cut: webhook receiver, numbered migrations, rate-limit priority classes, brand config.
16. Owner track and directory per component; deployment moved to the end of slice 1.

Open questions for the organisers (the design works either way):
- What should the TMS show when the customer asks for a Sunday?
- Can the graders trigger a reminder? Nothing in the two hooks does.

Not verified: host limits for the free tier, and the Haiku 5.5 model id and price (no API key yet).

## Changes in v2 and v3 (2026-12-25)
1. Revision number in the idempotency key (A, B, A no longer collides).
2. Shipment read and re-validation just before every write.
3. Change-of-mind path: `resolved` stays open, capped at 2 changes, with an order guard.
4. PII mask narrowed to digit runs of 5 or more.
5. Reminder due time stored in the database; rate limiter and retry ceiling made per key.
6. Conversation id added to the idempotency key: the eval hook can open a second conversation on
   one shipment, and without it two conversations at revision 1 would share a key.
7. System-design pass: sections g to n added (numbers, interfaces, data, flows, reliability,
   consistency, security, observability) and two low-level designs in `docs/design/`.

## Slices (after approval)
Time: about 1 h used of 4 h on requirements, data and design. 180 min left; the slices below total 175.
1. Backend. Walking skeleton: TMS client, writer, rule parser for one English re-attempt, state
   machine, eval hooks, with the lost-response, A-B-A and two-conversation tests. Then deploy it. 60 min
2. ML + backend. All outcomes and four languages on rules, address draft, Sunday counter-proposal,
   stop and abuse rules; replay harness over the 300 under a frozen clock for all 7 weekdays;
   baseline score. 40 min
3. ML. LLM parser as the second step behind the same schema, called only when rules are unsure; compare with the baseline on generated variants; one
   ITERATE round. Needs an Anthropic API key. 25 min
4. Frontend, in parallel with slice 3 once `docs/contracts.md` endpoints exist. Console in this
   order: list + status filter, chat view + timeline, takeover and send, metrics strip. Then the
   chat page. 30 min of my time, built by `frontend-engineer`.
5. Wrap: discovery note, README, `.env.example`, final deploy, `judge` review, checklist. 20 min

If time runs short the order of cuts is: desk hand-back, extra console filters, the chat page's
polish, then generated eval variants. The LLM parser is not cut before these.
