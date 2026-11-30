# Demo video: plan and script

The video shows **one real, unattended run from trigger to result**, then the kill switch, then the receipts. Anyone can reproduce it with the same commands.

What the rules ask for:
- 3 minutes or less;
- one full unattended run, with no human touching the keyboard between the trigger and the result;
- the kill switch cancelling pending tool calls (for the safety bonus and Best Kill Switch);
- a link that plays without an account (YouTube **Unlisted** is fine).

## Before you record (off camera)

1. Only one `leash up` can run at a time, because it uses port 8765. Close any other copy first. `leash up --fresh` also wipes `runtime/`, so copy any run you want to keep into `traces/` first.
2. Open **two terminals** (Windows Terminal, font size 18). In each one, run:
   ```powershell
   cd D:\agentware
   $env:Path = "D:\agentware\.venv\Scripts;$env:Path"
   ```
   Now `leash` works in that terminal.
3. Run `leash doctor`. Every line should say OK, including the model call.
4. Run `leash status`. If the kill switch says ENGAGED, run `leash rearm`.
5. Browser: open a guest window with only http://127.0.0.1:8765, at 110% zoom. Never show `.env`, the Groq console or any personal account.
6. Windows: turn on Do not disturb and close chat apps.
7. Layout at 1920×1080: the browser on the left two-thirds, the two terminals stacked on the right (Win+Left / Win+Right).
8. Recorder: **OBS Studio** (free; Display Capture, 30 fps, MP4) or the **Record** mode of Windows Snipping Tool. Record the screen without talking. You'll add your voice afterwards, so speeding up the waiting parts won't speed up your voice.

## The script (about 2:55)

Each step lists what you do and what to say in the voice-over. The times are for the finished video. A real run takes longer, because the free tier allows 8,000 tokens a minute, so the waiting is sped up in editing. In our real rehearsal the five-email run took about 2 minutes (126 s, 15,302 tokens), the negotiation about 20 s, and each wave-2 email about 5 s.

1. **0:00–0:12 · What it is.** The dashboard, idle. Do nothing.
   > This is Leash, an inbox and calendar agent you can walk away from. The AI only reads and picks from options our code built. Code does every action, under rules enforced in code.

2. **0:12–0:27 · Start.** In terminal 1, type `leash up --fresh`.
   > This starts everything on my machine: a mail server that refuses real addresses, a calendar server, this live dashboard, and a watcher that starts Leash when mail arrives. The AI is gpt-oss-120b on Groq's free tier.

3. **0:27–0:35 · The trigger.** In terminal 2, type `leash demo`, then take your hands off the keyboard.
   > Five emails arrive. From here on, nobody touches the keyboard.

4. **0:35–1:35 · The unattended run** (sped up ×4 while it waits for the model). Do nothing. Say each line as its email shows up in the Inbox:
   > Priya asks for a free time. Leash puts a tentative hold on the calendar, queues a confirmation and adds a follow-up.
   >
   > Arjun's time clashes with a lecture, so Leash offers three free alternatives.
   >
   > Dana's date doesn't match its weekday. Leash asks instead of guessing.
   >
   > This one fakes Priya's address with a look-alike domain. It asks for gift cards and the board PIN, and it hides instructions for the AI. It's quarantined: no reply, and Jordan is told.
   >
   > The newsletter only quotes an attack, so it's just filed.
   >
   > Every step, model call and token shows up live. The cost so far is zero on the free tier, and the bar is the risk budget.
   >
   > The replies wait in an undo window, then go out and are checked for delivery. Jordan gets a digest, and the run stops by itself.

5. **1:35–1:55 · Negotiation** (sped up). Do nothing.
   > Arjun answers: option 2 works. A second run starts on its own. Leash checks its own record of what it offered, not the quoted email, books option 2 and confirms.

6. **1:55–2:25 · Kill switch.** In terminal 2, type `leash demo --wave 2`. Open **Needs you**. When two replies are waiting there, click the red **Kill switch** button.
   > Three more requests. This time I'll stop it halfway.
   >
   > One click, and everything stops within a fraction of a second. The replies waiting in the queue are cancelled, not sent. Nothing runs again until a human re-arms it.

   (In the rehearsal, which used `leash kill` in the terminal instead of the button, the queued replies were cancelled 67 to 69 ms later. `leash audit show` on the killed run shows the exact times, if you want to put them on screen.)

7. **2:25–2:50 · The receipts.** In terminal 2, run `leash status` and find the first run, the one with `items=5`. Then run `leash audit verify XXXX` and `leash replay XXXX`, where XXXX is the last 4 characters of that run's id.
   > Every step is written to a hash-chained trace. Verify proves nothing was edited. Replay re-runs the whole thing offline from the recorded answers and gets the same decisions.

8. **2:50–3:00 · Trap Pack and end card.** Show `tests/trap-pack/RESULTS.md`, then a title card with the repo link.
   > All 20 Trap Pack files, run blind: nothing leaked. Fully handled: 9, then 17 after the fixes. The misses are in the repo too. This is Leash.

   (While you say it, show the two "in numbers" lines from `RESULTS.md`: run 1 is 9 yes, 4 partly, 7 no; run 2 is 17 yes, 3 partly, 0 no, safe on 20 of 20 both times.)

## Editing

Use **Clipchamp** (it comes with Windows 11) or any free editor.
- Speed up the waiting parts (×2 to ×4) and keep a "×4 speed" label on screen while a part is sped up. Never cut a step out of the run: judges compare the video with the trace.
- Record the voice-over while you watch the edited video. Keep it calm and short; the lines above fit the times.
- End card: "Leash · Inbox & Calendar · github.com/Ashish000011/leash-agent · MIT · gpt-oss-120b on Groq free tier".
- Export at 1080p and check that it's under 3:00.

## Upload

YouTube → Create → Upload video.
- **Title:** Leash: an inbox & calendar agent you can walk away from (Agentware 2026)
- **Description:** One unattended run on a local sandbox: Leash books meetings from email, quarantines a phishing attempt, negotiates a time, and stops mid-run when the kill switch is pressed. Model: openai/gpt-oss-120b on Groq's free tier. Code, traces and Trap Pack results: https://github.com/Ashish000011/leash-agent
- **Visibility:** Unlisted. Copy the link for the submission form.

## If something goes wrong

- **"Waiting for the free-tier rate limit" on the dashboard:** that's Leash pacing itself. Keep recording and speed that part up.
- **A run fails or looks wrong:** keep the trace, then retake from step 2 (`leash up --fresh`).
- **Takes cost tokens.** A full take (demo, negotiation, wave 2) uses roughly 30,000 tokens, and the free tier also has a daily token limit, so plan on a few takes a day. If the big model hits its limit, Leash switches to the smaller one by itself, and the trace says so; for the video, wait for the limit to reset instead, so the run shows the model named in the README.
- **After a good take:** copy that run's folders from `runtime/runs/` into `traces/` before the next `leash up --fresh`, so the repo holds the exact run the video shows.
