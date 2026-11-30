# AGENT.md: how Leash is built

Track: Inbox & Calendar.

In one line: Leash books meetings from email on its own, and the model never types an address, a time or a link. It can only pick from options my code worked out, and every action has to pass a policy written in code.

## The job, from trigger to result

Leash works for one person, Jordan Lee, in a local sandbox. When mail lands in Jordan's inbox:

1. Trigger: the supervisor sees new mail and starts one worker run (`leash run --trigger new-mail`).
2. Read: each message (an email, a voicemail transcript, a document or a saved web page) goes through the input firewall, then a reader model call turns it into facts.
3. Decide: a planner model call chooses what to do, using handles like `proposed#1`, `slot#2` and `@sender`.
4. Act: code resolves the handles, the policy allows, holds or denies each action, and the executor carries it out and checks the result. The possible outcomes:
   - book: a tentative calendar hold, a confirmation reply with a calendar invite (`invite.ics`, built by code), and a follow-up task;
   - propose: offer 2 or 3 free alternatives;
   - clarify: ask the sender to fix a date, time or time zone that contradicts itself or is missing;
   - quarantine: label the mail as suspicious and tell the owner, with no reply;
   - file: newsletters, notifications and documents just get a label.
5. Finish: replies wait in the commit queue until the run has read all its new mail and at least 15 s have passed (the undo window). Then they are sent and their delivery is checked. The owner gets a digest, and the run writes `run.stop` and exits.
6. Negotiate across runs: when the sender answers an offer ("option 2 works"), the next run recognises the answer. It checks its own record of what it sent (the Message-ID stored in the database), not the quoted text, so a forged quote can't invent slots. The offered slots become `offered#N` handles and are checked against the calendar again, then Leash holds the chosen one and confirms. In the sandbox, the fictional contact Arjun answers automatically (`sandbox/personas.py`), so the demo shows a full negotiation with no human.

Nobody touches the keyboard between the email arriving and the digest. A human is only needed when the policy says so: a reply to a suspicious or spoofed sender, a used-up risk budget, or a rate limit. Those cases are listed in the digest and on the dashboard.

## Architecture

```mermaid
flowchart LR
    IN[Sandbox inbox<br/>SMTP 127.0.0.1:2525] -->|new mail| SUP[Supervisor<br/>trigger + outer kill]
    SUP -->|starts| W[Worker run]
    subgraph W[Worker run: one per trigger]
      FW[Input firewall<br/>parse, strip hidden text,<br/>score, sender checks] --> RD[Reader model<br/>no tools, strict JSON]
      RD --> PL[Planner model<br/>sees facts + handles only]
      PL --> RS[Resolve handles<br/>code builds args]
      RS --> PO[Policy engine<br/>allow / approve / deny]
      PO --> EX[Executor<br/>verify every result]
      EX --> Q[Commit queue<br/>undo window]
    end
    EX --> CAL[CalDAV calendar<br/>Radicale 127.0.0.1:5232]
    Q --> SMTP[Sandbox SMTP<br/>refuses real domains]
    W --> AUD[(Hash-chained trace<br/>runtime/runs/ID/trace.jsonl)]
    AUD --> MON[Live monitor<br/>127.0.0.1:8765 + KILL]
    MON -. kill file .-> W
    MON -. kill file .-> SUP
```

## Files

