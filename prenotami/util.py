"""Small helpers."""
from __future__ import annotations

import random
import time
from datetime import datetime


def sleep_with_jitter(base_seconds: float, jitter: float = 0.3) -> float:
    """Sleep base_seconds +/- jitter and return how long we actually slept."""
    factor = 1.0 + random.uniform(-abs(jitter), abs(jitter))
    seconds = max(5.0, base_seconds * factor)
    time.sleep(seconds)
    return seconds


def in_active_hours(spec: str | None, now: datetime | None = None) -> bool:
    """spec like '07:00-23:00'; empty/None means always active."""
    if not spec:
        return True
    now = now or datetime.now()
    try:
        start_s, end_s = [part.strip() for part in spec.split("-", 1)]
        sh, sm = [int(x) for x in start_s.split(":")]
        eh, em = [int(x) for x in end_s.split(":")]
    except Exception:
        return True
    start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    if end <= start:  # wraps past midnight
        return now >= start or now <= end
    return start <= now <= end


def minutes_until_active(spec: str | None, now: datetime | None = None) -> int:
    """Rough wait (seconds) until the next active window starts."""
    if not spec:
        return 0
    now = now or datetime.now()
    try:
        start_s = spec.split("-", 1)[0].strip()
        sh, sm = [int(x) for x in start_s.split(":")]
    except Exception:
        return 0
    start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    if start <= now:
        start = start.replace(day=now.day + 1) if now.day < 28 else start
        delta = (start - now).total_seconds()
        if delta < 0:
            delta = 24 * 3600
        return int(delta)
    return int((start - now).total_seconds())


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
