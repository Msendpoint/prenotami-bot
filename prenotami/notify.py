"""Notification channels: Telegram, ntfy.sh, and a Windows desktop popup."""
from __future__ import annotations

import json
import logging
import platform
import subprocess
import threading
import urllib.parse
import urllib.request

from .config import Config


class Notifier:
    def __init__(self, cfg: Config, log: logging.Logger) -> None:
        self.cfg = cfg
        self.log = log
        self._threads: list[threading.Thread] = []

    # -- public ----------------------------------------------------------
    def notify(self, title: str, message: str, url: str | None = None) -> None:
        self.log.info("NOTIFY  %s | %s", title, message.replace("\n", " / "))
        channels = 0
        if self.cfg.get("notify.telegram_token") and self.cfg.get("notify.telegram_chat_id"):
            self._spawn(self._telegram, title, message, url)
            channels += 1
        if self.cfg.get("notify.ntfy_topic"):
            self._spawn(self._ntfy, title, message, url)
            channels += 1
        if self.cfg.get("notify.desktop", True):
            self._spawn(self._desktop, title, message, url)
            channels += 1
        if channels == 0:
            self.log.warning("No notification channel configured - check the console.")

    def wait(self, timeout: float = 10.0) -> None:
        """Give background sends a moment to finish before exiting."""
        for th in self._threads:
            th.join(timeout)

    # -- internals -------------------------------------------------------
    def _spawn(self, fn, *args) -> None:
        th = threading.Thread(target=self._safe, args=(fn, args), daemon=True)
        th.start()
        self._threads.append(th)

    def _safe(self, fn, args) -> None:
        try:
            fn(*args)
        except Exception as exc:  # never let a notifier kill the bot
            self.log.warning("notification via %s failed: %s", fn.__name__, exc)

    def _telegram(self, title: str, message: str, url: str | None) -> None:
        token = self.cfg.get("notify.telegram_token")
        chat_id = self.cfg.get("notify.telegram_chat_id")
        text = f"<b>{_escape(title)}</b>\n{_escape(message)}"
        if url:
            text += f'\n<a href="{_escape(url)}">Apri Prenot@Mi</a>'
        data = urllib.parse.urlencode(
            {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
             "disable_web_page_preview": "false"}
        ).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode())
        if not payload.get("ok"):
            raise RuntimeError(payload)

    def _ntfy(self, title: str, message: str, url: str | None) -> None:
        topic = self.cfg.get("notify.ntfy_topic")
        body = message.encode("utf-8")
        if url:
            body += f"\n\n{url}".encode()
        req = urllib.request.Request(
            f"https://ntfy.sh/{topic}",
            data=body,
            headers={
                "Title": title.encode("ascii", "replace").decode(),
                "Priority": "high",
                "Tags": "bell",
                "Click": url or "",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()

    def _desktop(self, title: str, message: str, url: str | None) -> None:
        if platform.system() != "Windows":
            return
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass
        text = message if not url else f"{message}\n\n{url}"
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            f"[System.Windows.Forms.MessageBox]::Show({_ps_quote(text)},{_ps_quote(title)},"
            "'OK','Warning') | Out-Null"
        )
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''").replace("\n", "`n") + "'"
