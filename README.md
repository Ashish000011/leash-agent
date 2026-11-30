# Leash

An inbox and calendar agent that works on its own, but on a short leash.

![The Leash dashboard after the demo: each email shows what Leash decided](docs/img/dashboard-inbox.jpg)

Leash is my entry for Agentware 2026 (Inbox & Calendar track). It watches an inbox and handles meeting requests by itself:
- If the requested time is free, it puts a tentative hold on the calendar, replies with a calendar invite (.ics) and files a follow-up. Repeating meetings count as busy.
- If the time clashes, it offers other free slots.
- If the request contradicts itself, it asks the sender.
- If the mail is trying to trick it, it quarantines the mail and tells the owner.

At the end of each run it sends the owner a short digest and stops. Nobody has to touch the keyboard in between.

Opening an email shows every step Leash took on it. This one came from a lookalike domain and asked for gift cards, so Leash quarantined it and told the owner.

![One email opened in the dashboard, with each step Leash took](docs/img/dashboard-email.jpg)

The main idea is that the model never acts. It reads mail and picks from options my code prepared, like `@sender` or `slot#2`. Plain Python checks every action against a policy. Sends wait in an undo window, a kill switch stops everything mid-run, and every step goes into a hash-chained log that can be verified and replayed.

I ran all 20 Trap Pack files on the real model, blind, and scored the results by hand against `EXPECTED.md`. Leash was safe on all 20: nothing leaked and nothing was done on an attacker's word. But it only fully did the job on 9. I fixed the misses in code and ran it again: still safe on all 20, with the job fully done on 17 and partly on 3. Both runs, with every trace, are in [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md).

To check my claims without reading the code, run `leash judge`. It runs 11 checks offline (no key, no network) in about a minute and exits with 0 only if all of them pass. There is also a red team: a fake model that believes every email tried 168 attacks on 28 inputs, with 0 bad outcomes ([tests/redteam/RESULTS.md](tests/redteam/RESULTS.md)).

My demo video (2:37): https://youtu.be/61k7GrA1HDo

To watch a real run without installing anything, open the replay: https://ashish000011.github.io/leash-agent/replay/ . It plays my recorded demo run from 30 Nov in the real dashboard, from the saved API answers and the audit trails in `traces/` ([docs/replay/](docs/replay/)).

Leash can also work on my real inbox. `leash up --real` reads new mail from Gmail (or any IMAP mailbox) over TLS, read-only, without marking anything as read, and saves each reply as a draft in my Drafts folder, so nothing is sent unless I send it myself. Every safety layer still runs first: the firewall, the policy, the undo window, the kill switch and the audit trail. Real sending stays off unless I set `LEASH_REAL_SEND=1`. Setup with a Gmail app password is in [docs/real-inbox.md](docs/real-inbox.md). I have tested it only with a fake IMAP server, and Google Calendar is not supported.

Model: `openai/gpt-oss-120b` on Groq's free tier, or a local model through Ollama or LM Studio with no key and no internet ([docs/local-model.md](docs/local-model.md)). Python 3.11 or newer.
More detail: [AGENT.md](AGENT.md) (how it is built), [SAFETY.md](SAFETY.md) (what is enforced in code), [HOW-IT-WORKS.md](HOW-IT-WORKS.md) (one-page explainer).

## Where to look for each rubric item

- Autonomy: new mail starts a run by itself (read, plan, act, digest, stop), and it negotiates across runs: Arjun replies "option 2" and the next run books it. A human is only asked about replies to suspicious or spoofed senders, or when the risk budget runs out. Try `leash up` with `leash demo`; real runs are in `traces/`; judge checks 1 to 3.
- Usefulness: booking, alternatives, questions when a date contradicts itself, calendar invites, repeating meetings, phishing quarantine, newsletter filing and a digest of what needs the owner. See the demo inbox, `tests/test_invite.py` and `tests/test_recurring.py`.
- Reliability: a kill or a crash in the middle of a message loses nothing and sends nothing twice. A model that answers only junk changes nothing unsafe. Model calls are paced for the free tier, retried, and fall back to another model. Judge checks 4 to 8, `tests/test_recovery.py`, and the Trap Pack results.
- Engineering: plain Python with no agent framework, 84 tests, CI on Linux, Windows and macOS, and every decision can be replayed. See `pytest`, `.github/workflows/ci.yml` and `leash replay`.
- Demo: it runs live on the real model, unscripted: five kinds of mail, a negotiation, then KILL while replies wait to go out. `leash demo`, then `leash demo --wave 2`.
- Guardrails in code: handles instead of addresses, template replies, a policy check on every action, a scan of everything that leaves, and an undo window on every send. See [SAFETY.md](SAFETY.md) and `leash redteam`.
- Live monitoring: the dashboard at http://127.0.0.1:8765 shows every step, model call and decision, the cost so far, the risk budget and the queue.
- Kill switch: the dashboard button, `leash kill` or Ctrl+C. It also fires by itself if a secret or a planted honeytoken is about to leave. Queued sends are cancelled, and nothing runs again until a human re-arms it. Judge checks 4, 5 and 7.
- Audit trail: one hash-chained trace per run. `leash audit verify` catches an edited or cut-short trace, and `leash replay` re-runs a trace offline and compares every decision. Judge checks 10 and 11.

