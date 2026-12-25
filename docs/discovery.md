# Discovery note: NDR rescue pilot at Dellivery

Written from the client brief, the kick-off call, the TMS sandbox docs, and my own profiling of
the 2,000 NDR events, the 300 sample conversations and the live sandbox.

## Who is involved
| Person | What they do today | What they need from this |
|---|---|---|
| Customer | Misses a cash-on-delivery parcel, may get a call hours later | A quick message in their own language and a fix in two or three replies |
| NDR desk agent (Fatima's team, 40 people, Gurugram) | Calls customers from a spreadsheet, reaches about 35% | To see every conversation and step in when the agent is stuck |
| Ops head (Ritu) | Answers to brands about RTO rates | Rescued %, time to resolve, cost per rescued shipment |
| Courier | Gets the next run from the TMS | Correct slot and address, and never the same shipment twice |
| TMS engineer (Karan) | Owns a slow, rate-limited system | A client that retries politely and does not double-write |
| Brand | Pays ₹150 to ₹200 for every return | Fewer returns, and no promises made in its name |

## Today's process
1. A delivery fails. The courier logs an NDR (non-delivery report) with a reason.
2. The parcel waits at the local hub. The desk calls the customer, by hand.
3. They reach about 35%, usually after the courier has already marked the parcel for return.
4. A parcel that is not fixed in time goes back to the seller (RTO, return to origin).

About 18% of COD orders fail the first attempt. The RTO rate on the pilot brands is 31%.

## What the data says
- Five failure reasons. In 2,000 events: customer not reachable 38%, address issue 23%, asked for
  later delivery 14%, refused 13%, no cash ready 12%.
- The record's language is empty for 31% of events and is never "Hinglish", although 29% of the
  sample conversations are Hinglish. Language has to be read from the customer's reply.
- 30% of sample conversations must end with no rescue: silence, abuse, off-topic, a discount
  request or STOP. Doing nothing correctly matters as much as acting correctly.
- The TMS books a second re-attempt if a write is retried with a new idempotency key. I
  reproduced this on the sandbox. It also accepts a re-attempt after a confirmed return, rejects
  Sundays, and answered "too many requests" at the 25th call in a minute, not the 30th.

## Success metrics
Targets from the brief, for four weeks on the pilot brands:

| Metric | Today | Target | How it is measured |
|---|---|---|---|
| RTO rate | 31% | under 24% | TMS: returns / NDRs, pilot brands against the same brands before the pilot |
| Re-attempt success | not known | over 70% | TMS: delivered on the re-attempt we scheduled / re-attempts scheduled |
| Median time to resolve | hours | under 2 hours | Built: opening message to confirmed TMS write. The brief's clock starts at the failed attempt, which adds the time to first contact |
| First contact | hours, 35% reached | within 30 minutes, every NDR | Not computed yet. The data is there (the NDR's attempt time and our "contacted" event); with a 20 s poll it is bounded by the poll interval |
| Cost per rescued shipment | desk salaries | under ₹10 | Measured LLM tokens / rescued shipments |
| Double bookings | has happened | 0 | TMS timeline: two re-attempt rows for one decision |

What this system can and cannot measure: it measures "rescued" as a re-attempt, address fix or
prepaid switch **confirmed in the TMS**. It cannot see whether the parcel was then delivered. The
RTO rate and re-attempt success have to come from the TMS a few days later.

## Scope of the pilot
In scope:
- Poll the TMS for NDRs and open a chat for each, with an opening message chosen by failure reason.
- Understand replies in English, Hinglish, Hindi and Tamil; reply in the same language.
- Collect one of: a new slot, a corrected address (house, landmark, pincode checked with the TMS),
  a switch to prepaid, or a confirmed return. Read it back and write only after the customer's yes.
- Write the outcome to the TMS exactly once, and keep a timeline of every step per shipment.
- One reminder on silence, then the desk. Polite close on abuse. STOP opts out for good.
- A console for the desk: live list, filters, chat view, takeover, metrics.

Not in scope, and why:
- **Real WhatsApp sending.** The pilot channel is a web chat. A WhatsApp Business account needs
  template approval that does not fit five days.
- **Voice calls** to customers who do not reply. Listed as a bonus; left as a next step.
- **Taking payment.** The TMS sends the payment link; we only switch the mode.
- **Per-brand configuration** (tone, allowed actions). Designed, not built. One behaviour for all brands.
- **The webhook.** Karan said it drops events, so polling is the source of truth and no receiver was built.
- **Desk roles and logins.** One shared console token.
- **Delivery outcome tracking.** See the metrics note above.

## Risks
| Risk | Why it matters | What we do about it |
|---|---|---|
| A retried write books the courier twice | Couriers are penalised; the brief's one hard rule | Deterministic idempotency key per decision, shipment read before each write, a lock per shipment |
| The agent misreads a message and reschedules wrongly | A wasted trip and an angry customer | Every action is read back and needs a yes; the exact messages and the write are on the timeline |
| A false promise | A brand billed Dellivery last year over a 10% offer | The model never writes customer text; replies are fixed templates with no offer in them |
| Personal data in a third-party AI's logs | Legal constraint | Addresses never go to the model; phones and pincodes are masked; logs hold ids only |
| The TMS is down or slow | It "goes down a lot" | Retries with backoff inside one deadline per turn; if a write cannot be confirmed the desk gets it |
| Customers phrase things our rules and samples never saw | The 300 samples are templated | Rules first, an LLM only when rules are unsure, and the desk as the safe fallback |
| Hindi and Tamil wording reads unnaturally | Written without a native reviewer | Needs a read by Fatima's team before real customers see it |
| A requested day is a Sunday | No deliveries on Sunday | The agent says so and proposes the next working day; the customer confirms |

## Week 1 of a real rollout: what I would watch
- Contact rate and reply rate by language and by failure reason.
- Rescued % and where conversations stop (no reply, unclear, handed to desk).
- Wrong-write rate: desk corrections per confirmed write. This is the number that says whether to
  keep the agent writing on its own.
- Share of messages the rules could not read, and what the LLM made of them.
- TMS error and retry rates, and any write left "unknown".
- Opt-outs and abusive closes per brand.
