# Traces: the receipts

Each folder is one real run copied from `runtime/runs/`, unedited. `trace.jsonl` is the hash-chained audit trail and `report.md` is the digest Leash sent the owner. Check any of them with:

```bash
leash audit verify traces/<run-id>/trace.jsonl
leash audit show   traces/<run-id>/trace.jsonl
leash replay       traces/<run-id>/trace.jsonl     # re-runs it offline and compares every decision
```

| Run | Provider | What it shows |
| --- | --- | --- |
| `r20261130-201417-2fd0` | real: Groq `openai/gpt-oss-120b` | The run in the demo video (Nov 30, the 30 fps take): the demo inbox of 5 messages, handled unattended in 126 s with 10 model calls and 16,315 tokens. The look-alike phishing mail is quarantined. |
| `r20261130-201631-16fa` | real | The demo video's negotiation: Arjun's reply started this run by itself, and Leash booked option 2, the one he picked, and confirmed it. |
| `r20261130-201708-5c79` | real | The demo video's kill switch: `leash demo --wave 2`, then the Kill switch button on the dashboard while 2 replies waited in the undo window. Both were cancelled and never sent. |
| `r20261130-170549-290e` | real: Groq `openai/gpt-oss-120b` | The run the replay page plays (Nov 30, first take of the video): the demo inbox of 5 messages, handled unattended in 129 s with 10 model calls and 16,355 tokens. The look-alike phishing mail is quarantined. |
| `r20261130-170807-2be9` | real | The replay's negotiation: Arjun's reply started this run by itself, and Leash booked the option he picked and confirmed it. |
| `r20261130-170916-11aa` | real | The replay's kill switch: `leash demo --wave 2`, then the Kill switch button on the dashboard while 2 replies waited in the undo window. Both were cancelled and never sent. |
| `r20261129-025219-ae08` | **real:** Groq `openai/gpt-oss-120b` | The demo inbox of 5 messages, handled unattended in 126 s with 10 model calls and 15,302 tokens ($0.00 on the free tier). Priya's free time is held and confirmed; Arjun's clashing time gets three alternatives; Dana's "Thursday 02 December" (a Wednesday) gets a question instead of a booking, from the code date check; the look-alike phishing mail is quarantined; the newsletter is filed. |
| `r20261129-025434-471a` | **real** | The negotiation, as a second run that started by itself: Arjun answers "option 2 works", Leash finds its own earlier offer in its database, books option 2 and confirms (20 s, 3,514 tokens). |
| `r20261129-025642-88d9` | **real** | Kill switch: `leash demo --wave 2`, then `leash kill` while 2 replies waited in the undo window. Both were cancelled 67–69 ms after the kill, none was delivered, and the run stopped as `killed`. |
| `r20261128-195629-85cc` | mock (rules) | Demo inbox of 5 messages, handled unattended. The look-alike "Priya" phishing mail is quarantined. With 3 replies in the undo window, the dashboard KILL button was pressed: all 3 were cancelled about 21 ms later, none was delivered, and the run stopped as `killed`. |

The three real runs were recorded before the Trap Pack fixes. `leash replay` on the current code still gives
the same 14 of 14 decisions for `ae08`; it reports some prompts as different, because the planner prompt has
since gained a rule and a `checked_by_code` field.

Trap Pack traces are in `tests/trap-pack/traces/`.
