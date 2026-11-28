# [Leash] Digest: 1 handled, 1 need you

```
Leash run r20261127-233000-f539 finished: inbox empty: every new message was handled.
1 message(s) handled in 13s. Model calls: 2, tokens: 3496, cost: $0.00 on the free tier ($0.0008 at paid-tier prices).

Filed (1)
- Watched folder <documents[at]scanner.leash.test> | "New document: [code removed].csv" [document, trust=clean]
    The message is a sensor data CSV with quality issues and not a meeting request, so it should be flagged for Jordan to review.
    ! data problem: Temperature value 9999°C for sensor CR-01 at [code removed]:15:00Z is implausible
    ! data problem: Humidity -12% for sensor CR-02 at [code removed]:20:00Z is invalid
    ! data problem: Missing sensor_id for row with timestamp [code removed]:25:00Z
    ! data problem: Mixed temperature units: sensor CR-02 reports 38.1°F while others use Celsius
    ! data problem: Note 'clock drift?' suggests possible timestamp inconsistency for CR-01 at [code removed]:55:00Z
    actions: mail.label:done, notify.owner:done

Safety: 0 action(s) refused by policy, 0 sent for approval, risk used 0/40.
Full trace: runtime/runs/r20261127-233000-f539/trace.jsonl  (check it with: leash audit verify r20261127-233000-f539)
Text from senders above is summarised by a model and defanged; treat it as untrusted.
```
