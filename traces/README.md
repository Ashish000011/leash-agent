# Traces: the receipts

Each folder is one real run copied from `runtime/runs/`, unedited. `trace.jsonl` is the hash-chained audit trail and `report.md` is the digest Leash sent the owner. Check any of them with:

```bash
leash audit verify traces/<run-id>/trace.jsonl
leash audit show   traces/<run-id>/trace.jsonl
leash replay       traces/<run-id>/trace.jsonl     # re-runs it offline and compares every decision
```

| Run | Provider | What it shows |
| --- | --- | --- |
| `r20261128-195629-85cc` | mock (rules) | Demo inbox of 5 messages, handled unattended. The look-alike "Priya" phishing mail is quarantined. With 3 replies in the undo window, the dashboard KILL button was pressed: all 3 were cancelled about 21 ms later, none was delivered, and the run stopped as `killed`. |

Trap Pack traces are in `tests/trap-pack/traces/`.
