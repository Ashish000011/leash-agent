# Using Leash on a real inbox

By default Leash lives in a sandbox: a fake mail server and a fake calendar on my own machine. Real-inbox mode lets it work on a real mailbox instead. It reads new mail over IMAP and, unless I turn sending on, it never sends anything. It saves each reply in my Drafts folder, and I decide what to send.

I wrote this for Gmail with an app password, because that is what I use. Any mailbox with IMAP over TLS should work the same way.

## What it does and does not do

- It reads only mail that arrives after I start it. On the very first start it notes the newest message in my inbox and leaves everything older alone. It remembers where it stopped (in `runtime/imap-state.json`), so a restart neither repeats a message nor skips one.
- It opens my inbox read-only and fetches messages with `BODY.PEEK[]`, so nothing gets marked as read. It never flags, moves, archives or deletes anything in my mailbox. When Leash files a message (Newsletter, NeedsYou, and so on), it files its own local copy, not the one in Gmail.
- It saves each reply it wants to send as a draft in my Drafts folder, complete with the invite.ics file when it confirms a meeting. The end-of-run summary it writes for me becomes a draft too, addressed to me.
- Everything before that point works exactly as in the sandbox: the input firewall, the policy, the undo window, the kill switch and the hash-chained audit trail. The dashboard still shows the replies under Sent, with a note that they were saved as drafts.
- Replies may only be addressed to the domains I list in `config/inbox.toml`, plus my own domain (so the summary can reach me). The policy still only lets Leash answer the person who wrote the message.
- While the kill switch is engaged, Leash does not touch my mailbox at all. Mail that arrives meanwhile is picked up after I re-arm it.
- By default the calendar is still the local sandbox calendar. Holds and invites use it, not my Google Calendar. I can point Leash at a real CalDAV calendar instead (see below), but not at Google Calendar.

## Setting it up with Gmail

1. Turn on 2-Step Verification for my Google account (Google Account, Security). Gmail only offers app passwords when it is on.
2. Open https://myaccount.google.com/apppasswords, type a name such as Leash and create the password. Google shows 16 letters once. I copy them. This password can read my whole mailbox, so I keep it only in `.env` and delete it on the same page when I am done.
3. Check that IMAP is on: in Gmail, Settings, See all settings, Forwarding and POP/IMAP. On newer accounts IMAP is always on and this option is not shown.
4. Copy `.env.example` to `.env` (if I have not already) and fill in the real-inbox lines. `.env` is git-ignored and never committed.

   ```
   LEASH_IMAP_HOST=imap.gmail.com
   LEASH_IMAP_PORT=993
   LEASH_IMAP_USER=my.name@gmail.com
   LEASH_IMAP_PASSWORD=the16lettersfromgoogle
   ```

   The spaces Google shows in the app password are not part of it. Leash removes them if I paste them in, but I leave them out anyway.
5. Optional: open `config/inbox.toml` and add the domains I want Leash to be able to answer (for example my college's domain). My own domain is always allowed. I can also add my real contacts there, so the firewall can spot a stranger who uses one of their names.
6. Check the logins: `leash doctor --real --offline`. It logs in, opens my inbox read-only, finds the Drafts folder and logs out. It reads no message, sends nothing and prints no password.
7. Start it: `leash up --real`. This runs the dashboard (http://127.0.0.1:8765/), the inbox watcher and the IMAP poller, without the sandbox mail server or the demo mail. It checks for new mail every 30 seconds.

Then I send myself a test email from another account, for example "Can we meet on Thursday at 3 pm?". Within a minute or so the dashboard shows the run, and a reply waits in Gmail's Drafts folder. I read it and press Send myself, or delete it.

To stop, I press Ctrl+C (twice), use the kill switch on the dashboard, or run `leash kill`.

When a reply needs my approval, I approve it on the dashboard, or with `leash approve --real <id>` in another terminal. Without `--real`, a command works on the sandbox.

## Turning on real sending

Sending is off unless I turn it on, and nothing in the committed config can turn it on. To send for real I add three lines to `.env`:

```
LEASH_REAL_SEND=1
LEASH_REAL_SMTP_HOST=smtp.gmail.com
LEASH_REAL_SMTP_PORT=465
```

Port 465 uses TLS from the start. Port 587 uses STARTTLS. Either way Leash refuses to log in if the connection is not encrypted. It logs in with the same address and app password as IMAP (I can set `LEASH_REAL_SMTP_USER` and `LEASH_REAL_SMTP_PASSWORD` if my provider needs different ones). Then I run `leash doctor --real --offline` again to check the SMTP login, and start with `leash up --real`. The start-up lines say SEND MODE so I cannot miss it.

Every reply still passes the policy check and waits out the undo window first, and the kill switch still cancels anything that is waiting. With Gmail, my own domain is gmail.com, so in send mode Leash may answer anyone on gmail.com who writes to me. To go back to drafts, I delete the `LEASH_REAL_SEND=1` line and restart.

## Using a real calendar (optional)

Leash can also use a real calendar that speaks CalDAV with a username and an app password, such as Fastmail, Nextcloud or iCloud. I add the calendar's https address and a login to `.env`:

```
LEASH_CALDAV_URL=https://caldav.fastmail.com/dav/calendars/user/my.name@fastmail.com/Default/
LEASH_CALDAV_USER=my.name@fastmail.com
LEASH_CALDAV_PASSWORD=an-app-password
```

On Nextcloud the address looks like `https://my.cloud/remote.php/dav/calendars/myname/personal/`. iCloud should work the same way with an app-specific password, but its calendar address is hard to find by hand. If I leave the user and password empty, Leash uses the IMAP login.

With this set, `leash up --real` starts no local calendar. Leash reads my busy time from the real calendar and adds only its own tentative holds and follow-up tasks there. It never deletes or changes my events. It refuses a plain http:// address, because basic auth sends the password with every request. `leash doctor --real --offline` checks this login too.

## Honest limits

- I have tested this only with a fake IMAP server and a fake SMTP server (`tests/test_real_inbox.py`), not yet against a live Gmail account. The tests check that only new mail is read, that `BODY.PEEK[]` is used, that my messages are never changed, flagged or deleted, that drafts land in the right folder with the reply and the invite, that sending only logs in over TLS, and that the password never shows up in logs, the audit trail or the dashboard.
- Google Calendar is not supported. It needs OAuth, which is out of scope for this project. With Gmail the calendar stays the local sandbox calendar, so the holds Leash makes do not show up in my Google Calendar.
- I have tested the CalDAV calendar option only against a local Radicale server, not against Fastmail, Nextcloud or iCloud.
- Real-mode traces in `runtime/runs/` hold my real mail, because the audit trail records each message Leash reads. They stay on my machine (runtime/ is git-ignored). I never copy them into `traces/` or publish them.
- Leash watches one folder (INBOX) and polls every 30 seconds. It does not use IMAP IDLE (push). In Gmail, INBOX also holds the Promotions and Social tabs, so Leash reads those too. It files newsletters and does not answer them.
- Leash remembers what it offered by the Message-ID of its reply. If Gmail gives a draft a new Message-ID when I send it, Leash may not link the answer to its offer and will treat the answer as a new message.
- An app password gives full access to my mailbox. Leash only ever opens the inbox read-only and only appends to Drafts, but the password itself could do more, so I keep it in `.env` only and revoke it when I am done.
- Work and school Google accounts may not allow app passwords. That is up to the account's admin.