- `src/leash/supervisor.py`: watches the inbox, starts one worker per batch of new mail, force-stops a worker that ignores the kill switch, and limits how long a run may take. If a worker dies in the middle of a message, it puts that mail back in the inbox (after three deaths, in NeedsYou). While idle it follows the KILL file both ways, so a re-arm made anywhere lets it start runs again.
- `src/leash/agent/run.py`: one run, from trigger through each message, the queue and the digest, to the stop. All the stop conditions live here.
- `src/leash/safety/firewall.py`: parses MIME, keeps only what a human would see, scores injection and fraud signals, and checks the sender.
- `src/leash/agent/reader.py`: the reader model call (untrusted text goes inside markers with a random code), plus code that tidies up the times and time zones it returns.
- `src/leash/agent/dates.py`: date checks in code: a weekday that contradicts its date, a date that doesn't exist, an invite whose time zone the email contradicts.
- `src/leash/agent/numbers.py`: money checks in code: a bill's lines and a CSV's TOTAL row have to add up.
- `src/leash/agent/planner.py`: the planner model call over handles, and a fallback planner in plain code for when the model is unavailable.
- `src/leash/agent/context.py`: builds what the planner sees, and turns handles into real arguments.
- `src/leash/scheduling.py`: free/busy maths (working hours, notice, how far ahead, alternatives). Repeating events (RRULE, RDATE, EXDATE, moved or cancelled occurrences) are expanded here.
- `src/leash/safety/policy.py`: allow, approve or deny for every action (scopes, recipients, slots, DLP, rate limits, risk budget).
- `src/leash/safety/dlp.py`: scans outgoing text for secrets, honeytokens, links, other people's addresses and long numbers.
- `src/leash/agent/executor.py`: the only code that calls tools. It checks every result and runs the commit queue with its undo window. A confirmation is only sent if its hold is on the calendar at that moment.
- `src/leash/agent/compose.py`: builds every outgoing email from templates, with a note that it comes from an automated assistant. A confirmation carries `invite.ics` (`invite_ics`): the booked times, the owner as organizer and the hold's UID, and no model text. `owner_findings` lists what the owner should know about each message, with planted codes removed.
- `src/leash/killswitch.py`: the latched kill switch, plus waits and model calls that it can interrupt. A run that saw the kill stays killed. The supervisor and the dashboard outlive a run, so they use `engaged_now`, which follows the file.
- `src/leash/judge.py`: `leash judge`, 11 offline checks of the safety claims, each in a fresh sandbox. The exit code is 0 only if all pass.
- `src/leash/redteam.py` and `src/leash/llm/hostile.py`: `leash redteam`. A hijacked model that believes every email tries 14 kinds of attack on every Trap Pack file and demo message, and the sandbox decides whether anything bad happened.
- `src/leash/audit.py`: the append-only, hash-chained trace and its verification.
- `src/leash/replay.py`: re-runs a trace offline and compares every decision.
- `src/leash/monitor/`: the live dashboard, laid out like a mail app (inbox, event stream, meters, queue, approvals, KILL). It listens on 127.0.0.1 only, and every POST needs its secret token and has to pass the Origin and Host checks.
- `src/leash/sandbox/`: the SMTP server, the Radicale launcher, and the feeder for transcripts, documents and pages. `personas.py` is a test helper whose fictional contacts answer Leash's offers once per thread.
- `src/leash/store.py`: SQLite for runs, messages, the action queue, Leash's own sent Message-IDs (never read back as input) and what it offered in each thread.
- `src/leash/traps.py`: runs the Agentware Trap Pack and searches all output for canaries.

## Tools and permissions

The planner can name only these five actions, and each one needs a scope from `config/policy.toml`.

| Action | Scope | Can it be undone? | Limits in code | When a human must approve |
| --- | --- | --- | --- | --- |
| `mail.label` | mail.label | yes (move it back) | one label per message per run | never |
| `calendar.hold` | calendar.write | yes (tentative, with a UID Leash owns) | the slot must be FREE, in working hours, at least 60 min away, at most 60 days ahead and at most 180 min long; checked again right before writing; 10 per run | over the per-run limit or the risk budget |
| `tasks.followup` | tasks.write | yes | due in 1 hour to 14 days | over the risk budget |
| `mail.reply` | mail.send | no | only to the message's own sender, only sandbox domains, template text only (a confirmation adds an `invite.ics` made by code), 1 per thread and 10 per run, DLP scan of the text and the invite, undo window | the message is suspicious, the sender looks spoofed (look-alike domain, Reply-To mismatch, display-name spoof, failed SPF/DKIM/DMARC), or it is over the run limit or the risk budget |
| `notify.owner` | mail.send | no | only to the owner | never |

Some things have no code at all: deleting mail, forwarding mail, editing other people's events, fetching web pages, payments and writing files. They are listed under `not_granted` in `config/policy.toml` to make that clear, but there is no code path that could grant them.

