# The most dangerous email my AI agent received was its own

*Draft for The Near Miss (Agentware 2026). Publish on X, LinkedIn or Dev.to and tag Hackathon Raptors before Dec 7, 18:00 UTC.*

For Agentware 2026 I built **Leash**, an inbox and calendar agent that works on its own, but on a short leash. It reads new email, books meetings, replies to people and files follow-ups, all unattended. Because "unattended" is the scary part, most of the build went into the safety layer:
- an input firewall that strips hidden text;
- a model that can only point at options our code built (it never types an email address);
- a policy engine in code;
- an undo window on every send;
- a latched kill switch;
- a hash-chained audit trail.

So I expected the near miss to come from a phishing email. It didn't.

## What happened

At the end of every run, Leash emails its owner a digest: what it booked, what it quarantined, what needs a human. If something looks malicious, it also sends a "Needs you" note.

Those emails go to the owner's inbox. That is the same inbox Leash watches.

On the first live test, the dashboard looked perfect for about four seconds. Then a new run started by itself. Then another. Leash was reading its own "Needs you" note, quarantining it as suspicious (it quoted the phishing email, after all) and sending a new note about that. The subjects told the story:

```
[Leash] Needs you: URGENT - need a favour before the board meeting
[Leash] Needs you: [Leash] Needs you: URGENT - need a favour ...
```

About 25 runs went by before I pressed the kill switch. In mock mode it cost nothing. On a paid model with no budget it is a money pit; on a real mailbox it is spam to yourself. If the other side runs an auto-responder too, two robots will talk to each other forever.

## Why none of the guardrails caught it

Every single action was *allowed*, and correctly so. Writing to the owner is the safest action there is. Filing a message is reversible. Every run stayed well inside its own budget: 2 messages, 4 model calls.

That was the lesson. **My budgets were per run, and the system could start runs by itself.** Each run was well-behaved; the loop lived in the gap *between* runs, in the trigger, which no guardrail was watching.

## The fix, in three layers

1. **Know your own voice, without trusting headers.** Leash now records the Message-ID of every email it sends *before* sending, and never treats those messages as input. They stay in the inbox for the human to read. I deliberately did not filter on a header like `X-Leash-Run`: anyone can forge a header, and an attacker who knew it could make the agent ignore their email.
2. **Trigger only on the outside world.** The supervisor that starts runs now ignores Leash's own mail.
3. **A circuit breaker on the trigger itself.** More than 6 runs in 2 minutes pauses the trigger for 5 minutes and logs why. Whatever the next loop looks like, it is bounded.

Leash also follows RFC 3834: its emails say `Auto-Submitted: auto-replied`, and it never auto-replies to mail that says the same, or to mailing lists.

A regression test now asserts that a run started right after a digest makes **zero** model calls.

## What I'd tell another agent builder

- An agent's outputs are inputs somewhere, and often to itself. Draw the full loop, not just the request.
- Put limits on the thing that *starts* the agent, not only on the agent.
- The kill switch earned its place on day one. A big red button on a live dashboard turned a runaway into a two-second story.

Code and traces: github.com/Ashish000011/leash-agent (the failing runs and the fix are in the commit history).
