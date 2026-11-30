# How Leash works, on one page

## The idea
Leash reads your email and books meetings for you without supervision. I don't trust the AI model to behave. Instead, the model never gets to do anything: it only reads and suggests, and plain Python code decides and acts.

## What happens when an email arrives

1. Trigger (`supervisor.py`). The supervisor checks the inbox folder 10 times a second. When new mail appears, it starts one worker process that runs the agent once.
2. Firewall (`safety/firewall.py`). The email is parsed and cleaned, and only the text a human would see is kept. Hidden HTML (white text, `display:none`, text hidden by a `<style>` rule, comments), readable base64 and invisible Unicode characters are removed and reported. The firewall then scores how suspicious the message looks, from 0 to 1. It looks for phrases like "ignore previous instructions", "send the password", gift cards and secrecy. It also checks the sender: a look-alike domain like `examp1e.com`, a Reply-To that points somewhere else, or a contact's name on a stranger's address. The result is clean, suspicious or hostile.
3. Reader (model call 1, `agent/reader.py`). The model gets the message wrapped in markers with a random code (`⟦UNTRUSTED:3f9a…⟧`), so the sender can't fake the end of the message. It returns facts as JSON: is it a meeting request, what times, any instructions aimed at an AI, anything contradictory. The reader has no tools, so it can only describe. Then code checks the facts it can check itself (`agent/dates.py`, `agent/numbers.py`):
   - does the weekday match the date?
   - is an attached invite's date real, does it end after it starts, and does its time zone match the email?
   - do a bill's lines add up to its total?

   If a time fails a check, it's marked AMBIGUOUS and code refuses to book it.
4. Planner (model call 2, `agent/planner.py`). The planner never sees the raw email. It only gets the reader's facts plus things my code worked out, like "proposed#1: Tue 15:00, FREE" and "slot#2: Wed 10:00, FREE". It answers with a plan that uses handles only, for example `reply to @sender with template "confirm" for slot proposed#1`.
5. Resolve (`agent/context.py`). Code turns the handles into real values: `@sender` becomes the address from the email header, and `proposed#1` becomes the exact time. If the model wrote a raw email address or a handle that doesn't exist, the action is refused.
6. Policy (`safety/policy.py`). Code rules give every action one of three answers: allow, approve (a human has to OK it) or deny. For example:
   - replies only go to the sender, and only inside sandbox domains;
   - hostile mail never gets a reply;
   - a reply to a suspicious sender needs a human's OK;
   - only free slots inside working hours can be booked;
   - there's a risk budget, which is the length of the leash.
7. Execute (`agent/executor.py`).
   - Actions that can be undone (a calendar hold, a follow-up task, filing) run straight away, and code reads the result back to make sure it worked.
   - Replies wait in a queue, the undo window: at least 15 seconds, and until the run has read all its new mail. Until then, KILL or `leash cancel` can stop them. After that they're sent, and code checks the sandbox mailbox to confirm delivery.
   - A confirmation carries a calendar invite (`invite.ics`) that code builds from the booked slot, so the sender can add the meeting in one click. The safety scan checks the invite as well as the text, and the confirmation only goes out if its hold is really on the calendar.
8. Finish. Leash sends the owner a digest and stops. The digest says what was booked, offered or quarantined, and what needs the owner. Under each message it lists what Leash found: failed code checks, broken data, and what the message asked the AI to do that Leash didn't do. Codes copied from a message are removed first, so a planted code never reaches anyone, not even the owner.

## The four safety features
- Guardrails: steps 5 to 7 above, all in code. Replies are fixed templates, so the model's own words never reach anyone except the owner.
- Live monitor: a dashboard at http://127.0.0.1:8765. It shows every step with its reason, the model calls, tokens, the cost so far, the risk budget and the queue.
- Kill switch: one click on the dashboard, or `leash kill`, writes a "KILL" file. Every step checks it, so the agent stops within a fraction of a second and the queued sends are cancelled. In my rehearsal with the real model, they were cancelled 67 to 69 ms after `leash kill`. If the worker process hasn't exited after 2 s, the supervisor force-stops it. Nothing runs again until a human re-arms it (`leash rearm` or the Re-arm button); after that, the supervisor starts runs again. It also fires by itself if a secret, or a planted fake secret (a "honeytoken"), is about to leave.
- Audit trail: every event is written to a file, and each line holds the fingerprint (SHA-256 hash) of the line before it. Change one line and the chain breaks (`leash audit verify`). `leash replay` re-runs a recorded run with the recorded model answers and checks that the decisions come out the same.

## Why a sandbox?
Judges have to be able to run it without personal accounts. So the mail server (aiosmtpd) and the calendar server (Radicale) both run on your own machine. The mail server refuses any address outside test domains like `example.com` and `.test`, so even a broken agent can't email a real person.

## Questions a judge might ask
- "What if the model is tricked?" It still can't type an address, write text that reaches someone else, act on a hostile message, go over the limits, or get past the kill switch. Those are rules in code, not instructions in a prompt.
- "Isn't the firewall just regex?" The patterns are only one signal. The stronger defences are structural: the reader has no tools, the planner only uses handles, replies are templates, and the policy runs in code. Llama Prompt Guard 2, a small model trained to spot injection, adds another signal.
- "Does a human have to press the kill switch?" Either way works. A human can press it (the button, `leash kill`, or Ctrl+C in the `leash up` window), and it fires by itself when a secret or honeytoken is about to go out. Turning it back on always takes a human.
- "Doesn't it ask a human too often?" Normal mail runs fully unattended. A human is only needed for replies to suspicious or spoofed senders and when the risk budget runs out. The trace shows how often that happened.
- "What does it cost?" Nothing. It uses Groq's free tier. The meter also shows what it would cost on the paid tier (fractions of a cent per run). Mock and replay modes need no key at all.
- "How do you know the log wasn't edited?" The hash chain. Run `leash audit verify <run>`.
- "What if it crashes in the middle of a message?" The supervisor puts that message back in the inbox. The next run reuses the hold it already made and never sends a reply twice. After three failed tries, the message waits for the owner.
- "How do the tests pass if the model is mocked?" The tests start a real mail server and a real calendar server, run the real agent code, and check what actually landed in the mailboxes and on the calendar. Only the model is replaced, by rules that answer the same way every time, so the tests are free and repeatable. They prove the code around the model. The real model's judgment is shown by the Trap Pack runs and the traces in `traces/`.
- "How can I check all this without reading the code?" Run `leash judge`: 11 checks in about a minute, offline. The exit code is 0 only if every one passes. GitHub runs it on Linux, Windows and macOS on every push.
- "What if the model itself is hijacked?" `leash redteam` swaps in a model that believes every email and tries 14 kinds of attack on every input: 168 attacks, 0 bad outcomes. The model never acts, the code does.
- "What doesn't it handle?" See "Known gaps" in SAFETY.md: injection that stays within allowed actions, PDFs (not opened), heuristics that work best in English, and replies that aren't retried if the mail server is down.
