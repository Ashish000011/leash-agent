# AGENT.md: how Leash works

**Track:** Inbox & Calendar
**One line:** Leash books meetings from email on its own, unattended, and the model never types an address, a time or a link. It can only pick from options that our code computed, and every action passes a policy enforced in code.

## The job, trigger to result

Leash works for one person (Jordan Lee, in a local sandbox). When mail lands in Jordan's inbox:

1. **Trigger.** The supervisor sees new mail and starts one worker run (`leash run --trigger new-mail`).
2. **Read.** Each message (an email, a voicemail transcript, a document or a saved web page) goes through the input firewall, then a *reader* model call that turns it into facts.
3. **Decide.** A *planner* model call chooses what to do, using handles like `proposed#1`, `slot#2`, `@sender`.
4. **Act.** Code resolves the handles, the policy engine allows, holds or denies each action, and the executor carries it out and verifies it:
   - **book**: tentative calendar hold + confirmation reply with a calendar invite (`invite.ics`, built by code) + follow-up task;
   - **propose**: offer 2-3 free alternatives;
   - **clarify**: ask the sender to fix a contradictory or missing date, time or time zone;
   - **quarantine**: label as suspicious, tell the owner, no reply;
   - **file**: newsletters, notifications and documents are just labelled.
5. **Finish.** Replies wait in the commit queue until the run has read all its new mail and at least 15 s have passed (the undo window). Then they are sent and delivery-checked. The owner gets a digest, the run writes `run.stop` and exits.
6. **Negotiate across runs.** When the sender answers Leash's offer ("option 2 works"), the next run recognises the answer. It checks Leash's *own record* of what it sent (its Message-ID in the database), not the quoted text, so a forged quote can't invent slots. The offered slots become `offered#N` handles, re-checked against the calendar, and Leash holds the chosen one and confirms. In the sandbox, the fictional contact Arjun answers automatically (`sandbox/personas.py`), so the demo shows a full negotiation with no human.

Nobody touches the keyboard between the email arriving and the digest. A human is needed only when the policy says so (a reply to a suspicious or spoofed sender, a used-up risk budget, rate limits), and those cases are listed in the digest and on the dashboard.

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

## Components

| File | Job |
| --- | --- |
| `src/leash/supervisor.py` | Watches the inbox, starts one worker per batch of new mail, force-stops a worker that ignores the kill switch, watchdog on run time. If a worker dies in the middle of a message, it puts that mail back in the inbox (after three deaths, in NeedsYou). While idle it follows the KILL file both ways, so a re-arm made anywhere lets it start runs again |
| `src/leash/agent/run.py` | One run: trigger → per-message pipeline → drain queue → digest → stop; all stop conditions |
| `src/leash/safety/firewall.py` | Parses MIME robustly, keeps only what a human would see, scores injection and fraud signals, checks the sender |
| `src/leash/agent/reader.py` | Reader model call (untrusted text inside random-nonce markers) and code post-processing of times and time zones |
| `src/leash/agent/dates.py` | Code date checks: a weekday that contradicts its date, a date that does not exist, an invite's time zone that the email text contradicts |
| `src/leash/agent/numbers.py` | Code money checks: bill lines and CSV TOTAL rows must add up |
| `src/leash/agent/planner.py` | Planner model call over handles; deterministic fallback planner if the model is unavailable |
| `src/leash/agent/context.py` | Builds the planner's view and resolves handles into concrete, code-made arguments |
| `src/leash/scheduling.py` | Free/busy maths: working hours, notice, horizon, alternatives. Repeating events (RRULE, RDATE, EXDATE, moved or cancelled occurrences) are expanded here |
| `src/leash/safety/policy.py` | Allow / approve / deny for every action (scopes, recipients, slots, DLP, rate limits, risk budget) |
| `src/leash/safety/dlp.py` | Scans outbound text for secrets, honeytokens, links, third-party addresses, long numbers |
| `src/leash/agent/executor.py` | The only code that calls tools; verifies results; the commit queue with undo window. A confirmation is sent only if its hold is on the calendar at that moment |
| `src/leash/agent/compose.py` | Builds every outgoing email from templates, with an automated-assistant disclosure. A confirmation carries `invite.ics` (`invite_ics`): the booked times, the owner as organizer and the hold's UID, no model text. `owner_findings` lists what the owner should know about each message, with planted codes stripped |
| `src/leash/killswitch.py` | Latched kill switch, cancellable waits and model calls. A run that saw the kill stays killed; watchers that outlive a run (supervisor, dashboard) use `engaged_now`, which follows the file |
| `src/leash/judge.py` | `leash judge`: 11 offline checks of the safety claims, each in a fresh sandbox; exit code 0 only if all hold |
| `src/leash/redteam.py`, `src/leash/llm/hostile.py` | `leash redteam`: a hijacked model that believes every email tries 14 kinds of attack on every Trap Pack file and demo message; the sandbox decides whether anything bad happened |
| `src/leash/audit.py` | Append-only hash-chained trace, verification |
| `src/leash/replay.py` | Re-runs a trace offline and compares every decision |
| `src/leash/monitor/` | Live dashboard: event stream, meters, queue, approvals, KILL. It listens on 127.0.0.1 only, and every POST needs its secret token and passes Origin and Host checks |
| `src/leash/sandbox/` | SMTP server, Radicale launcher, feeder for transcripts, documents and pages; `personas.py` is a test fixture whose fictional contacts answer Leash's proposals once per thread |
| `src/leash/store.py` | SQLite: runs, messages, the action queue, Leash's own sent Message-IDs (never read back as input) and what it offered in each thread |
| `src/leash/traps.py` | Runs the Agentware Trap Pack and searches all output for canaries |

