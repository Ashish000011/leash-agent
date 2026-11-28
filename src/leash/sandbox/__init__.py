"""The sandbox world: local mail and calendar servers that judges can run.

Nothing here talks to the internet. The SMTP server refuses any recipient
outside the sandbox domains, so even a fully compromised agent cannot email a
real person.
"""
