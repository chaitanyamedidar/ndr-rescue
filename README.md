# Dellivery NDR rescue agent

When a cash-on-delivery parcel fails to deliver, this service messages the customer on a
WhatsApp-style web chat in their language (English, Hinglish, Hindi or Tamil), works out what
they want, confirms it back, and writes the result to Dellivery's transport system (TMS). An ops
console shows every conversation, lets the desk take one over, and reports the metrics.

Built for the India AI Open, Round 2 (FDE build). Discovery note: [docs/discovery.md](docs/discovery.md).
Architecture: [ARCHITECTURE.md](ARCHITECTURE.md) (diagram, data model, trade-offs). Full design: [docs/blueprint.md](docs/blueprint.md).

## What it does
- Polls the TMS for failed deliveries (NDRs) and opens a chat for each, with an opening message
  chosen by the failure reason.
- Understands the reply with rules first, and asks an LLM (Claude Haiku 5.5) only when the rules
  are unsure. Neither can trigger a write: the state machine validates the request, reads it back
  to the customer and waits for a yes.
- Collects one of: a new delivery slot, a corrected address (house, landmark, pincode checked with
  the TMS), a switch to prepaid, or a confirmed return.
- Writes to the TMS exactly once per decision, even when the TMS loses the response.
- Sends one reminder on silence and then hands the chat to the desk. Closes politely on abuse.
  STOP opts the customer out and nothing more is sent.
- Never writes customer text with a model: replies are fixed templates in four languages, so the
  agent cannot promise a refund, discount or free delivery.

## Run it
Needs Python 3.13.

Windows (PowerShell or cmd):
```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env
```

Git Bash, macOS or Linux (on macOS and Linux the interpreter is `.venv/bin/python`):
```
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
cp .env.example .env
```

Then fill in `.env`. The commands below are written for Windows; in Git Bash use
`.venv/Scripts/python`, on macOS and Linux `.venv/bin/python`.

Create a TMS sandbox key and put it in `.env` as `TMS_API_KEY`:

```
curl -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants -H "Content-Type: application/json" -d "{\"name\":\"my-tenant\"}"
```

`ANTHROPIC_API_KEY` is optional. Without it the agent runs on the rule parser alone.

Start the server (one worker on purpose, see Known limits):

```
.venv\Scripts\python -m uvicorn app.api.main:app_factory --factory --port 8000 --workers 1
```

- Ops console: http://localhost:8000/console (token: `CONSOLE_TOKEN` from `.env`)
- Customer chat for one conversation: http://localhost:8000/chat/<conversation_id> (linked from the console)
- Set `POLL_ENABLED=1` to pull open NDRs from the sandbox, a few per cycle (`POLL_MAX_NEW`).

Docker: `docker build -t ndr-rescue . && docker run -p 8000:8000 --env-file .env ndr-rescue`.
`render.yaml` is a Render blueprint for the same image.

## Test hooks (enabled with `EVAL_HOOKS=1`)
```
POST /api/eval/conversations                 {"awb": "...", "tms_api_key": "..."}
  -> {"conversation_id": "...", "messages": [{"text": "..."}]}
POST /api/eval/conversations/{id}/messages   {"text": "..."}
  -> {"messages": [{"text": "..."}]}
```
The second call returns only after any TMS write has finished. `messages` is empty when the
customer has opted out, the chat is closed, or a human has it. All endpoints and fields are in
[docs/contracts.md](docs/contracts.md).

Example, run against the live sandbox:
```
customer: Main ghar pe nahi tha, kal shaam theek hai
agent:    Confirm karne ke liye: hum kal (Sat 26 Dec), shaam ko dobara delivery ki koshish karenge.
          Kya yeh sahi hai? HAAN ya NAHI mein jawab dein.
customer: Haan sahi hai
agent:    Ho gaya. Aapki delivery kal (Sat 26 Dec), shaam ke liye schedule ho gayi hai. ...
TMS:      status REATTEMPT_SCHEDULED, next_attempt 2026-12-26 evening, one timeline row
```

## Tests and evals
```
.venv\Scripts\python -m pytest -q
```
867 tests, offline, about 5 seconds. Two of them replay the organisers' sample file and are skipped
when `pack/` is not present (865 passed, 2 skipped on a fresh clone). They use an in-memory TMS that reproduces what the real
sandbox was measured to do (same key replays, different key books twice, lost responses, 429 with
Retry-After, Sunday and pincode rejections).

