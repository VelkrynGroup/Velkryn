"""Outgoing login / verification messages: Twilio (SMS and voice calls) and SMTP (e-mail).

Strict messaging mode is switched on with VELKRYN_STRICT_MESSAGING=1.  Without it the server uses the fixed debug code
(11111, or VELKRYN_LOGIN_CODE) and nothing is sent anywhere.  In strict mode codes are random, are delivered only through
the providers configured here and are never written to the log.

Twilio:  TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and either TWILIO_FROM (a number in E.164) or TWILIO_MESSAGING_SERVICE_SID.
         TWILIO_VOICE_FROM (default TWILIO_FROM) is the caller id for voice calls.
SMTP:    SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM (default SMTP_USER).
         SMTP_SSL=1 (or port 465) uses implicit TLS, otherwise STARTTLS is used; SMTP_STARTTLS=0 turns it off (plain, local relay).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from loguru import logger

TIMEOUT = 15


class MessagingError(Exception):
    """A provider refused or could not be reached."""


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def strict() -> bool:
    return _env("VELKRYN_STRICT_MESSAGING").lower() in ("1", "true", "yes", "on")


def twilio_configured() -> bool:
    return bool(_env("TWILIO_ACCOUNT_SID") and _env("TWILIO_AUTH_TOKEN")
                and (_env("TWILIO_FROM") or _env("TWILIO_MESSAGING_SERVICE_SID")))


def smtp_configured() -> bool:
    return bool(_env("SMTP_HOST") and (_env("SMTP_FROM") or _env("SMTP_USER")))


def _twilio_post(path: str, fields: dict) -> None:
    sid, token = _env("TWILIO_ACCOUNT_SID"), _env("TWILIO_AUTH_TOKEN")
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/{path}.json"
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST")
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read()).get("message", "")
        except Exception:
            pass
        raise MessagingError(f"Twilio HTTP {e.code}: {detail}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise MessagingError(f"Twilio unreachable: {e}") from None


def send_sms(phone: str, text: str) -> None:
    if not twilio_configured():
        raise MessagingError("Twilio is not configured")
    fields = {"To": "+" + phone.lstrip("+"), "Body": text}
    if _env("TWILIO_MESSAGING_SERVICE_SID"):
        fields["MessagingServiceSid"] = _env("TWILIO_MESSAGING_SERVICE_SID")
    else:
        fields["From"] = _env("TWILIO_FROM")
    _twilio_post("Messages", fields)


def send_call(phone: str, code: str) -> None:
    """Voice call that reads the code out twice."""
    frm = _env("TWILIO_VOICE_FROM") or _env("TWILIO_FROM")
    if not (twilio_configured() and frm):
        raise MessagingError("Twilio voice is not configured")
    spoken = ", ".join(code)
    twiml = (f"<Response><Say>Your login code is {spoken}.</Say><Pause length=\"1\"/>"
             f"<Say>Again: {spoken}.</Say></Response>")
    _twilio_post("Calls", {"To": "+" + phone.lstrip("+"), "From": frm, "Twiml": twiml})


def send_email(to: str, subject: str, text: str) -> None:
    if not smtp_configured():
        raise MessagingError("SMTP is not configured")
    host, port = _env("SMTP_HOST"), int(_env("SMTP_PORT", "587") or 587)
    user, password = _env("SMTP_USER"), _env("SMTP_PASSWORD")
    sender = _env("SMTP_FROM") or user
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to, subject
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid()
    msg.set_content(text)
    ctx = ssl.create_default_context()
    try:
        if _env("SMTP_SSL").lower() in ("1", "true", "yes", "on") or port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=ctx)
        else:
            s = smtplib.SMTP(host, port, timeout=TIMEOUT)
        with s:
            s.ehlo()
            if not isinstance(s, smtplib.SMTP_SSL) and _env("SMTP_STARTTLS", "1").lower() not in ("0", "false", "no", "off"):
                s.starttls(context=ctx)
                s.ehlo()
            if user:
                s.login(user, password)
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        raise MessagingError(f"SMTP failed: {e}") from None


async def asend_sms(phone: str, text: str) -> None:
    await asyncio.to_thread(send_sms, phone, text)


async def asend_call(phone: str, code: str) -> None:
    await asyncio.to_thread(send_call, phone, code)


async def asend_email(to: str, subject: str, text: str) -> None:
    await asyncio.to_thread(send_email, to, subject, text)


def code_texts(code: str) -> tuple[str, str, str]:
    """-> (sms text, e-mail subject, e-mail body)"""
    return (f"Your login code: {code}. Do not give this code to anyone.",
            "Your login code",
            f"Your login code: {code}\n\nDo not give this code to anyone, even if they say they are from support.\n"
            "If you did not request it, just ignore this message.\n")


def warn_if_unusable() -> None:
    if strict() and not (twilio_configured() or smtp_configured()):
        logger.error("VELKRYN_STRICT_MESSAGING=1 but neither Twilio (TWILIO_*) nor SMTP (SMTP_*) is configured: "
                     "nobody will be able to log in")
