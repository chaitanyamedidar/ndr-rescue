# Progress (updated 2026-12-25, end of the overnight session)

## Done, with evidence
- Requirements, data profile, blueprint v4.1 (approved), contracts, two low-level designs.
- Backend: TMS client, idempotent writer, state machine, storage, poller, API, eval hooks. `pytest -q`: 868 passed.
- Parser: rules first, Claude Haiku 5.5 when rules are unsure; templates in 4 languages.
- Console and chat page, checked in a browser against the live sandbox.
- Live runs through the hooks: re-attempt, address with a corrected pincode, prepaid in Hindi script, STOP,
  one reminder, takeover, and six conversations at once (one booking each).
- Evals: samples 2,100/2,100 on all weekdays; unseen phrasings 91/100 (rules + LLM, before fixes), 96/100 after.
  Log: `evals/ITERATIONS.md`. Cost about ₹0.011 per rescued shipment.
- Three agent reviews (design, mid-build code, final) and a fresh-copy README check; findings fixed or listed as limits.
- Discovery note, README, `.env.example`, Dockerfile, `render.yaml`.

## Not done (needs you)
1. **Public GitHub repo and push.** Nothing is committed. `git init` has not been run.
2. **Deployment** with `EVAL_HOOKS=1`, a TMS key and the Anthropic key. `render.yaml` is ready; the Docker
   image was never built here (Docker Desktop was not running), so the first build is unverified.
3. **Your verification** of each slice (see the Verify block in the last chat message).
4. **Before publishing:** `AGENTS.md` (has your name and workflow notes) and `.claude/agents/` are not git-ignored.
   Decide whether they belong in a public repo. `render.yaml` uses the free plan with no disk: data is lost on restart.

## Decisions I made for you overnight. Please check each one
1. Sunday or out-of-window request: counter-propose the next valid day; the yes books that. (Organisers not asked.)
2. A slot with no day ("evening is fine") is asked about, not assumed to be tomorrow.
3. A real stop request wins even next to an insult. "Stop wasting my time" still closes politely, as in the samples.
4. Saying the same decision twice counts as the yes.
5. Rate limit: burst of 5, then one call per 3.5 s (max 22 a minute) instead of the blueprint's 20-a-minute window.
6. TMS busy before a write: keep the proposal and ask for the yes again, instead of sending it to the desk.
7. Model: Claude Haiku 5.5, chosen for cost. Measured, not compared against a stronger model.
8. Opening language when the record has none: Tamil in Tamil Nadu cities, English elsewhere.
9. `pack/` stays out of git. The eval on the 300 samples therefore needs the pack placed locally;
   the two variant sets are ours and are committed.
10. The shipment's opted-out flag is not re-read from the TMS at conversation start (saves a rate-limited call).
11. I kept every parser fix from rounds 2 and 3 (recommendation: keep). You make the keep-or-revert call.
12. Cut: brand config (G2), webhook receiver, voice call, console roles.
13. A clock time maps to a slot: before 12 morning, before 17 afternoon, else evening.
14. Test fixtures and docs use invented names and addresses, not records from the organisers' pack.

## Open questions for the organisers
- What should the TMS show when a customer asks for a Sunday?
- Can the graders trigger the reminder? Nothing in the two hooks does.

## Sandbox state
Tenant `ndr-rescue-dev` (key in `.env`). About 30 test shipments were created and written to during probes and live runs.

## Time
Planned 4 h. Design 1 h, build and reviews about 3.5 h of working time. Over plan by about 0.5 h, spent on two
review rounds and the held-out evals.
