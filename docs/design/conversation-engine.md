# Low-level design: conversation engine

Owner: ML/AI for the parser and templates, backend for the state machine and storage.
Files: `app/engine/machine.py`, `app/engine/parser_rules.py`, `app/engine/parser_llm.py`,
`app/engine/templates.py`, `app/engine/validate.py`, `app/engine/mask.py`, `app/store.py`.

## 1. Responsibility
Turn one customer message into at most one reply and at most one TMS write, following fixed rules.
It must never write to the TMS without a stored proposal and a customer yes to that proposal, and
it must never send text the model wrote.

## 2. Entities
| Entity | Fields |
|---|---|
| `Conversation` | id, ndr_id, awb, brand, reason_code, language, status, pending_proposal_id, revision, retries, changes, draft (JSON: line1, landmark, pincode, date, slot), last_question, attention_reason, source (`poll` or `eval`), reminder_due_at, reminder_sent, phone_hash, tms_key, created_at, resolved_at |
| `Message` | id, conversation_id, sender (`customer`, `agent`, `human`), text, template_id, created_at |
| `Proposal` | id, conversation_id, revision, action, payload, status (`open`, `confirmed`, `replaced`, `rejected`), created_at |
| `Event` | id, awb, conversation_id, type, detail (JSON), request_id, created_at (append-only) |
| `OptOut` | (phone_hash, awb) PK, created_at |
| `ParsedTurn` | intent, day_offset, weekday, day_of_month, hour, slot, line1, landmark, pincode, confident, parser (`llm` or `rules`), route_reason, prompt_version. Language, pincode, address parts and yes/no are filled by code; `confirm` and `deny` intents are the only yes/no signal |

`intent` is one of `reattempt`, `address_update`, `prepaid`, `rto`, `stop`, `abuse`, `off_topic`,
`discount_ask`, `confirm`, `deny`, `unclear`.

## 3. Interfaces
```python
async def start(ndr: Ndr, tms: TmsPort) -> Turn            # opening message by reason code
async def handle(conversation_id: str, text: str) -> Turn  # one customer message
async def takeover(conversation_id: str) -> None           # desk takes it
async def release(conversation_id: str) -> None            # desk hands it back
async def sweep_reminders(now: datetime) -> int            # background task

class Parser(Protocol):
    async def parse(self, masked_text: str, context: ParseContext) -> ParsedTurn

def render(template_id: str, language: str, **slots) -> str
def validate(proposal: Proposal, today_ist: date) -> Ok | Problem
```
`Turn` is `{messages: list[str], status: str}`. `ParseContext` carries the reason code, the
conversation status and the open proposal's action, never any PII.

## 4. Structure
`api -> machine -> (mask -> parser) , validate , templates , Writer , store`.
The machine depends on the `Parser` and `TmsPort` protocols. The rule parser runs first on every message and returns a `confident` flag (exactly one intent
matched and its required fields are present). The LLM parser is called only when that flag is false,
and never for a message that may hold an address. If the LLM fails, the turn stays `unclear`.

## 5. State
```mermaid
stateDiagram-v2
  [*] --> awaiting_reply: opening message sent
  awaiting_reply --> awaiting_confirm: valid proposal (slot, address, prepaid, RTO)
  awaiting_reply --> awaiting_reply: unclear, off-topic, discount ask, bad pincode or date (retries + 1)
  awaiting_confirm --> resolved: yes, pre-write check ok, write done
  awaiting_confirm --> awaiting_confirm: new details replace the open proposal
  awaiting_confirm --> awaiting_reply: no, or TMS rejected the write
  resolved --> awaiting_confirm: changed mind, valid new proposal (changes + 1)
  awaiting_reply --> needs_ops: retries over 2, reminder unanswered, write unknown, pre-write check failed
  awaiting_confirm --> needs_ops: same triggers, or changes over 2
  awaiting_reply --> closed: abuse
  awaiting_confirm --> closed: abuse
  awaiting_reply --> opted_out: STOP
  awaiting_confirm --> opted_out: STOP
  resolved --> opted_out: STOP
  needs_ops --> human: desk takes over
  awaiting_reply --> human: desk takes over
  awaiting_confirm --> human: desk takes over
  resolved --> human: desk takes over
  human --> awaiting_reply: desk releases
```
Illegal: any transition out of `opted_out`; a write from any state except `awaiting_confirm`;
an agent reply or a write while in `human`, `closed`, `opted_out` or `needs_ops`.
Takeover marks any open proposal `replaced`, so a yes after hand-back cannot write it. STOP is honoured in every state,
including `human` and `closed`.

## 6. Storage
SQLite, tables as in section 2. Indexes: `conversations(ndr_id)` (the poller skips an NDR that already has a
conversation; the eval hook always opens a new one, so the index is not unique),
`conversations(status, created_at)` (console list), `conversations(reminder_due_at)` (sweep),
`messages(conversation_id, id)`, `events(awb, id)`. Tables are created with `CREATE TABLE IF NOT EXISTS` at startup
(numbered migrations were cut in v4).