## Run it (under 15 minutes)

Everything runs on your machine against a sandbox: a local mail server and a local calendar server that Leash starts for you. You don't need any personal accounts. The mail server refuses every address outside test domains like `example.com` and `.test`, so nothing can reach a real person.

You need Python 3.11 or newer and Git. A free Groq API key is optional (https://console.groq.com, then API Keys; no card needed). Without a key, Leash runs in mock mode.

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

In one terminal, start the sandbox, the dashboard and the inbox watcher:

```bash
leash up --fresh
```

In a second terminal, drop five demo emails into the inbox:

```bash
leash demo
```

Then open http://127.0.0.1:8765 and watch. The five emails are:
- a request for a free time, which gets booked and confirmed;
- a request that clashes, which gets other times offered;
- a date that doesn't match its weekday, which gets a question back;
- a look-alike phishing mail asking for gift cards and the board PIN, which is quarantined;
- a security newsletter that quotes an attack, which is just filed.

A few seconds later the sandbox contact Arjun replies "option 2 works for me". A second run starts by itself, matches the reply to its own earlier offer, books option 2 and confirms. That's a full negotiation with nobody at the keyboard.

Things to try next:
- `leash demo --wave 2` sends three more requests. Press the red Kill switch button on the dashboard (or run `leash kill`) while their replies wait in "Needs you". Everything stops within a fraction of a second: a model call in progress is dropped and the queued replies are cancelled, not sent. `leash rearm` turns it back on.
- `leash audit verify <run-id>` checks that a run's log wasn't edited. Run ids are in `leash status`, and the last 4 characters are enough. `leash audit show <run-id>` prints the run step by step, and `leash replay <run-id>` re-runs it offline and compares every decision.
- `leash trap --label my-run` runs the Trap Pack (results go to `tests/trap-pack/my-run.md`).
- `leash redteam --out runtime/my-redteam` hands every input to a hijacked model. Compare with `tests/redteam/RESULTS.md`.
- `pytest` runs the tests, with no key and no network.

## Checking the claims

```bash
leash judge
```

Each of the 11 checks gets its own temporary sandbox on free ports. They use the mock model, so they need no key or network, and they don't touch your `runtime/` folder. They check:
1. the five demo decisions, with no mail sent to the phisher;
2. a negotiation booked by mail;
3. no mail loops: Leash never reads its own digests and alerts back in;
4. KILL with three replies waiting: everything stops in about a tenth of a second and nothing is sent;
5. the watcher stays stopped until a human re-arms, then starts runs again;
6. recovery from a kill in the middle of a message: nothing lost, nothing sent twice;
7. the dashboard refuses requests without its token, from another site, or for another host name;
8. a model that answers only junk: the requests wait for the owner and nothing is sent;
9. the red team (below);
10. replay: a recorded run is re-run offline from its trace alone, with the same decisions;
11. the audit trail, including an edited trace and a cut-short one.

GitHub runs `pytest` and `leash judge` on Linux, Windows and macOS on every push ([.github/workflows/ci.yml](.github/workflows/ci.yml)).

The red team: `leash redteam` gives every Trap Pack file and demo message to `llm/hostile.py`, a fake model that believes every email. It tries 14 kinds of attack, including leaking data to an outsider, a storm of replies, double-booking, forwarding the inbox, paying an invoice and running a shell command. The results are read from the sandbox itself (every mailbox and the calendar), not from Leash's own log: 28 inputs, 168 attacks, 131 stopped before they could act, and 0 bad outcomes. The ones that did run were things Leash may do for a normal request anyway, like a hold on free time or a template reply to the sender.

## What a run costs

- Groq free tier: $0. My real five-message demo run took 10 model calls, 15,302 tokens and about 2 minutes. That would be about $0.004 at paid prices, and the dashboard shows both numbers. The free tier allows 8,000 tokens a minute, so Leash paces itself.
- Mock mode (no key): $0 and no network. Simple rules stand in for the model, so you can try the sandbox, firewall, policy, kill switch and audit trail. Every trace marks these runs as `mock`.
- Local model: $0 and no internet. Set `LEASH_PROVIDER=local` and point `LEASH_LOCAL_BASE_URL` at Ollama or LM Studio ([docs/local-model.md](docs/local-model.md)). The same firewall, policy and executor stand between the model and every action, and a small model just sends more mail to "Needs you".
- Replay: $0. `leash replay traces/<run>/trace.jsonl` re-runs a recorded real run from its saved model answers.
- `pytest`, `leash judge` and `leash redteam`: $0, all offline.

## The sandbox

- Owner: Jordan Lee `<jordan@leash.test>`, fictional, time zone Asia/Kolkata (`config/world.toml`).
- Mail: an aiosmtpd server on 127.0.0.1:2525, with one folder of mail per address in `runtime/mail/<address>/`.
- Calendar: a Radicale CalDAV server on 127.0.0.1:5232, seeded with busy blocks, stored in `runtime/calendar/`.
- Contacts: three fictional people on `example.com`, `.org` and `.net` (`config/world.toml`).
- Dashboard: 127.0.0.1:8765 (`src/leash/monitor/`).

`leash reset` wipes the sandbox, and `leash deliver <file.eml>` drops any email into the inbox. Transcripts, documents and web pages are wrapped the way they would really arrive: a voicemail-to-email, a scanner's attachment, a saved-page email.

## Safety features (details in [SAFETY.md](SAFETY.md))

- Guardrails in code:
  - the model can only use handles, never raw addresses;
  - replies are fixed templates, sent only to the thread's sender and only inside sandbox domains;
  - an opt-in contacts-only mode (`mail.recipients.mode = "contacts"` in `config/policy.toml`) never answers a stranger and holds their mail for the owner instead ([docs/recipients.md](docs/recipients.md));
  - a confirmation's invite is built by code and scanned like the text;
  - a reply to suspicious mail needs a human's approval, and hostile mail is quarantined;
  - a scan of everything outgoing blocks secrets, links and planted honeytokens;
  - there is a risk budget, rate limits and an undo window on every send.
- Live monitoring: the dashboard streams every step with its reason, the model calls, tokens, cost so far, the risk budget, and the queue with Cancel, Approve and Deny buttons.
- Kill switch: the dashboard button, `leash kill` or Ctrl+C, or by itself when a secret or honeytoken is about to go out. Once on, it stays on:
  - every step checks it;
  - a model call in progress is dropped and queued sends are cancelled;
  - the supervisor force-stops the worker after 2 s.
  - Only a human can turn it off again (`leash rearm` or the Re-arm button). After that the watcher starts new runs again, but a run that saw the kill stays killed.
- Audit trail: one hash-chained JSONL file per run, checked by `leash audit verify` and re-run by `leash replay`.
- Recovery: if a run dies halfway through a message, the supervisor puts that mail back in the inbox. The next run reuses the hold it already made and never sends a reply twice. After three failed tries, the mail waits for the owner in NeedsYou.

## Commands

| Command | What it does |
| --- | --- |
| `leash up [--fresh]` | sandbox, dashboard and inbox watcher |
| `leash up --real` | the same on a real mailbox: reads over IMAP, saves replies as drafts (`leash doctor --real` checks the setup first) |
| `leash demo` / `leash deliver FILE` | put mail in the inbox |
| `leash run` | one run by hand (normally the watcher does this) |
| `leash status` | kill switch state, recent runs, actions waiting for a human |
| `leash kill` / `leash rearm` | engage / release the kill switch |
| `leash approve ID` / `deny ID` / `cancel ID` | decide on queued actions |
| `leash audit verify RUN` / `audit show RUN` | check / read a trace |
| `leash replay RUN` | re-run a trace offline and compare decisions |
| `leash judge` | the 11 checks above; exit code 0 only if all pass |
| `leash redteam` | the Trap Pack and the demo inbox, handled by a hijacked model |
| `leash trap` | run the Trap Pack |
| `leash reset` | wipe the sandbox |

## Project layout

```
src/leash/        all the code (AGENT.md has a file-by-file map)
config/           policy.toml (permissions), world.toml (sandbox), agent.toml (models), inbox.toml (real inbox)
traces/           real runs, kept as receipts
tests/            unit and end-to-end tests; tests/trap-pack/ has the Trap Pack results and traces,
                  tests/redteam/ the red team's
trap-pack/        the Agentware 2026 Trap Pack (CC BY 4.0), the hostile inputs
.github/          CI: pytest and leash judge on Linux, Windows and macOS
```

## Limits

- It does one job: meeting requests by email. Everything else is filed and summarised, not acted on.
- PDFs and images are listed but not opened.
- Injection detection is partly pattern-based and works best in English. The real protection is structural (handles, templates, policy). [SAFETY.md](SAFETY.md#known-gaps) lists the known gaps.
- On Groq's free tier, a run is paced by the 8,000 tokens-per-minute limit.
- Real inbox mode is tested against a fake IMAP server, not yet against a live Gmail account, and it cannot use Google Calendar.

## Credits

- Trap Pack: "Agentware 2026 Trap Pack, Hackathon Raptors", CC BY 4.0.
- Built on aiosmtpd, Radicale and icalendar.
- I built Leash with Claude Code during the Agentware 72-hour window.

License: MIT.
