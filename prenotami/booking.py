"""Slot detection and booking orchestration."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import site
from .config import Config
from .otp import fetch_otp
from .session import LoginRequired, Portal, WafBlocked
from .util import now_iso

BASE_URL = "https://prenotami.esteri.it"


@dataclass
class ScanResult:
    outcome: str                 # calendar | full | queue | captcha | auth | error
    available: bool | None
    dates: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    checked_at: str = field(default_factory=now_iso)

    @property
    def summary(self) -> str:
        if self.outcome == "full":
            return "No slots (portal reports everything booked)"
        if self.outcome == "calendar" and self.dates:
            return f"{len(self.dates)} free date(s): " + ", ".join(
                d.get("dateStr", "?") for d in self.dates[:4]
            )
        if self.outcome == "calendar":
            return "Booking page reached, calendar not readable yet"
        return f"{self.outcome}: {self.detail[:160]}"


@dataclass
class BookingResult:
    ok: bool
    message: str
    date: str = ""
    time_range: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def get_service_id(cfg: Config) -> str:
    return str(cfg.require("service.id", "Run `python main.py services` to find the id."))


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------
def scan(portal: Portal, cfg: Config, log: logging.Logger,
         interactive: bool = True) -> ScanResult:
    service = get_service_id(cfg)
    portal.ensure_on_portal(interactive=interactive)
    portal.raise_if_waf()

    start = site.start_booking(portal.page, service)
    outcome = site.classify_start(start)
    log.debug("start_booking -> %s (status %s, path %s)", outcome,
              start.get("status"), start.get("path"))

    if outcome != "calendar":
        if outcome in ("auth", "captcha"):
            return ScanResult(outcome=outcome, available=None,
                              detail=start.get("text", "")[:200])
        if outcome == "queue":
            log.info("Portal is putting us in a waiting room; backing off.")
        return ScanResult(outcome=outcome, available=False if outcome == "full" else None,
                          detail=str(start.get("path") or start.get("url")))

    months = int(cfg.get("monitor.months_ahead", 4))
    avail = site.calendar_availability(portal.page, service, months)
    items = avail.get("items") or []
    dates = [i for i in items if int(i.get("free") or 0) > 0]

    if dates:
        return ScanResult(outcome="calendar", available=True, dates=dates,
                          detail=f"calendar style {avail.get('style')}")

    if items:
        return ScanResult(outcome="calendar", available=False, dates=[],
                          detail="calendar readable, every month full")

    # We got into the booking page but could not parse the calendar payload.
    return ScanResult(outcome="calendar", available=None, dates=[],
                      detail="calendar response not understandable: "
                             + json.dumps(avail.get("months", []), ensure_ascii=False)[:400])


# ---------------------------------------------------------------------------
# Slot picking
# ---------------------------------------------------------------------------
def _slot_hour(slot: dict[str, Any]) -> int:
    return int((slot.get("OrarioInizioFascia") or {}).get("Hours") or 0)


def _slot_label(slot: dict[str, Any]) -> str:
    start = slot.get("OrarioInizioFascia") or {}
    end = slot.get("OrarioFineFascia") or {}
    return (f"{slot.get('Data', '')} "
            f"{start.get('Hours', '?')}:{str(start.get('Minutes', 0)).zfill(2)}"
            f"-{end.get('Hours', '?')}:{str(end.get('Minutes', 0)).zfill(2)}")


def pick_date(dates: list[dict[str, Any]]) -> dict[str, Any] | None:
    usable = [d for d in dates if d.get("iso")]
    usable.sort(key=lambda d: d["iso"])
    return usable[0] if usable else None


def pick_slot(slots: list[dict[str, Any]], prefer: str = "any") -> dict[str, Any] | None:
    usable = [s for s in slots if s.get("IDCalendarioServizioGiornaliero")]
    usable.sort(key=lambda s: (str(s.get("Data", "")), _slot_hour(s)))
    if not usable:
        return None
    if prefer == "morning":
        morning = [s for s in usable if _slot_hour(s) < 13]
        return morning[0] if morning else usable[0]
    if prefer == "afternoon":
        afternoon = [s for s in usable if _slot_hour(s) >= 13]
        return afternoon[0] if afternoon else usable[0]
    return usable[0]


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------
def attempt_booking(portal: Portal, cfg: Config, log: logging.Logger,
                    log_dir: Path, scan_result: ScanResult | None = None) -> BookingResult:
    service = get_service_id(cfg)
    log_dir.mkdir(parents=True, exist_ok=True)

    if scan_result is None or not scan_result.dates:
        scan_result = scan(portal, cfg, log)
    if not scan_result.dates:
        return BookingResult(False, f"No bookable date found ({scan_result.summary})")

    chosen_date = pick_date(scan_result.dates)
    day = chosen_date["iso"] if chosen_date else ""
    log.info("Free date: %s - fetching time slots...", chosen_date.get("dateStr"))

    slots_resp = site.time_slots(portal.page, service, day)
    if not slots_resp.get("ok"):
        return BookingResult(False, "Could not read time slots",
                             details={"response": slots_resp})
    slots = slots_resp.get("slots") or []
    log.info("Time slots: %d", len(slots))

    slot = pick_slot(slots, cfg.get("booking.prefer", "any"))
    if slot is None:
        return BookingResult(False, "Date had no usable time slot",
                             details={"slots_sample": slots[:3]})

    label = _slot_label(slot)
    log.info("Chosen slot: %s", label)

    if cfg.get("booking.dry_run"):
        return BookingResult(
            True, f"DRY RUN - would book {label}", date=slot.get("Data", ""),
            time_range=label, details={"slot": slot},
        )

    otp_method = cfg.get("booking.otp_method", "imap")
    otp_started = datetime.now(timezone.utc)

    otp_resp = site.generate_otp(portal.page)
    log.info("OTP requested (status %s): %s", otp_resp.get("status"),
             str(otp_resp.get("text"))[:160])

    otp: str | None = None
    if otp_method == "imap":
        try:
            otp = fetch_otp(cfg, log, not_before=otp_started,
                            timeout=int(cfg.get("booking.otp_wait_seconds", 240)))
        except Exception as exc:
            log.warning("IMAP OTP retrieval failed: %s", exc)
    if not otp:
        try:
            otp = input("Enter the OTP code from your email: ").strip()
        except EOFError:
            otp = ""
    if not otp:
        return BookingResult(
            False,
            "No OTP available, booking not submitted. The browser is on the booking "
            "page - you can finish manually.",
            date=slot.get("Data", ""), time_range=label,
        )

    log.info("Submitting booking...")
    result = site.insert_booking(portal.page, slot, otp)
    for attempt in result.get("attempts", []):
        log.info("  insert attempt selectedHour=%r -> %s", attempt.get("selectedHour"),
                 attempt.get("status"))

    shot = portal.screenshot(log_dir / "screens", "booking_result")
    if shot:
        log.info("Screenshot: %s", shot)

    details = {
        "slot": slot,
        "otp_response": otp_resp,
        "insert": result,
        "screenshot": str(shot) if shot else None,
    }
    (log_dir / f"booking-{time.strftime('%Y%m%d-%H%M%S')}.json").write_text(
        json.dumps(details, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )

    if result.get("ok"):
        confirmed = site.looks_booked(portal.page, log)
        msg = f"BOOKED {label}" + (" (confirmation page seen)" if confirmed else "")
        return BookingResult(True, msg, date=slot.get("Data", ""),
                             time_range=label, details=details)

    return BookingResult(
        False,
        "Booking POST was rejected by the portal (see logs/booking-*.json). "
        "The browser is on the booking page - finish manually.",
        date=slot.get("Data", ""), time_range=label, details=details,
    )


def open_for_manual_booking(portal: Portal, cfg: Config, log: logging.Logger,
                            seconds: int = 600) -> None:
    """Leave the browser on the booking flow and give the user time to finish."""
    service = get_service_id(cfg)
    try:
        portal.open_services(interactive=True)
        portal.bring_to_front()
        site.open_booking_page(portal.page, service)
        portal.bring_to_front()
    except Exception as exc:
        log.warning("Could not leave the browser on the booking page: %s", exc)
        return
    log.warning("Browser left on the booking page. Finish within %d seconds...", seconds)
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(5)
        try:
            text = site.page_text(portal.page).lower()
        except Exception:
            continue
        if "confermat" in text or "riepilogo" in text:
            log.info("A confirmation screen is visible - looks booked from the browser.")
            return
