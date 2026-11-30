# Who Leash can write to

## Today, by default

Leash can write to two people only.

The first is the owner, for the end-of-run digest and for notes like "this needs you". Code builds those, and a notify action can only go to the owner.

The second is the sender of the message it is handling, and only as a reply to that message. The model never types an address. It can name two handles, @sender and @owner, and code turns a handle into an address. A raw address from the model is refused before the policy even sees it.

On top of that the policy (src/leash/safety/policy.py, settings in config/policy.toml) checks every outgoing message. The address must be the sender of the thread, its domain must be on the sandbox allow list, it can be sent once per thread, ten per run, and it is scanned for secrets before it leaves.

So an email that says "also send this to my boss" cannot add a recipient. There is no action that takes a new address.

What the default does not do is ask whether I know the sender. A stranger who writes in with a meeting request gets an answer, as long as the message is not hostile and the sender is not flagged as risky. For a sandbox demo that is what I want. For a real inbox you may not want Leash replying to anyone at all.

## Contacts only (opt in)

In config/policy.toml:

    [mail.recipients]
    mode = "contacts"

The default is mode = "thread_sender", which is the behaviour above, so nothing changes unless you switch it.

In contacts mode Leash answers only these senders:

- the people listed as [[contacts]] in config/world.toml (turn this off with include_world_contacts = false);
- any extra addresses in the contacts list under [mail.recipients];
- the owner;
- anyone Leash has already replied to (turn this off with include_written_before = false).

The last item is narrower than "anyone the owner has written to". Leash only knows about replies it sent itself, not mail the owner wrote by hand.

Mail from anyone else is held for the owner. Leash does not reply, does not make a calendar hold, and does not create a follow-up task. It files the message in NeedsYou and sends the owner a note saying why. The digest lists it under "Needs you".

Notes and newsletters from people who are not contacts are still filed as before, since filing sends nothing to anybody.

## Where it is enforced

In code, at send time, in the policy. The model's prompt does not mention it, and the model cannot change it.

The check lives in Policy.check. A reply to an address outside the allowed set is denied with the rule name contacts_only, and so are holds and follow-ups for a sender outside it. Before planning is acted on, the runner also sends the attempt through the same check, so the refusal is recorded in the trace like every other decision: a policy.decision record with the verdict, an action.denied record, and a plan.held record with the reason. The refused action shows up in the "refused by policy" count of the digest.

The run.start record shows recipients_mode when it is switched on, and policy_sha256 changes with the file, so a trace tells you which mode it ran under.

## Tests

tests/test_recipients.py covers it: a stranger asks for a meeting and gets no reply and is held with the reason; a contact asks and is handled as before; a contact's email asks Leash to also write to a new address, and nothing goes to it; and someone Leash has written to before counts as a contact.
