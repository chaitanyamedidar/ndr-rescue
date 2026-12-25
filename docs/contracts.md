# Contracts between tracks

Backend owns every endpoint here. Frontend builds against these shapes; ML is called only through
the two Python interfaces at the end. A change is proposed to the lead, who updates this file.

## Rules for every endpoint
- JSON in and out. Times are ISO 8601 UTC. Durations are seconds.
- One error shape: `{"error": {"code": "NOT_FOUND", "message": "...", "status": "<conversation status, when relevant>"}}`.
- Console endpoints need the header `X-Console-Token`. Never put the token in a query string.
- No endpoint returns a phone number or a TMS key. The stored address appears only in conversation
  detail. Chat messages are returned as sent, so an address the customer typed, and our read-back of
  it, appear in that conversation's messages. Conversation ids are random and unguessable.

## Statuses
`awaiting_reply`, `awaiting_confirm`, `resolved`, `needs_ops`, `human`, `closed`, `opted_out`.
Write status: `pending`, `done`, `rejected`, `unknown`.

## Eval hooks (exact, graded; only when `EVAL_HOOKS=1`)
`POST /api/eval/conversations`
```json
{"awb": "DLV8779100000", "tms_api_key": "<key>"}
```
```json
{"conversation_id": "c_9f2a", "messages": [{"text": "Hi, we could not deliver your order today..."}]}
```
Errors: 404 `NO_NDR`, 401 `TMS_UNAUTHORIZED`, 502 `TMS_UNAVAILABLE`.

`POST /api/eval/conversations/{id}/messages`
```json
{"text": "parso subah theek hai"}
```
```json
{"messages": [{"text": "Parso Sunday hai, us din delivery nahi hoti. Monday subah, sahi hai?"}]}
```
Returns only after any TMS write has finished. `messages` is `[]` when the conversation is opted
out, closed, with a human or waiting for ops. Error: 404 `NOT_FOUND`.

## Customer chat page (no token)
`POST /api/conversations/{id}/messages` : same request and response as the eval message hook.

`GET /api/chat/{id}/messages?after=<message id>`
```json
{"messages": [{"id": 12, "sender": "agent", "text": "...", "created_at": "2026-12-25T06:10:00Z"}],
 "status": "awaiting_confirm"}
```
`sender` is `customer`, `agent` or `human`. This is how desk messages and reminders reach the page.

## Console (token)
`GET /api/conversations?status=&reason=&language=&awb=`
```json
{"items": [{
   "id": "c_9f2a", "awb": "DLV8779100000", "brand": "Wakefit",
   "reason_code": "CUSTOMER_NOT_REACHABLE", "language": "hinglish",
   "status": "needs_ops", "attention_reason": "write_unknown",
   "last_write": {"status": "unknown", "action": "reattempt"},
   "last_message": {"sender": "customer", "text": "Haan sahi hai", "created_at": "..."},
   "updated_at": "...", "source": "poll", "taken_over_at": null}],
 "total": 1, "needs_ops_count": 1, "server_time": "..."}
```
Sorted with `needs_ops` first, then newest. `attention_reason` is one of `write_unknown`,
`precheck_failed`, `retries_exhausted`, `too_many_changes`, `reminder_unanswered`, or null.
`source` is `poll` or `eval`.

`GET /api/conversations/{id}?after=<message id>` : the row above plus
```json
{"customer_name": "Asha Rao",
 "address": {"line1": "12, Test Street", "landmark": null, "city": "Mumbai", "pincode": "400013"},
 "open_proposal": {"action": "reattempt", "payload": {"date": "2026-12-28", "slot": "morning"}, "revision": 2},
 "next_attempt": null,
 "messages": [{"id": 12, "sender": "agent", "text": "...", "created_at": "..."}]}
```
Makes no TMS call, so it is safe to poll every 3 s.

`GET /api/shipments/{awb}/timeline`
```json
{"items": [{"id": "e_41", "at": "...", "source": "ours", "type": "proposal_confirmed",
            "summary": "Customer confirmed re-attempt 2026-12-28 morning",
            "write_status": null, "revision": 2},
           {"id": "t_3", "at": "...", "source": "tms", "type": "REATTEMPT_SCHEDULED",
            "summary": "2026-12-28 morning", "write_status": null, "revision": null}],
 "tms_fetched_at": "..."}
```
Called when a conversation is opened and on Refresh. TMS part cached 60 s. For `source: eval`
conversations only our events are returned, so the graders' key is not spent.

`POST /api/conversations/{id}/takeover` -> `{"status": "human", "taken_over_at": "..."}`.
Idempotent. Allowed from every status except `opted_out` (409 `OPTED_OUT`). May take a few seconds
while a turn finishes; the button shows "taking over" meanwhile.

`POST /api/conversations/{id}/release` -> `{"status": "awaiting_reply"}`. 409 `NOT_HUMAN` otherwise.

`POST /api/conversations/{id}/agent-messages` `{"text": "..."}` -> `{"message": {...}, "status": "human"}`.
409 `NOT_HUMAN` if not taken over, 409 `OPTED_OUT` if the customer said STOP.

`GET /api/metrics?include_eval=false`
```json
{"since": "...", "n": 120, "contacted": 120, "replied": 84, "resolved": 71, "rescued": 52,
 "rescued_pct": 43.3, "median_resolve_seconds": 310, "needs_ops_open": 6, "pending_writes": 0,
 "cost_inr_per_rescue": 0.07}
```
- contacted: conversations with an opening message sent.
- resolved: ended with a confirmed TMS write, including a confirmed RTO.
- rescued: resolved with a re-attempt, address update or prepaid switch. RTO is not a rescue.
- rescued_pct: rescued / contacted. "Rescued" means scheduled in the TMS, not delivered.
- median_resolve_seconds: from the opening message to the confirmed write.
The numbers in this example are made up to show the shape.

`GET /healthz` -> `{"ok": true}` (no token).

## What the console must show
First load, empty filter result, "connection lost, last updated hh:mm", a token prompt on 401, and
banners for `human`, `opted_out`, a `pending` write and an `unknown` write. Polling must not
re-render the message box while the desk is typing. All text is rendered as text, never as HTML.

## Python interfaces between backend and ML
```python
class Parser(Protocol):
    async def parse(self, masked_text: str, context: ParseContext) -> ParsedTurn

def detect_language(text: str, current: str | None) -> str          # en, hinglish, hi, ta
def render(template_id: str, language: str, **slots: str) -> str
def mask(text: str, known: KnownPii) -> tuple[str, dict[str, str]]  # masked text, token map
```
`ParsedTurn` and `ParseContext` are defined in `docs/design/conversation-engine.md` section 2.
Template ids the machine uses: `open_<reason_code>`, `confirm_reattempt`, `counter_sunday`,
`confirm_address`, `confirm_prepaid`, `confirm_rto`, `ask_slot`, `ask_address`, `ask_pincode`,
`ask_landmark`, `done_reattempt`, `done_address`, `done_prepaid`, `done_rto`, `optout_confirm`,
`close_polite`, `no_promise`, `steer_back`, `clarify`, `handoff_ops`, `reminder`.
Each exists in all four languages.
