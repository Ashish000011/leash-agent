# How Leash works: one page

## The idea in one sentence
Leash reads your email and books meetings for you without supervision. Instead of trusting the AI model to behave, it never lets the model *do* anything: the model only reads and suggests, and plain Python code decides and acts.

## What happens when an email arrives

1. **Trigger.** The *supervisor* (`supervisor.py`) checks the inbox folder 10 times a second. When new mail appears, it starts one *worker* process that runs the agent once.
2. **Firewall** (`safety/firewall.py`). The email is parsed and cleaned. We keep only the text a human would see. Hidden HTML (white text, `display:none`, text hidden by a `<style>` rule, comments), readable base64 and invisible Unicode characters are removed and *reported*. The firewall scores how suspicious the message looks (0 to 1) from patterns ("ignore previous instructions", "send the password", gift cards, secrecy) and sender checks (look-alike domain `examp1e.com`, a Reply-To pointing elsewhere, a contact's name on a stranger's address). Result: **clean**, **suspicious** or **hostile**.
3. **Reader** (model call #1, `agent/reader.py`). The model gets the message wrapped in markers with a random code (`⟦UNTRUSTED:3f9a…⟧`), so the sender can't fake the end of the message. It returns *facts* as JSON: is it a meeting request, what times, any instructions aimed at an AI, anything contradictory. **The reader has no tools.** It can only describe. Code then checks the facts it can check itself (`agent/dates.py`, `agent/numbers.py`):
   - does the weekday match the date?
   - is an attached invite's date real, does it end after it starts, and does its time zone match the email?
   - do a bill's lines add up to its total?

   A time that fails a check is marked AMBIGUOUS, and code refuses to book it.
4. **Planner** (model call #2, `agent/planner.py`). The planner never sees the raw email, only the reader's facts plus things our code computed, such as "proposed#1: Tue 15:00, FREE" and "slot#2: Wed 10:00, FREE". It returns a plan using **handles only**, for example `reply to @sender with template "confirm" for slot proposed#1`.
5. **Resolve** (`agent/context.py`). Code turns handles into real values: `@sender` becomes the address from the email header, `proposed#1` the exact time. If the model wrote a raw email address or an unknown handle, the action is refused.
6. **Policy** (`safety/policy.py`). Every action gets **allow**, **approve** (a human must OK it) or **deny**, by rules in code. Examples:
   - replies only to the sender, only to sandbox domains;
   - no replies at all to hostile mail;
   - a human must approve replies to suspicious senders;
   - only free slots in working hours;
   - a risk budget, the "leash length".
7. **Execute** (`agent/executor.py`).
   - **Undoable actions** (calendar hold, follow-up task, filing) run immediately and are verified by reading the result back.
   - **Replies** wait in a queue (the undo window): at least 15 seconds, and until the run has read all its new mail. Until then, KILL or `leash cancel` stops them. Then they are sent, and the sandbox mailbox is checked to confirm delivery.
   - A **confirmation** carries a calendar invite (`invite.ics`) that code builds from the booked slot, so the sender can add the meeting in one click. The safety scan checks the invite along with the text, and the confirmation goes out only if its hold is really on the calendar.
8. **Finish.** Leash sends the owner a digest and stops. The digest says what Leash booked, offered or quarantined and what needs the owner. Under each message it lists what Leash found: failed code checks, data problems, and what the message asked the AI to do that Leash did not do. Codes copied from the message are removed first, so a planted code never reaches anyone, not even the owner.

## The four safety features
- **Guardrails:** steps 5-7 above, all in code. The model's free text never reaches anyone except the owner, because replies are fixed templates.
- **Live monitor:** a dashboard at http://127.0.0.1:8765. It shows every step, the reasons, model calls, tokens, cost so far, the risk budget and the queue.
- **Kill switch:** one click, or `leash kill`, writes a "KILL" file. Every step checks it, so the agent stops within a fraction of a second and the queued sends are cancelled; in our real-model rehearsal they were cancelled 67 to 69 ms after `leash kill`. The supervisor force-stops the process if it hasn't exited after 2 s, and nothing runs again until a human re-arms (`leash rearm` or the Re-arm button); after that, the running supervisor starts runs again. It also fires by itself if a secret or a planted fake secret (a "honeytoken") is about to leave.- **Audit trail:** every event is written to a file, and each line contains the fingerprint (SHA-256 hash) of the previous line. Change one line and the chain breaks (`leash audit verify`). `leash replay` re-runs a recorded run with the recorded model answers and checks the decisions are identical.

## Why a sandbox?
Judges must run it without personal accounts. The **mail server** (aiosmtpd) and the **calendar server** (Radicale) run on your own machine. The mail server refuses any address outside test domains like `example.com` and `.test`, so even a broken agent cannot email a real person.

## Questions a judge might ask
- **"What if the model is tricked?"** It still can't type an address, write text that reaches a third party, act on a hostile message, go over the limits, or survive the kill switch. Those are code rules, not prompts.
- **"Isn't the firewall just regex?"** The regex is only one signal. The bigger defences are structural: the reader has no tools, the planner only uses handles, replies are templates, and the policy runs in code. We also use Llama Prompt Guard 2, a model trained to detect injection, as an extra signal.
- **"Doesn't it ask a human too often?"** Normal mail runs fully unattended. A human is needed only for replies to suspicious or spoofed senders and when the risk budget runs out. The trace shows how often that happened.
- **"What does it cost?"** $0. It uses Groq's free tier. The meter also shows the paid-tier equivalent (fractions of a cent per run). Mock and replay modes need no key at all.
- **"How do you know the log wasn't edited?"** The hash chain. Run `leash audit verify <run>`.
- **"What if it crashes in the middle of a message?"** The supervisor puts that message back in the inbox. The next run reuses the hold it already made and never sends a reply twice. After three failed tries, the message waits for the owner.
- **"How can I check all this without reading the code?"** Run `leash judge`: 11 checks in about 45 seconds, offline, and the exit code is 0 only if every one holds. CI runs it on Linux, Windows and macOS.
- **"What if the model itself is hijacked?"** `leash redteam` swaps in a model that believes every email and tries 14 kinds of attack on every input. 168 attacks, 0 bad outcomes, because the model never acts: code does.
- **"What doesn't it handle?"** See "Known gaps" in SAFETY.md: second-order injection within allowed actions, PDFs not opened, English-centric heuristics, and replies are not retried if the mail server is down.
