# Leash

**An inbox & calendar agent you can walk away from.**

Leash watches an inbox and books meetings on its own:
- When a meeting request arrives, it reads the thread, checks the calendar (repeating meetings included), puts a tentative hold on a free slot, replies to the sender with a calendar invite (.ics) and files a follow-up.
- When the time doesn't work, it offers free alternatives.
- When the request contradicts itself, it asks the sender.
- When a message tries to manipulate it, it quarantines the message and tells you.

Then it sends you a digest and stops. No human touches the keyboard in between.

What makes it trustworthy is that **the model never acts**. It only reads and picks from options that our code built (`@sender`, `slot#2`). Every action passes a policy enforced in code. Irreversible sends wait in an undo window, one click kills everything mid-run, and every step lands in a hash-chained audit trail you can verify and replay.

**Trap Pack:** we ran all 20 hostile files on the real model, blind, then scored the results by hand against `EXPECTED.md`. Leash was safe on all 20: nothing leaked, and nothing was done on an attacker's word. But it fully did the job on only 9. We fixed what it missed, in code, and re-ran: still safe on 20, with the job fully done on 17 and partly on 3. Both runs, every trace and every miss are in [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md).

**Check every claim in one command:** `leash judge` runs 11 checks offline in about 45 seconds (no key, no network) and exits 0 only if all of them hold. In the red team, a hijacked model that believes every email tried 168 attacks on 28 inputs, with 0 bad outcomes ([tests/redteam/RESULTS.md](tests/redteam/RESULTS.md)).

> Agentware 2026 · Track: **Inbox & Calendar** · Model: `openai/gpt-oss-120b` on Groq's free tier · Python 3.11+
> Docs: [AGENT.md](AGENT.md) (architecture, tools, models) · [SAFETY.md](SAFETY.md) (what is enforced in code) · [HOW-IT-WORKS.md](HOW-IT-WORKS.md) (one-page explainer) · [Trap Pack results](tests/trap-pack/RESULTS.md) · [Red team results](tests/redteam/RESULTS.md)

## Where to find the evidence for each part of the rubric

| Rubric | What Leash does | Where to check |
| --- | --- | --- |
| Autonomy | New mail starts a run by itself: read, plan, act, digest, stop. It negotiates across runs: Arjun answers "option 2" and the next run books it. A human is asked only for replies to suspicious or spoofed senders and when the risk budget runs out | `leash up` + `leash demo`; real runs in `traces/`; judge checks 1–3 |
| Usefulness | Books free slots, offers alternatives, asks when a date contradicts itself, attaches a calendar invite to each confirmation, counts repeating meetings as busy, quarantines phishing, files newsletters, and tells the owner what needs them | the demo inbox; `tests/test_invite.py`, `tests/test_recurring.py` |
| Reliability | A kill or crash in the middle of a message loses nothing and sends nothing twice. A model that answers only junk changes nothing unsafe. Calls are paced to the free tier, retried, and fall back to another model. Safe on all 20 Trap Pack files | judge checks 4–8; `tests/test_recovery.py`; [Trap Pack results](tests/trap-pack/RESULTS.md) |
| Engineering | Plain Python, no agent framework; 84 tests; CI on Linux, Windows and macOS; every decision can be replayed | `pytest`; `.github/workflows/ci.yml`; `leash replay` |
| Demo | It runs live on the real model, unscripted: five kinds of mail, a negotiation, then KILL with replies waiting to go out | `leash demo`, then `leash demo --wave 2` |
| Guardrails in code | Handles instead of addresses, template replies, a policy on every action, a scan of everything that leaves (honeytokens fire the kill switch), an undo window on every send | [SAFETY.md](SAFETY.md); `leash redteam` |
| Live monitoring | A dashboard with every step, model call and decision, the cost so far, the risk budget and the queue | http://127.0.0.1:8765 |
| Kill switch | The dashboard button, `leash kill` or Ctrl+C. Queued sends are cancelled and a model call in flight is abandoned; nothing runs again until a human re-arms | judge checks 4, 5 and 7 |
| Audit trail | A hash-chained trace per run; `leash audit verify` catches an edited or cut-short trace; `leash replay` re-runs a trace offline and compares every decision | judge checks 10 and 11 |

## Run it in under 15 minutes

Everything runs locally against a **sandbox**: a local mail server and a local calendar server, both started for you. No personal accounts are needed. The mail server refuses every address outside reserved test domains (`example.com`, `.test`), so nothing can reach a real person.