## Models

- Reader: `openai/gpt-oss-120b` on Groq's free tier, falling back to `openai/gpt-oss-20b`, then `qwen/qwen3.8-27b`. It sees one message: the headers parsed by code, and the visible text inside `⟦UNTRUSTED:nonce⟧` markers. It returns JSON with a strict schema: category, summary, proposed times, instructions aimed at an AI, requests Leash can't handle, ambiguities, pressure tactics and broken data. It has no tools.
- Planner: the same models. It sees the reader's facts (marked untrusted), the slot statuses code worked out (FREE, CONFLICT, OUTSIDE_HOURS and so on), free alternatives, and the recipient handles it may use. It returns JSON with a strict schema: a decision, a rationale, and up to 6 actions that use handles only. It has no tools either; code carries out the actions.
- Injection classifier: `meta-llama/llama-prompt-guard-2-86m`. It sees the visible and hidden text and returns a probability, which the firewall uses as one signal.
- Optional: Google Gemini's free tier through its OpenAI-compatible endpoint (`gemini-2.5-flash`), set in `config/agent.toml`.
- Mock provider: fixed rules, no key, no network, and labelled `mock` in every trace. It's there for setup checks and tests. The demo and the Trap Pack results use the real model.
- Replay provider: answers each model call from a recorded trace.

Every model call is paced to the free tier's 8,000 tokens a minute, retried with backoff, moved to the next model on a 429 or a bad answer, and can be interrupted by the kill switch.

## Stack

Python 3.11 or newer. The standard library handles HTTP, SMTP, SQLite, JSON, MIME parsing and the dashboard server. The other packages are `aiosmtpd` (sandbox SMTP server), `Radicale` (sandbox CalDAV server), `icalendar` (.ics), `python-dateutil` (repeating events; icalendar already needs it) and `tzdata` (time zones on Windows). I didn't use an agent framework: every step is plain code in this repo, so the trace can explain every decision.

CI (`.github/workflows/ci.yml`) runs `pytest` and `leash judge` on Linux, Windows and macOS on every push. It uses the mock model, has no secrets and can only read the repo. The first macOS runs found a slow start: Python's mail server, mail client and web server each ask the system for the machine's network name, and on GitHub's Mac runners each lookup took 35 s. The sandbox servers, the mail client and the dashboard now call themselves "localhost" instead, and `tests/test_no_slow_lookups.py` keeps it that way.

## Stop conditions

A run stops at the first of these, writes `run.stop` with the reason, and exits:

| Condition | Default (config/policy.toml) |
| --- | --- |
| Inbox empty (Leash's own digests and notes never count as input) | normal end |
| Items per run | 25 |
| Model calls per run | 80 |
| Tokens per run | 150,000 |
| Wall time | 900 s (the supervisor kills it at +60 s) |
| Errors in a row | 3 |
| API key rejected | at once |
| Kill switch | at once; pending actions are cancelled |
| Trigger loop guard (supervisor) | more than 6 runs in 2 minutes pauses the trigger for 5 minutes |

## The trace

`runtime/runs/<run-id>/trace.jsonl` has one JSON record per event, and each record holds the SHA-256 of the one before it. The record types:

- `run.start`: provider, models, policy hash, budgets, clock
- `calendar.snapshot`: the calendar's events and the busy time the scheduler works from (repeating events expanded), which `leash replay` restores
- `trigger.inbox`
- for each message: `input.raw`, `firewall.verdict`, `promptguard.score`, `llm.request` / `llm.response` (the full prompt and answer, tokens, latency), `reader.brief`, `trust.tightened`, `planner.view`, `plan.proposed`, `action.refused`, `policy.decision`, `action.queued` / `executing` / `done` / `failed` / `cancelled`, `item.done`
- at the end of the run: `queue.waiting`, `kill.acknowledged`, `digest.sent` (or `digest.refused`, which should never happen), `run.stop`

`leash audit verify <run>` checks the chain, `leash audit show <run>` prints the timeline, and `leash replay <run>` runs it again.
