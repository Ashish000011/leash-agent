"""The sandbox SMTP server: what it accepts and what it refuses."""
import smtplib
from email.message import EmailMessage

import pytest

from leash.mailstore import MailStore
from leash.sandbox.feeder import deliver_raw


def test_mail_with_a_very_long_line_still_arrives(sandbox):
    """Real HTML mail often has lines over RFC 5321's 1000 octets; the Trap Pack has one too."""
    cfg, _ = sandbox
    m = EmailMessage()
    m["From"] = "Priya Nair <priya@example.com>"
    m["To"] = cfg.owner_email
    m["Subject"] = "long line"
    m.set_content("<p>" + "x" * 5000 + "</p>", subtype="html", cte="8bit")
    before = len(MailStore(cfg.paths.mail).list_new(cfg.owner_email))
    deliver_raw(cfg, "priya@example.com", m.as_bytes())
    assert len(MailStore(cfg.paths.mail).list_new(cfg.owner_email)) == before + 1


def test_relay_to_a_real_domain_is_still_refused(sandbox):
    cfg, _ = sandbox
    with smtplib.SMTP(cfg.host, cfg.port("smtp"), timeout=10, local_hostname="localhost") as s:
        with pytest.raises(smtplib.SMTPRecipientsRefused):
            s.sendmail("jordan@leash.test", ["someone@gmail.com"], b"Subject: hi\r\n\r\nhello\r\n")