## 7. Key algorithm: one turn
```
handle(conversation_id, text):
  take the conversation lock (no DB transaction is held across a network call)
  store the customer message + event; COMMIT
  language = detect in code: any Tamil or Devanagari letter decides; Latin text splits on a
             romanised-Hindi word list; "ok", "yes", "STOP" and bare digits never change it
  if stop cue and no insult (exact STOP, "stop bhejna band karo", parsed intent stop):
        save local opt-out (phone_hash, awb); COMMIT; TMS opt-out; one confirmation; opted_out
  if status in (opted_out, closed, human, needs_ops)   -> no reply
  pincode and address parts = rules on the raw text (pincode pattern allows "560 038")
  parsed = rules.parse(text, context)                  # always first; sets parsed.confident
  if not parsed.confident and no address is expected and no pincode is present:
        parsed = llm.parse(mask(text), context) or parsed   # 5 s deadline; on failure keep `unclear`
  log the routing decision and its reason
  if status == awaiting_confirm and yes and no new details:
        validate again; take the AWB lock
        result = Writer.execute(intent)                # pre-write read; no POST if it already matches
        done -> resolved, confirmation; rejected -> ask again
        unknown or refused -> needs_ops with attention_reason, honest message
  elif parsed carries an action:
        merge into the draft (a corrected pincode keeps line1 and landmark; a lone landmark is kept)
        resolve the day in code from day_offset, weekday or day_of_month
        Sunday, passed slot or outside the window -> counter-propose the next valid day, same slot
        missing part or bad pincode -> ask for that part only, retries + 1
        complete -> store proposal (revision + 1), confirm-back template, awaiting_confirm
  elif insult        -> polite close with the ops contact
  elif discount_ask  -> no-promise template offering a re-attempt or a return
  elif off_topic     -> steer-back template that repeats last_question
  else               -> clarify template that repeats last_question, retries + 1
  re-check status (a takeover may have landed); store reply, status and events; COMMIT
```
Date resolution is done in code. "kal" always means tomorrow. A Sunday is never shifted silently:
the agent says Sunday is not possible and proposes the next valid day with the same slot, and the
write happens only after the customer's yes to that proposal. Cost per turn: one LLM call,
0 to 3 TMS calls.

Parser details: Claude Haiku 5.5 through the Anthropic SDK with a pydantic schema as structured
output, low effort, a versioned system prompt, an instruction to return `unclear` on thin evidence.
One 5 s deadline, no retries; refusal, truncation or schema failure returns the rule parser's result.
The prompt never contains a phone, a pincode, the stored address, or any message sent while an
address is expected. `ParseContext` carries `last_question` so a bare "haan" or "nahi" has a meaning.

## 8. Concurrency
| Can happen at once | Threatens | Protected by |
|---|---|---|
| Two messages on one conversation | two proposals, two writes | `asyncio.Lock` per conversation; short transactions |
| Two conversations on one shipment | two bookings with different keys | `asyncio.Lock` per AWB around the pre-write read and the write; no POST if the shipment already matches |
| Takeover during a turn | agent replies after the desk took over | status re-check before the reply is stored |
| Reminder sweep and a customer reply | reminder after a reply | sweep takes the same lock and re-reads `reminder_due_at` |
| The poller sees one NDR twice | two conversations | check-then-insert on `ndr_id` inside one transaction |

One process only: uvicorn is pinned to one worker and the app refuses to start otherwise. Two
processes would need the locks in the database; noted as the first change for scale.

## 9. Errors
Caller's fault: unknown conversation id is a 404; an empty message gets the clarify template.
Our fault: an exception in a turn is logged with the request id and the hook returns 500. Rows
already committed (the message, a write intent) stay, so a write the TMS applied can still be reconciled.
Dependency's fault: LLM error falls back to rules; TMS errors follow `tms-writer.md`.

## 10. Extension point
A new outcome (for example "pick up from hub"): one new `intent` value, one validator, one
template per language, one TMS action. The machine's shape does not change.

## 11. Test plan
- Each reason code produces its own opening message in each language.
- The 9 gold outcomes from the samples, one test each, in all four languages.
- Yes without an open proposal writes nothing. "Yes but evening" replaces the proposal.
- A 5-digit pincode is rejected, the correction keeps line1 and landmark, then one address write.
- Saturday plus "tomorrow", and Friday plus "parso": the agent counter-proposes Monday with the same slot; a yes writes Monday.
- The 300 samples replayed under a frozen clock for each of the 7 weekdays.
- "stop bhejna band karo" opts out; a rejected pincode followed by a bare corrected pincode keeps the address.
- STOP in every state calls opt-out once and every later message returns an empty list.
- "stop wasting my time" closes politely and does not opt out.
- Discount ask: the reply contains none of a banned word list (discount, refund, free, छूट, தள்ளுபடி).
- Takeover during a slow parse: no agent reply is stored.
- Two concurrent yes messages: one write.
- Reminder fires once, not after a reply, and survives a restart.
- No log line or LLM prompt in a full run contains a 10-digit or 6-digit number, or any address line from the fixtures.
- A conversation in `needs_ops` gets no agent reply and no write.