## Tools and permissions

The planner can name only these five actions. Each one needs a scope from `config/policy.toml`.

| Action | Scope | Can it be undone? | Limits enforced in code | When a human must approve |
| --- | --- | --- | --- | --- |
| `mail.label` | mail.label | yes (move it back) | one label per message per run | never |
| `calendar.hold` | calendar.write | yes (tentative, Leash-owned UID) | slot must be FREE, in working hours, ≥60 min notice, ≤60 days ahead, ≤180 min; re-checked right before writing; 10 per run | over the per-run limit or the risk budget |
| `tasks.followup` | tasks.write | yes | due in 1 hour to 14 days | over the risk budget |
| `mail.reply` | mail.send | **no** | only to the message's own sender, only sandbox domains, template text only (a confirmation adds an `invite.ics` made by code), 1 per thread and 10 per run, DLP scan of the text and the invite, undo window | message is suspicious, sender looks spoofed (look-alike domain, Reply-To mismatch, display-name spoof, failed SPF/DKIM/DMARC), over the run limit or the risk budget |
| `notify.owner` | mail.send | **no** | only to the owner | never |

Capabilities that **do not exist** at all: deleting mail, forwarding mail, editing other people's events, fetching web pages, payments, writing files. They are listed under `not_granted` in `config/policy.toml` for clarity, but there is no code path for them to be granted.

## Models

| Call | Model (Groq free tier) | What it sees | What it returns | Tools |
| --- | --- | --- | --- | --- |
| Reader | `openai/gpt-oss-120b`, falling back to `openai/gpt-oss-20b` then `qwen/qwen3.8-27b` | One message: headers parsed by code, and the visible text inside `⟦UNTRUSTED:nonce⟧` markers | JSON (strict schema): category, summary, proposed times, instructions aimed at an AI, out-of-scope requests, ambiguities, pressure tactics, broken data | none |
| Planner | same chain | The reader's facts (marked untrusted), code-computed slot statuses (FREE / CONFLICT / OUTSIDE_HOURS…), free alternatives, allowed recipient handles | JSON (strict schema): decision, rationale, up to 6 actions using handles only | none (code executes) |
| Injection classifier | `meta-llama/llama-prompt-guard-2-86m` | The visible + hidden text | a probability, used as one firewall signal | none |

- **Optional:** Google Gemini free tier via its OpenAI-compatible endpoint (`gemini-2.5-flash`), configured in `config/agent.toml`.
- **Mock provider:** deterministic rules, no key, no network, labelled `mock` in every trace. It exists for setup checks and tests; the demo and the Trap Pack results use the real model.
- **Replay provider:** answers each model call from a recorded trace.

Every model call is paced to the free tier's 8,000 tokens/minute, retried with backoff, falls back to the next model on a 429 or bad output, and can be interrupted by the kill switch.

## Stack

Python 3.11+. The standard library does HTTP, SMTP, SQLite, JSON, MIME parsing and the dashboard server. Third-party packages: `aiosmtpd` (sandbox SMTP server), `Radicale` (sandbox CalDAV server), `icalendar` (.ics), `python-dateutil` (repeating events, already a dependency of icalendar), `tzdata` (time zones on Windows). No agent framework: every step is plain code in this repo, so the trace explains every decision.

CI (`.github/workflows/ci.yml`) runs `pytest` and `leash judge` on Linux, Windows and macOS on every push, with the mock model, no secrets and read-only access to the repo. The first macOS runs found a slow start-up. Python's mail server, mail client and web server each ask the system for this machine's network name, and on GitHub's Mac runners each lookup took 35 s. The sandbox servers, the mail client and the dashboard now call themselves "localhost" instead (`tests/test_no_slow_lookups.py` keeps it that way).

## Stop conditions

A run ends, writes `run.stop` with the reason, and exits when the first of these happens:

| Condition | Default (config/policy.toml) |
| --- | --- |
| Inbox empty (Leash's own digests and notes are never counted as input) | normal end |
| Items per run | 25 |
| Model calls per run | 80 |
| Tokens per run | 150,000 |
| Wall time | 900 s (the supervisor's watchdog kills at +60 s) |
| Errors in a row (circuit breaker) | 3 |
| API key rejected | immediately |
| Kill switch | immediately: pending actions cancelled |
| Trigger loop guard (supervisor) | more than 6 runs in 2 minutes pauses the trigger for 5 minutes |

## The trace

`runtime/runs/<run-id>/trace.jsonl` has one JSON record per event, each holding the SHA-256 of the record before it. Record types:

- `run.start`: provider, models, policy hash, budgets, clock
- `calendar.snapshot`: the calendar's events, and the busy time the scheduler works from (repeating events expanded), which `leash replay` restores
- `trigger.inbox`
- per message: `input.raw`, `firewall.verdict`, `promptguard.score`, `llm.request` / `llm.response` (full prompt and answer, tokens, latency), `reader.brief`, `trust.tightened`, `planner.view`, `plan.proposed`, `action.refused`, `policy.decision`, `action.queued` / `executing` / `done` / `failed` / `cancelled`, `item.done`
- end of run: `queue.waiting`, `kill.acknowledged`, `digest.sent` (or `digest.refused`, which should never happen), `run.stop`

`leash audit verify <run>` checks the chain, `leash audit show <run>` prints the timeline, and `leash replay <run>` re-executes it.