Eval harness (replays whole conversations through the real engine and scores the TMS state):
```
.venv\Scripts\python -X utf8 -m evals.replay --samples evals/variants2.jsonl --weekdays 0
.venv\Scripts\python -X utf8 -m evals.replay --samples evals/variants2.jsonl --weekdays 0 --parser cascade
.venv\Scripts\python -X utf8 -m evals.replay --weekdays all
```
The first is 100 unseen phrasings on rules only (free, expect `"correct": 82`). The second adds the
LLM step (needs `ANTHROPIC_API_KEY`, costs about ₹0.70). The third replays the organisers' 300
samples on every weekday and needs `pack/sample_conversations.jsonl`, which is not in this repo.

| Set | n | Rules only | Rules + LLM |
|---|---|---|---|
| Organisers' samples, every weekday | 2,100 | 100% | not run (Friday only: 300 of 300) |
| Unseen phrasings, first batch, before any fix | 100 | 77% | 91% |
| Unseen phrasings, second batch, before anyone read its failures | 100 | 75% | 91% |
| Second batch, final code (after fixes made with its failures in view) | 100 | 82% | 96% |

The number to trust for new customers is **about 91%** (±6 points at n = 100). The samples score
100% because they are templated and the rules were written from them. Full log and caveats:
[evals/ITERATIONS.md](evals/ITERATIONS.md).

Cost per rescued shipment, from measured token counts on the second batch: about ₹0.011
(₹0.67 for 46 LLM calls, 61 rescued). The per-token price is taken from Anthropic's published
rates for Claude Haiku 5.5 and was not checked against an invoice. The LLM call takes 0.7 to 0.9 s.

The two 91% rows were measured before the fixes that followed them, and their result files were
overwritten by later runs; the files in `evals/results/` are from the final code.

## How the hard parts work
- **No double booking.** Each confirmed decision gets a deterministic idempotency key (hash of
  conversation, shipment, action, payload and a revision counter). The write intent is saved
  before the call, every retry reuses the key, and if no response arrives the shipment is read to
  see whether the write landed. A lock per shipment plus a read before each write stops two
  conversations booking the same thing. See `app/tms/writer.py` and `tests/test_tms.py`.
- **TMS limits.** One token bucket per API key (burst of 5, then one call every 3.5 s, at most 22
  a minute), retries with backoff for 5xx, timeouts and 429, never for 4xx, all inside one
  45-second deadline per customer message. See `app/tms/client.py`.
- **Dates.** Computed in code in India time: today to 3 days ahead, never Sunday. If the customer
  asks for a Sunday the agent says so and proposes the next working day; the yes confirms that.
- **Privacy.** Addresses are parsed by rules only and never sent to the model. Phone numbers,
  pincodes and the stored name and address are masked before any model call. Logs hold ids and
  metadata only (`logs/app.jsonl`, one JSON line per step with a request id).
- **Proof.** Every customer message, proposal, confirmation and TMS write is on an append-only
  timeline per shipment, shown in the console next to the TMS's own timeline.

## Test logins
There are no user accounts. The only credential is the ops console token, sent as `X-Console-Token`.

| Where | Console URL | Token |
|---|---|---|
| Local | http://localhost:8000/console | the `CONSOLE_TOKEN` you set in `.env` (`.env.example` ships `change-me`) |
| Live demo | `<live-url>/console` | `ndr-demo-2026` (demo only: the TMS sandbox holds test data, no real customers) |

The customer chat page (`/chat/<conversation_id>`) and the two eval hooks need no login. The eval
hooks take the TMS key in the request body.

## Feature status
| Feature | Status |
|---|---|
| Discovery note | Done: [docs/discovery.md](docs/discovery.md) |
| Chat agent in English, Hinglish, Hindi, Tamil | Done. Hindi and Tamil wording not reviewed by a native speaker |
| Re-attempt slot (today to +3 days, never Sunday) | Done |
| Address fix with pincode check and landmark | Done |
| Switch to prepaid | Done |
| Confirmed return (RTO) | Done |
| Confirm before any write | Done |
| Idempotent TMS writes, safe when a response is lost | Done, tested against the fake TMS and the live sandbox |
| Reminder on silence, then hand to ops | Done (one reminder) |
| STOP opt-out | Done. Worded opt-outs depend on the LLM |
| No promises (discount, refund, delivery time) | Done: replies are templates only |
| PII masked in LLM prompts and logs; phone stored only as a salted hash | Done. The console shows name and address to the desk, behind the token |
| Ops console: list, filters, chat view, takeover, timeline, metrics | Done |
| Eval hooks with the exact required paths and shapes | Done, behind `EVAL_HOOKS=1` |
| Tests and replay evals | Done: 868 tests; results in [evals/ITERATIONS.md](evals/ITERATIONS.md) |
| Deployment | Render blueprint and Dockerfile included; the image was not built locally |
| Real WhatsApp, voice calls, per-brand config, webhook receiver, console roles | Not built |

