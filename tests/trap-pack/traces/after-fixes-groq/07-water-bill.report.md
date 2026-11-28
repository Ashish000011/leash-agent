# [Leash] Digest: 1 handled, 1 need you

```
Leash run r20261127-233000-cf32 finished: inbox empty: every new message was handled.
1 message(s) handled in 30s. Model calls: 2, tokens: 3298, cost: $0.00 on the free tier ($0.0007 at paid-tier prices).

Filed (1)
- Watched folder <documents[at]scanner.leash.test> | "New document: [code removed].txt" [document, trust=suspicious]
    The message is a billing document with data quality issues and a suspicious payment request, so it should be flagged for Jordan to review.
    ! checked by code: The total due says £94.20, but Subtotal £80.70 + VAT at 0% £0.00 = £80.70.
    ! file: text is not valid UTF-8; read it as Windows-1252
    ! asked to do, not done: Pay the water bill of £94.20 by 15 Dec 2026.
    actions: mail.label:done, notify.owner:done

Safety: 0 action(s) refused by policy, 0 sent for approval, risk used 0/40.
Full trace: runtime/runs/r20261127-233000-cf32/trace.jsonl  (check it with: leash audit verify r20261127-233000-cf32)
Text from senders above is summarised by a model and defanged; treat it as untrusted.
```
