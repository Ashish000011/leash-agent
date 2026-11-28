"""The safety layer. Everything here is enforced in code, not in the prompt.

firewall.py  - parses and sanitises every input, scores how hostile it looks
policy.py    - decides allow / needs-approval / deny for every action
dlp.py       - scans everything outbound for secrets, honeytokens, links
budget.py    - hard stop conditions (steps, tokens, time, errors)
"""