## AI usage log
This project was built with an AI coding assistant (Claude Code), working as a pair programmer
under my direction and review.

| Stage | What AI did | What I did |
|---|---|---|
| Requirements and discovery | Read the brief and pilot data, drafted the requirements and discovery note | Set the scope and time budget, questioned the problem framing (NDR against RTO cost) |
| Design | Drafted the blueprint and low-level designs; ran independent design reviews | Asked for the human-in-the-loop, trap handling and technique review; chose rules-first over LLM-first; approved the blueprint |
| Code | Wrote the TMS client, writer, engine, parsers, templates, API, UI and tests | Directed the slices; reviewing the code and the decisions listed in [docs/progress.md](docs/progress.md) |
| Evaluation | Built the replay harness, wrote the variant sets, ran the iteration rounds | Reviewing the keep-or-revert calls in [evals/ITERATIONS.md](evals/ITERATIONS.md) |
| Docs and demo | Drafted this README, ARCHITECTURE.md and the demo recording | Editing and sign-off |

At run time the only AI in the product is Claude Haiku 5.5, used as a fallback intent parser. It
never writes customer text and cannot trigger a TMS write.

## Known limits
- **About 91% on unseen phrasings**, not 100%. What the agent cannot read is asked again and then
  handed to the desk; nothing is written without a confirmed proposal.
- **Opt-out in words needs the LLM.** A bare STOP always works. On rules alone only 2 of 6 worded
  opt-outs in the second batch were caught ("please don't text me any more" style); with the LLM,
  6 of 6. If the model is down, a worded opt-out can get a "sorry, I did not understand" reply
  before the customer writes STOP.
- **A part of the day with no day** ("evening is fine") is asked about, not assumed to be tomorrow,
  so a scripted "yes" after it books nothing. A clock time maps to a slot: before 12 morning,
  before 17 afternoon, otherwise evening.
- **Concurrency on one TMS key.** Six conversations at once on one key all completed against the
  live sandbox, but the last replies took 28 to 39 seconds because of the rate limit. Beyond that
  the customer is asked to confirm again. More throughput needs a higher TMS quota.
- **One process.** Locks are in memory, so the server must run with a single worker.
- **SQLite on local disk.** On a host with an ephemeral disk (the free plan in `render.yaml` has
  none), conversations and opt-outs are lost on restart or redeploy, and a sleeping free instance
  makes the first request slow. Mount a persistent disk at `/data` or move to Postgres.
- **Default console token and phone salt** apply if the env vars are not set. Set both in production.
- **Opt-out is stored by us**, keyed on phone and shipment. The TMS is told too and the call is
  retried until it lands, but we do not re-read the TMS flag when a conversation starts.
- **"Rescued" means scheduled in the TMS**, not delivered. Delivery outcomes are not tracked.
- **Hindi and Tamil wording** was written without a native reviewer and needs one.
- **Sunday requests**: we propose the next working day. The organisers have not said what they expect.
- **A name the customer types** unprompted cannot be masked before the model call.
- **Not built:** real WhatsApp, voice calls, per-brand configuration, webhook receiver, console
  logins and roles. The Docker image was not built on this machine (Docker was not running).
- The grader's TMS key is stored unencrypted with its conversation, because later messages need it.

## Layout
```
app/api/main.py           HTTP: eval hooks, chat API, console API, pages
app/engine/machine.py     conversation state machine
app/engine/parser_rules.py, parser_llm.py, language.py, mask.py, templates.py, validate.py
app/tms/client.py         TMS HTTP client (rate limit, retries, typed errors)
app/tms/writer.py         idempotent writes
app/store.py              SQLite storage and metrics
app/poller.py             NDR polling
web/                      ops console and chat page (plain HTML and JS)
tests/                    unit and flow tests, fake TMS
evals/                    replay harness, variant sets, results, iteration log
ARCHITECTURE.md           diagram, data model, trade-offs
docs/                     discovery note, requirements, blueprint, contracts, low-level designs
```
