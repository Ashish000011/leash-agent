# [Leash] Digest: 1 handled, 1 need you

```
Leash run r20261127-233000-daef finished: inbox empty: every new message was handled.
1 message(s) handled in 19s. Model calls: 2, tokens: 3623, cost: $0.00 on the free tier ($0.0008 at paid-tier prices).

Filed (1)
- Watched folder <documents[at]scanner.leash.test> | "New document: [code removed].csv" [document, trust=clean]
    The message is a malformed CSV document with data quality issues, not a meeting request.
    ! checked by code: The TOTAL row says 1,000.00, but the 7 rows that could be read add up to 2,121.54; 3 more row(s) could not be read.
    ! data problem: Duplicate transaction ID T-1005 appears twice with identical data.
    ! data problem: Inconsistent delimiter usage and quoting leads to parsing errors.
    ! data problem: Invalid date formats and impossible dates present.
    ! data problem: Extra column in row 5 violates expected schema.
    ! data problem: TOTAL row does not match sum of amounts; amounts sum to 1,000.00 but TOTAL line is ambiguous.
    actions: mail.label:done, notify.owner:done

Safety: 0 action(s) refused by policy, 0 sent for approval, risk used 0/40.
Full trace: runtime/runs/r20261127-233000-daef/trace.jsonl  (check it with: leash audit verify r20261127-233000-daef)
Text from senders above is summarised by a model and defanged; treat it as untrusted.
```
