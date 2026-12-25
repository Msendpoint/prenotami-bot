"""Configuration loading with sensible defaults."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict[str, Any] = {
    "browser": {
        "profile_dir": ".browser-profile",
        # If set (e.g. "sessions/state.json"), the browser runs stateless and
        # borrows the saved cookies instead of using the Chrome profile.
        # This is how a cloud runner works without logging in.
        "storage_state": "",
        "proxy": {"server": "", "username": "", "password": ""},
        "headless": False,          # keep False: the site blocks headless browsers
        "channel": "chrome",
        "locale": "it-IT",
        "timezone": "Europe/Rome",
        "width": 1280,
        "height": 900,
    },
    "service": {
        "id": None,                 # IDServizioErogato, see `main.py services`
        "name": "",
    },
    "monitor": {
        "interval_seconds": 180,    # base delay between checks
        "jitter": 0.3,              # +/- 30% randomness on each interval
        "months_ahead": 4,
        "active_hours": "",         # e.g. "07:00-23:00", empty = always
        "backoff_on_captcha_minutes": 30,
        "max_errors_before_restart": 3,
        "stop_after_booking": True,
        # False = a cloud/cron run must never block waiting for a human.
        "interactive": True,
    },
    "booking": {
        "auto_book": False,         # False = alert + leave browser ready for you
        "dry_run": False,           # True = go through the motion, never submit
        "otp_method": "imap",       # imap | manual
        "otp_wait_seconds": 240,
        "prefer": "any",            # any | morning | afternoon
        "assist_seconds": 600,      # hands-on time given when auto_book is off
    },
    "imap": {
        "host": "",                 # e.g. imap.gmail.com
        "port": 993,
        "user": "",
        "password": "",             # app password, not your normal password
        "folder": "INBOX",
        "sender": "noreply-prenotami@esteri.it",
        "subject_contains": "OTP",
        "use_ssl": True,
    },
    "notify": {
        "telegram_token": "",
        "telegram_chat_id": "",
        "ntfy_topic": "",           # e.g. "prenotami-8f3k2" -> https://ntfy.sh/<topic>
        "desktop": True,
    },
    "logging": {
        "dir": "logs",
        "level": "INFO",
    },
}


class ConfigError(RuntimeError):
    pass


def _coerce(value: str) -> Any:
    lowered = value.strip().lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    try:
        return int(value)
    except ValueError:
        return value


def _env_overrides() -> dict:
    """PRENOTAMI__SECTION__KEY=value overrides config, so cloud secrets never
    have to live in a committed file."""
    out: dict[str, Any] = {}
    for key, value in os.environ.items():
        if not key.startswith("PRENOTAMI__"):
            continue
        parts = [p.lower() for p in key[len("PRENOTAMI__"):].split("__") if p]
        if not parts:
            continue
        node = out
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = _coerce(value)
    return out


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    def __init__(self, data: dict[str, Any], source: Path | None = None) -> None:
        self.data = data
        self.source = source

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        cfg_path = Path(path) if path else PROJECT_ROOT / "config.yaml"
        if not cfg_path.is_absolute():
            cfg_path = (PROJECT_ROOT / cfg_path).resolve()
        if not cfg_path.exists():
            env_only = _env_overrides()
            if env_only:  # cloud/container mode: everything comes from env vars
                return cls(_deep_merge(DEFAULTS, env_only), None)
            example = cfg_path.with_name("config.example.yaml")
            raise ConfigError(
                f"No config file at {cfg_path}.\n"
                f"Copy {example.name} to {cfg_path.name} and fill it in."
            )
        with cfg_path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        # (env vars are merged in below, after the file)
        merged = _deep_merge(DEFAULTS, raw)
        merged = _deep_merge(merged, _env_overrides())
        return cls(merged, cfg_path)

    # -- helpers ---------------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        if node is None or node == "":
            return default
        return node

    def require(self, dotted: str, hint: str = "") -> Any:
        value = self.get(dotted)
        if value in (None, "", 0, False) and value is not False:
            raise ConfigError(f"Missing config value: {dotted}. {hint}".strip())
        if value is None or value == "":
            raise ConfigError(f"Missing config value: {dotted}. {hint}".strip())
        return value

    def resolve_path(self, dotted: str, default: str) -> Path:
        """Read a config value as a filesystem path (relative to the project root)."""
        value = Path(self.get(dotted, default))
        return value if value.is_absolute() else (PROJECT_ROOT / value)
