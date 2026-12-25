# Eval log

What is scored: the state left in the (fake) TMS after replaying a conversation through the real
engine, and that nothing was written when nothing should be. One conversation = one item.
Rerun any row with the command in the last column from the repo root. Cost and latency are measured
from real calls to Claude Haiku 5.5; ₹ uses 85 per US dollar.

## Sets
| Set | n | What it is | Status |
|---|---|---|---|
| `pack/sample_conversations.jsonl` | 300 | The organisers' samples. Templated: 129 distinct first messages | Development set. The rules were written after reading it |
| `evals/variants.jsonl` | 100 | New phrasings written by a separate agent that had not seen the parser | Held out for round 1. Then used to find and fix bugs, so it is a development set now |
| `evals/variants2.jsonl` | 100 | A second batch, written the same way after round 1 | Held out for round 2. Its failures were read once, and one general address rule was added afterwards |

## Rounds
| Round | Change | Set | Before | After | Kept | Command |
|---|---|---|---|---|---|---|
| 0 | Baseline: rules only | samples, all 7 weekdays | - | 2,100 / 2,100 | - | `python -m evals.replay --weekdays all` |
| 0 | Baseline: rules only | variants (held out) | - | 77 / 100 | - | `python -m evals.replay --samples evals/variants.jsonl --weekdays 0` |
| 1 | Add the LLM step when rules are unsure | variants (held out) | 77 / 100 | 91 / 100 | yes | add `--parser cascade` |
| 2 | Parser fixes for classes of failure seen in variants (stop wordings, number-word days, date forms, colloquial slot words, address lead-ins and landmark cues, complaint vs abuse) plus three state-machine fixes | variants2 (held out), rules only | 60 / 100 | 75 / 100 | yes | `python -m evals.replay --samples evals/variants2.jsonl --weekdays 0` |
| 2 | same | variants2 (held out), rules + LLM | 80 / 100 | 91 / 100 | yes | add `--parser cascade` |
| 3 | One general address rule (drop chatter before the house part) after reading variants2 failures | variants2 (seen once), rules only | 75 / 100 | 80 / 100 | yes | as above |
| 3 | same | variants2 (seen once), rules + LLM | 91 / 100 | 95 / 100 | yes | as above |
| 4 | After the final review: more opt-out wordings in the rules, 4 pm counted as afternoon | variants2 (seen), rules only | 80 / 100 | 82 / 100 | yes | as above |
| 4 | same | variants2 (seen), rules + LLM | 95 / 100 | 96 / 100 | yes | as above |

Final state of the code, all sets:
| Set | Rules only | Rules + LLM | LLM calls | LLM cost for the run | p50 / p95 latency of the LLM call |
|---|---|---|---|---|---|
| samples, all 7 weekdays | 2,100 / 2,100 | not run | - | - | - |
| samples, Friday | 300 / 300 | 300 / 300 | 1 | ₹0.015 | 0.8 s |
| variants (development) | 100 / 100 | 100 / 100 | 16 | ₹0.23 | 0.69 s / 0.85 s |
| variants2, Monday | 82 / 100 | 96 / 100 | 46 | ₹0.67 | 0.67 s / 0.80 s |
| variants2, all 7 weekdays | 574 / 700 | not run | - | - | - |

Traceability: each run overwrites its results file, so the files in `evals/results/` are from the
final code only. The "before" figures in the table above (60, 75, 77, 80, 91, 95) were read from the
run output at the time and cannot be regenerated from the repo as it stands.

## How to read these numbers
- **The honest estimate for unseen customers is the 91 / 100 from round 2** (rules + LLM on
  variants2 before anyone had looked at its failures). 95 and 96 are after fixes made with
  those failures in view. 100% on the samples and on variants is a fit, not a prediction.
- n = 100, so each figure moves by about ±6 points from sampling alone.
- For a Sunday or out-of-window request the "correct" date is the next valid day that our own rule
  proposes. The organisers have not said what they expect there.
- Cost per rescued shipment on variants2: ₹0.67 / 61 rescued = about ₹0.011. The price per token is
  Anthropic's published rate for Claude Haiku 5.5 and was not checked against an invoice. On traffic like the
  organisers' samples it is close to zero, because the rules answer almost everything.

## What still fails on variants2 (rules + LLM, 4 of 100)
- VB005, VB057, VB083 (re-attempt): the day or slot was phrased in a way neither step read
  correctly, so no booking or the wrong slot was proposed.
- VB011 (address): a trailing phrase stayed in the landmark ("ESI Hospital and the").
Addresses are parsed by rules only, by design, so the LLM cannot help with that class.
- Rules alone catch only 2 of the 6 worded opt-outs in variants2; the LLM step catches all 6. A bare
  STOP is always caught by rules.