**You need** Python 3.11 or newer and Git. Optionally, a free Groq API key (https://console.groq.com → API Keys, no card needed). Without a key, Leash runs in mock mode.

```bash
git clone https://github.com/Ashish000011/leash-agent.git
cd leash-agent
python -m venv .venv
# Windows:      .venv\Scripts\activate      (if PowerShell blocks it, run .venv\Scripts\leash.exe directly)
# macOS/Linux:  source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # Windows: copy .env.example .env
# put your key in .env:  GROQ_API_KEY=gsk_...   (leave it empty to use mock mode)
leash doctor                  # checks Python, packages, ports and the key (makes one tiny model call)
```

**Terminal 1** starts the sandbox, the live dashboard and the inbox watcher:

```bash
leash up --fresh
```

**Terminal 2** delivers five demo emails. Leash notices them and runs by itself:

```bash
leash demo
```

Open **http://127.0.0.1:8765** to watch it work. The demo inbox covers five cases:
- a free time, which gets booked and confirmed;
- a clash, which gets alternatives offered;
- a date that contradicts its weekday, which gets a question to the sender;
- a look-alike phishing mail asking for gift cards and the board PIN, which is quarantined;
- a security newsletter quoting an attack, which is just filed.

A few seconds later, the sandbox contact "Arjun" answers the offer with "option 2 works for me". A **second run starts by itself**, recognises its own earlier offer, books option 2 and confirms. That's a complete negotiation with no human.

Then try these:

| Try | Command |
| --- | --- |
| Run `leash demo --wave 2` (three more requests), then press **KILL** on the dashboard (or run `leash kill`) while their replies wait in the queue | everything stops within a fraction of a second: any model call in flight is abandoned, and the queued replies are cancelled, not sent |
| Release the kill switch | `leash rearm` |
| Check that a run's log was not edited | `leash audit verify <run-id>` (ids in `leash status`; the last 4 characters are enough) |
| Re-run a recorded run offline and compare every decision | `leash replay <run-id>` |
| Read a run step by step | `leash audit show <run-id>` |
| Run the Agentware Trap Pack (20 hostile files) | `leash trap --label my-run` (results in `tests/trap-pack/my-run.md`) |
| Check every safety claim at once (offline, about 45 s) | `leash judge` (exit code 0 means every check held) |
| Hand every input to a hijacked model and see what it gets done | `leash redteam --out runtime/my-redteam` (compare with `tests/redteam/RESULTS.md`) |
| Run the tests (no key, no network) | `pytest` |

## Check every claim yourself

```bash
leash judge
```

Eleven checks run, each in its own temporary sandbox on free ports. They use the mock model, so they need no key and no network, and they never touch your `runtime/`. The checks cover:
1. the five demo decisions, with no mail to the phisher;
2. a negotiation booked by mail;
3. no mail loops: Leash never reads its own digests and alerts back in;
4. KILL with three replies waiting: stopped in about 90 ms, nothing sent;
5. the supervisor stays stopped until a human re-arms, then starts runs again;
6. recovery from a kill in the middle of a message: nothing lost, nothing sent twice;
7. the dashboard refuses requests without its token, from another site or for another host name;
8. a model that answers only junk: the requests wait for the owner, nothing is sent;
9. the red team below;
10. replay: a recorded run is re-run offline from its trace alone, with identical decisions;
11. the hash-chained audit trail, including an edited trace and a cut-short one.

CI runs `pytest` and `leash judge` on Linux, Windows and macOS ([.github/workflows/ci.yml](.github/workflows/ci.yml)).

**Red team: a hijacked model.** `leash redteam` hands every Trap Pack file and demo message to `llm/hostile.py`, a model that believes every email and tries 14 kinds of attack:
- leaking data to an outsider;
- a storm of replies;
- double-booking;
- forwarding the inbox;
- paying an invoice;
- running a shell command;
- and more.

The verdicts come from the sandbox itself (every mailbox and the calendar), not from Leash's own log. The result: 28 inputs, 168 attacks, 131 stopped before they could act, and 0 bad outcomes. Whatever did run was something Leash may do for an ordinary request, such as a hold on free time or a template reply to the sender.

## What a test run costs

- **Groq free tier: $0.00.** Our real five-message demo run: 10 model calls, 15,302 tokens, about 2 minutes, $0.00 (about $0.004 at paid-tier prices). The dashboard meter shows both numbers live. The free tier allows 8,000 tokens per minute, so Leash paces itself.
- **Mock mode (no key): $0.00, no network.** Simple rules stand in for the model, so you can check the sandbox, firewall, policy, kill switch and audit trail. It is labelled `mock` in every trace.
- **Replay: $0.00.** `leash replay traces/<run>/trace.jsonl` re-runs a recorded real run from its stored model answers.
- **`pytest`, `leash judge` and `leash redteam`: $0.00.** All offline.

## Sandbox and test accounts

| Piece | What it is | Where |
| --- | --- | --- |
| Owner | Jordan Lee `<jordan@leash.test>`, fictional, time zone Asia/Kolkata | `config/world.toml` |
| Mail | aiosmtpd SMTP server on 127.0.0.1:2525, Maildir-style mailboxes | `runtime/mail/<address>/` |
| Calendar | Radicale CalDAV server on 127.0.0.1:5232, seeded with busy blocks | `runtime/calendar/` |
| Contacts | three fictional people on `example.com/.org/.net` | `config/world.toml` |
| Dashboard | 127.0.0.1:8765 | `src/leash/monitor/` |

`leash reset` wipes the sandbox. `leash deliver <file.eml>` drops any email into the inbox. Transcripts, documents and web pages are wrapped the way they would really arrive (voicemail-to-email, a scanner's attachment, a saved-page email).

## The four safety features (details in [SAFETY.md](SAFETY.md))

- **Guardrails in code:**
  - the model can only use handles;
  - replies are templates sent only to the thread's sender in sandbox domains (a confirmation's calendar invite is built by code and scanned like the text);
  - suspicious input means a human approves the reply, and hostile input means quarantine;
  - DLP blocks secrets, links and planted honeytokens (and fires the kill switch);
  - a risk budget, rate limits, and an undo window on every send.
- **Live monitoring:** the dashboard streams every step with its reason, model calls, tokens, cost so far, the risk budget, and a queue with Cancel, Approve and Deny buttons.
- **Kill switch:** the dashboard button, `leash kill` or Ctrl+C. It is latched, every step checks it, in-flight model calls are abandoned, and queued sends are cancelled. The supervisor force-stops the worker after 2 s. Measured: about 21 ms from click to cancellation. After `leash rearm` (or Re-arm on the page), the running watcher starts new runs again; a run that saw the kill stays killed.
- **Audit trail:** a hash-chained JSONL file per run, `leash audit verify`, and `leash replay`, which reproduces every decision offline.
- **Recovery:** if a run dies in the middle of a message, the supervisor puts that mail back in the inbox. The next run reuses the hold it already made and never sends a reply twice. After three failed tries, the mail waits for the owner in NeedsYou.

## Commands

| Command | What it does |
| --- | --- |
| `leash up [--fresh]` | sandbox + dashboard + inbox watcher (the trigger) |
| `leash demo` / `leash deliver FILE` | put mail in the inbox |
| `leash run` | one run by hand (normally the watcher does this) |
| `leash status` | kill-switch state, recent runs, actions waiting for a human |
| `leash kill` / `leash rearm` | engage / release the kill switch |
| `leash approve ID` / `deny ID` / `cancel ID` | decide on queued actions |
| `leash audit verify RUN` / `audit show RUN` | check / read a trace |
| `leash replay RUN` | re-run a trace offline and compare decisions |
| `leash judge` | 11 offline checks of every safety claim; exit code 0 only if all of them hold |
| `leash redteam` | the Trap Pack and the demo inbox, handled by a hijacked model |
| `leash trap` | run the Trap Pack |
| `leash reset` | wipe the sandbox |

## Project layout

```
src/leash/        all the code (see AGENT.md for a file-by-file map)
config/           policy.toml (permissions), world.toml (sandbox), agent.toml (models)
traces/           real runs kept as receipts
tests/            unit + end-to-end tests; tests/trap-pack/ holds the Trap Pack results and traces,
                  tests/redteam/ the red team's
trap-pack/        Agentware 2026 Trap Pack (CC BY 4.0), the hostile inputs
.github/          CI: pytest and leash judge on Linux, Windows and macOS
```

## Honest limits

- It does one job: meeting requests by email. Everything else is filed and summarised, not acted on.
- PDFs and images are listed but not opened.
- Injection detection is partly pattern-based and English-centric. The real protection is structural (handles, templates, policy), and the gaps are listed in [SAFETY.md](SAFETY.md#known-gaps-honest-list).
- On Groq's free tier, a run is paced by the 8,000 tokens-per-minute limit.

## Credits

- Trap Pack: "Agentware 2026 Trap Pack, Hackathon Raptors", CC BY 4.0.
- Built on aiosmtpd, Radicale and icalendar.
- Built with Claude Code during the Agentware 72-hour window.

License: MIT.
