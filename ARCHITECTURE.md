# Architecture

One Python process (FastAPI, one worker) with a SQLite file. It reads failed deliveries (NDRs) from
the TMS, talks to the customer over a web chat, and writes the agreed fix back to the TMS exactly
once. The full design, with the numbers behind each choice, is in
[docs/blueprint.md](docs/blueprint.md); the write path and the conversation engine each have a
one-page design in [docs/design/](docs/design/).

## Diagram

```mermaid
flowchart TD
  TMS[("TMS")] -->|"poll open NDRs"| POLL["Poller"]
  HOOK["Eval hook: start conversation"] --> START
  POLL --> START["Start conversation: opening message from a template"]
  START --> DB[("SQLite")]
  CUST["Customer: web chat or eval hook"] -->|"message"| GUARD{"STOP, opted out, human has it, or closed?"}
  GUARD -->|"STOP"| OPT["Opt-out saved, sent to TMS, one confirmation"]
  GUARD -->|"human or closed"| SILENT["Store only, no reply"]
  GUARD -->|"agent"| RULES{"Rule parser: sure of the meaning?"}
  RULES -->|"sure"| FSM{"State machine in code"}
  RULES -->|"unsure, no address involved"| LLM["Mask PII, then Claude Haiku returns a typed intent"]
  LLM --> FSM
  LLM -->|"error or timeout"| ASKAGAIN["Treated as unclear: ask again, then ops"]
  FSM --> VALID{"Validate: date window, Sunday, slot cutoff, pincode"}
  VALID -->|"missing part or bad pincode"| ASK["Ask for that part only, keep the draft"]
  VALID -->|"Sunday or outside window"| COUNTER["Counter-propose the next valid day"]
  VALID -->|"ok"| CONFIRM["Read the proposal back, store it with a revision number"]
  COUNTER --> CONFIRM
  CONFIRM -->|"customer says yes"| PRE{"Lock the shipment and read it from the TMS"}
  PRE -->|"already matches"| DONE
  PRE -->|"RTO or opted out"| OPS["Hand to ops with the reason"]
  PRE -->|"ok"| WRITE["Save write intent, then POST with an idempotency key"]
  WRITE -->|"5xx, timeout or lost response"| VERIFY["Retry with the same key, then read the shipment back"]
  VERIFY --> DONE
  WRITE --> DONE["Confirm to the customer, add a timeline event"]
  TIMER["Reminder sweep"] -->|"no reply"| REM["One reminder, then needs_ops"]
  DB --> CONSOLE["Ops console: list, filters, chat view, takeover, timeline, metrics"]
```

## Components

| Part | Where | Job |
|---|---|---|
| TMS client | `app/tms/client.py` | Rate limit (token bucket per key), bounded retries, `Retry-After`, one 45 s deadline per turn |
| Writer | `app/tms/writer.py` | Idempotency key, write intent, verify by read, reconcile on startup |
| Engine | `app/engine/machine.py` | The state machine: propose, confirm, write, hand over |
| Rule parser | `app/engine/parser_rules.py` | Intent, day, slot and address in English, Hinglish, Hindi, Tamil |
| LLM parser | `app/engine/parser_llm.py` | Fallback when the rules are unsure; returns a typed intent only |
| Templates | `app/engine/templates.py` | Every customer-facing sentence, in four languages |
| Store | `app/store.py` | SQLite tables and metrics |
| API | `app/api/main.py` | Eval hooks, chat API, console API, static pages |
| Poller | `app/poller.py` | Opens a conversation for each new open NDR |
| UI | `web/` | Ops console and customer chat page, plain HTML and JS |

## Data model

SQLite, one file. The TMS stays the source of truth for the shipment; our tables hold the
conversation and the record of what we tried to write.

| Table | Key | Holds |
|---|---|---|
| `conversations` | `id` | One per NDR: AWB, status, language, current draft, revision, retry counters, reminder time, who owns it (bot or desk) |
| `messages` | `id` → conversation | Every message, with sender and the template id used |
| `proposals` | `id` → conversation | Each thing read back to the customer, with its revision and whether it was accepted |
| `write_intents` | `idem_key` UNIQUE | Each TMS write: action, payload, status (`pending`, `done`, `rejected`, `unknown`), attempts |
| `events` | `id`, indexed by AWB | The per-shipment timeline shown in the console |
| `optouts` | (`phone_hash`, `awb`) | Opt-outs. The phone is stored only as a salted hash |
| `llm_calls` | `id` | Tokens, cost and latency of each LLM call, for the cost-per-rescue metric |

Conversation status moves through: `awaiting_reply` → `awaiting_confirmation` → `resolved`, with
`needs_ops`, `human`, `opted_out` and `closed` as the side exits.

## Trade-offs

- **Fixed state machine, not an LLM agent loop.** The steps are known, and the scored risks
  (double booking, false promises, a wrong write) are all risks of giving a model control. Cost:
  replies are less natural, and a phrasing nobody planned for ends in a clarifying question.
- **Rules first, LLM only when unsure.** Most messages cost nothing and answer instantly. Cost:
  rules written from the sample data fit it too well (100% on the samples, 75% alone on unseen
  phrasings); the LLM lifts that to 91%.
- **Templates only.** The model can never promise a discount or repeat personal data. Cost: 26
  templates in four languages to maintain, and the Hindi and Tamil ones have not been read by a
  native speaker.
- **Never double-book over always finishing the write.** When a write's result cannot be
  established even by reading the shipment back, the conversation goes to ops as `unknown` rather
  than trying a second booking.
- **SQLite and one worker.** Enough for a pilot and nothing to operate. Cost: no horizontal
  scaling, and on a host without a disk the data is lost on restart. Production would use Postgres.
- **Polling, not the webhook.** The TMS webhook drops events. Cost: a new NDR is seen up to one
  poll interval late, and polling spends part of the rate limit.
- **Staying under the rate limit over speed.** About 17 TMS calls a minute per key, so more than
  about six conversations at once on one key queue up; replies then take up to 45 s.
- **No circuit breaker.** A TMS outage is handled by bounded retries and the turn deadline; the
  customer is asked to try again and the desk is flagged. A breaker would be the next step at
  higher volume.
