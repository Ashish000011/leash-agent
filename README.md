# Leash

**An inbox & calendar agent you can walk away from.** Leash reads new email, books meetings on your calendar, replies to the sender and files a follow-up, all unattended. A safety layer enforced in code keeps hostile email from making it misbehave.

> Agentware 2026 · Track: Inbox & Calendar · Work in progress: the full README is written at the end of the build.

## Quick start (sandbox, no personal accounts)

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
copy .env.example .env            # macOS/Linux: cp .env.example .env   (add a free GROQ_API_KEY, or leave empty for mock mode)
leash up --fresh                  # terminal 1: sandbox mail + calendar + dashboard + watcher
leash demo                        # terminal 2: five demo emails arrive; the agent wakes up and handles them
```

The Trap Pack in `trap-pack/` is the "Agentware 2026 Trap Pack, Hackathon Raptors" (CC BY 4.0).
