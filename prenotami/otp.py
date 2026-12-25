"""Read the Prenot@mi OTP code from the mailbox via IMAP."""
from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from .config import Config

CODE_RE = re.compile(r"\b(\d{6})\b")
PRESETS = {
    "gmail.com": "imap.gmail.com",
    "googlemail.com": "imap.gmail.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "yahoo.com": "imap.mail.yahoo.com",
    "icloud.com": "imap.mail.me.com",
    "me.com": "imap.mail.me.com",
}


def _resolve_host(cfg: Config) -> str:
    host = cfg.get("imap.host")
    if host:
        return host
    user = cfg.get("imap.user", "") or ""
    domain = user.split("@")[-1].lower()
    if domain in PRESETS:
        return PRESETS[domain]
    raise RuntimeError(
        "imap.host is empty and I could not guess it from imap.user. "
        "Set imap.host explicitly (e.g. imap.gmail.com)."
    )


def _body_text(msg: email.message.Message) -> str:
    chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                try:
                    chunks.append(part.get_content())
                except Exception:
                    payload = part.get_payload(decode=True) or b""
                    chunks.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
    else:
        try:
            chunks.append(msg.get_content())
        except Exception:
            payload = msg.get_payload(decode=True) or b""
            chunks.append(payload.decode(msg.get_content_charset() or "utf-8", "replace"))
    return "\n".join(chunks)


def _extract_code(msg: email.message.Message, subject: str) -> str | None:
    text = _body_text(msg)
    # Prefer a code sitting next to the word OTP / codice.
    for pattern in (r"OTP[^0-9]{0,40}(\d{6})", r"codice[^0-9]{0,40}(\d{6})", r"code[^0-9]{0,40}(\d{6})"):
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            return m.group(1)
    m = CODE_RE.search(text)
    if m:
        return m.group(1)
    m = CODE_RE.search(subject or "")
    return m.group(1) if m else None


def fetch_otp(cfg: Config, log: logging.Logger, not_before: datetime | None = None,
              timeout: int = 240) -> str | None:
    """Poll the inbox until a fresh Prenot@mi OTP arrives."""
    host = _resolve_host(cfg)
    port = int(cfg.get("imap.port", 993))
    user = cfg.require("imap.user", "Set imap.user / imap.password (app password).")
    password = cfg.require("imap.password")
    folder = cfg.get("imap.folder", "INBOX")
    sender = (cfg.get("imap.sender", "") or "").lower()
    subject_needle = (cfg.get("imap.subject_contains", "") or "").lower()
    use_ssl = bool(cfg.get("imap.use_ssl", True))

    if not_before is None:
        not_before = datetime.now(timezone.utc) - timedelta(minutes=1)
    else:
        not_before = not_before - timedelta(seconds=45)

    deadline = time.time() + timeout
    log.info("Waiting for the OTP email in %s (%s)...", user, host)

    while time.time() < deadline:
        imap = None
        try:
            imap = imaplib.IMAP4_SSL(host, port) if use_ssl else imaplib.IMAP4(host, port)
            imap.login(user, password)
            imap.select(folder, readonly=True)
            typ, data = imap.search(None, "ALL")
            ids = (data[0] or b"").split()[-25:]
            for msg_id in reversed(ids):
                typ, raw = imap.fetch(msg_id, "(BODY.PEEK[])")
                if not raw or not isinstance(raw[0], tuple):
                    continue
                msg = email.message_from_bytes(raw[0][1], policy=email.policy.default)
                subject = str(msg.get("Subject") or "")
                from_addr = str(msg.get("From") or "").lower()
                if sender and sender not in from_addr:
                    continue
                if subject_needle and subject_needle not in subject.lower():
                    continue
                try:
                    sent = parsedate_to_datetime(msg.get("Date"))
                    if sent.tzinfo is None:
                        sent = sent.replace(tzinfo=timezone.utc)
                except Exception:
                    sent = None
                if sent and sent < not_before:
                    continue
                code = _extract_code(msg, subject)
                if code:
                    log.info("OTP found in email: %s", code)
                    return code
        except imaplib.IMAP4.error as exc:
            log.warning("IMAP error: %s", exc)
        except Exception as exc:
            log.warning("IMAP connection problem: %s", exc)
        finally:
            try:
                if imap is not None:
                    imap.logout()
            except Exception:
                pass
        time.sleep(4)

    log.warning("No OTP email arrived within %ds.", timeout)
    return None
