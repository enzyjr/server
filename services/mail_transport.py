"""Sending email over HTTPS (Brevo) instead of SMTP.

Why: Render's free plan blocks the SMTP ports (25, 465, 587), so Gmail SMTP cannot work there.
HTTPS is never blocked. When BREVO_API_KEY is set, every email goes through Brevo's web API.
When it is not set (Termux), nothing changes: the old SMTP sending is used.
"""
import os
from email.utils import parseaddr

import requests

import config

BREVO_URL = "https://api.brevo.com/v3/smtp/email"


def api_enabled():
    return bool(os.environ.get("BREVO_API_KEY") or getattr(config, "BREVO_API_KEY", ""))


def _api_key():
    return os.environ.get("BREVO_API_KEY") or getattr(config, "BREVO_API_KEY", "")


def send(to_email, subject, text=None, html=None):
    """Send one email through Brevo. Raises RuntimeError with a readable reason on any failure."""
    name, address = parseaddr(config.MAIL_DEFAULT_SENDER or config.MAIL_USERNAME or "")
    if not address:
        raise RuntimeError("MAIL_DEFAULT_SENDER is not set (it must be an address verified in Brevo)")
    body = {"sender": {"email": address}, "to": [{"email": to_email}], "subject": subject}
    if name:
        body["sender"]["name"] = name
    # Brevo takes one body type; HTML wins when both exist
    if html:
        body["htmlContent"] = html
    else:
        body["textContent"] = text or ""
    try:
        r = requests.post(
            BREVO_URL, json=body, timeout=20,
            headers={"api-key": _api_key(), "accept": "application/json", "content-type": "application/json"},
        )
    except requests.RequestException as e:
        raise RuntimeError(f"Brevo could not be reached: {e}")
    if r.status_code not in (200, 201, 202):
        # the API key is never printed; Brevo's answer says what is wrong (unverified sender, bad key, ...)
        raise RuntimeError(f"Brevo refused the email ({r.status_code}): {r.text[:300]}")
    # Brevo's own id for this email: look it up under Transactional > Logs to see delivered / blocked / deferred
    try:
        mid = r.json().get("messageId", "")
    except Exception:
        mid = ""
    print(f"📨 Brevo accepted the email to {to_email} (messageId {mid or 'n/a'})", flush=True)
    return True
