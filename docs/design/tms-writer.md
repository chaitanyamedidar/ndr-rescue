# Low-level design: TMS client and idempotent writer

Owner: backend. Files: `app/tms/client.py`, `app/tms/writer.py`, `app/tms/models.py`.

## 1. Responsibility
Make every TMS call safely, and make sure each confirmed customer decision reaches the TMS exactly
once. It must never generate a new idempotency key for a retry, and never retry a 4xx.

## 2. Entities
| Entity | Fields |
|---|---|
| `Ndr` | ndr_id, awb, brand, reason_code, courier_remark, attempt_no, attempted_at, cod_amount, customer(name, phone, preferred_language), address(line1, city, pincode) |
| `Shipment` | awb, status, next_attempt(date, slot) or None, address, payment_mode, opted_out, timeline[] |
| `Pincode` | pincode, valid, serviceable |
| `WriteIntent` | id, conversation_id, awb, action, payload (canonical JSON), revision, idem_key, status, attempts, last_error, created_at, done_at |

`action` is one of `reattempt`, `address`, `payment_mode`, `rto`, `opt_out`.
`status` is one of `pending`, `done`, `rejected`, `unknown`.

## 3. Interfaces
```python
class TmsClient:                      # one instance per API key
    async def get_ndr(self, awb: str) -> Ndr | None
    async def list_ndrs(self, status: str = "open") -> AsyncIterator[Ndr]   # follows next_page
    async def get_shipment(self, awb: str) -> Shipment
    async def check_pincode(self, pincode: str) -> Pincode
    async def post_write(self, awb: str, action: str, payload: dict, idem_key: str) -> Shipment

class Writer:
    async def execute(self, intent: WriteIntent, tms: TmsClient) -> WriteResult
    async def reconcile_pending(self) -> int        # run at startup
```
Errors raised by the client (all subclasses of `TmsError`):
| Error | From | Retried | Caller does |
|---|---|---|---|
| `TmsUnavailable` | 5xx, timeout, connection error, once the turn deadline is reached | yes, inside the client | verify by read, else hand to ops |
| `TmsRateLimited` | 429 past the ceiling | yes, waits Retry-After | same as unavailable |
| `TmsRejected(code)` | 422 `BAD_DATE`, `SUNDAY`, `BAD_SLOT`, `BAD_PINCODE`, `NOT_SERVICEABLE`, `BAD_MODE`; 409 `OPTED_OUT` | never | ask the customer again |
| `TmsUnauthorized` | 401 | never | fail the request, 401 to the caller |
| `TmsNotFound` | 404 | never | 404 to the caller |

`WriteResult` is `done(shipment)`, `rejected(code)` or `unknown(reason)`.

## 4. Structure
`engine -> Writer -> TmsClient -> httpx`. The engine depends on a `TmsPort` protocol, so tests
pass a `FakeTms` that can apply a write and then fail the response.

## 5. State of a write intent
```mermaid
stateDiagram-v2
  [*] --> pending: committed before any HTTP call
  pending --> done: 200, or read shows the state matches
  pending --> rejected: 422
  pending --> unknown: retries exhausted and read fails or does not match
  unknown --> done: reconcile or ops confirms
  done --> [*]
  rejected --> [*]
```
Illegal: `done -> pending`, and any HTTP call for an intent that is not `pending` or `unknown`.

## 6. Storage
`write_intents(id PK, conversation_id, awb, action, payload, revision, idem_key UNIQUE, status,
attempts, last_error, created_at, done_at)`. Index on `(status)` for reconcile and on
`(conversation_id)`. The UNIQUE constraint on `idem_key` is what stops a duplicate turn from
creating a second intent.

## 7. Key algorithm
```
idem_key = sha256(conversation_id | awb | action | canonical_json(payload) | revision)

execute(intent):                        # the caller holds the lock for this AWB
  shipment = GET /shipments/{awb}        # pre-write read
  opted out or wrong status -> refused
  state already matches the payload -> record the intent as done, send no POST
  insert intent as pending and COMMIT (if the key already exists, load that row and return its result if done)
  loop up to 5 tries, inside the turn deadline (45 s for the whole turn):
      wait for a rate-limit token for this API key
      POST with Idempotency-Key = idem_key
      200 -> done;  422 -> rejected;  401/404 -> raise;  5xx/timeout/429 -> backoff, same key
  retries exhausted:
      shipment = GET /shipments/{awb}
      state matches payload -> done;  otherwise -> unknown
```
`revision` rises by one each time the customer confirms a new decision, so slot A, then B, then A
produces three different keys. `conversation_id` is in the key because the eval hook can open a second
conversation for the same shipment, and its revision counter starts again at 1. Backoff is 0.5 s doubling with jitter, capped by the ceiling.
"State matches" per action: re-attempt compares `next_attempt`; address compares line1, landmark
and pincode; payment mode expects `PREPAID_PENDING` or a set `payment_link`; RTO compares status; opt-out compares `opted_out`.

Rate limit: a sliding window of 20 requests in any 60 s per API key, shared by reads and writes
(a live burst hit 429 at request 25, with Retry-After 21). Pincode results are cached. Every write
carries an Idempotency-Key; the TMS accepts writes without one and would double-book. An address
write always sends line1, landmark, city and pincode, because a missing landmark clears it.

## 8. Concurrency
| Can happen at once | Threatens | Protected by |
|---|---|---|
| Same customer message delivered twice | two intents for one decision | per-conversation lock; UNIQUE `idem_key` |
| Poller and a conversation on one key | going over 30/min | shared bucket per key |
| Desk changes the shipment during a chat | writing over newer state | pre-write read in the engine |
| Crash after the TMS applied the write | our DB says pending | reconcile at startup by read only; a mismatch becomes `unknown` and goes to ops |
| Two conversations on one shipment | two bookings with different keys | lock per AWB; no POST if the shipment already matches |

## 9. Errors
Caller's fault: `TmsRejected` (bad date, unserved pincode) goes back to the customer as a question.
Our fault: a bug or bad payload is logged with the intent id and the conversation goes to ops.
Dependency's fault: `TmsUnavailable`, `TmsRateLimited` are retried, then verified, then ops.

## 10. Extension point
A second carrier system: implement `TmsPort` for it. Nothing in the writer knows about HTTP paths.

## 11. Test plan
- Pagination returns 2,000 unique ids with 500s injected on random pages.
- The limiter never sends more than 20 calls in any 60 s window (fake clock).
- Write applied, response lost: one booking in the fake TMS, intent ends `done`.
- A, then B, then A: three writes, the fake TMS ends on A.
- Two conversations on one shipment, both booking the same slot: one POST; the second records done from the read.
- 422 is not retried: exactly one call.
- All retries fail and the read fails: intent `unknown`, conversation `needs_ops`.
- Two concurrent `execute` calls with the same intent: one HTTP write.
