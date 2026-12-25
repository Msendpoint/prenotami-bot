#!/usr/bin/env python
"""Prenot@mi slot monitor and booking bot.

    python main.py login      # one-time (and whenever the session dies)
    python main.py services   # find your service id
    python main.py check      # single availability check
    python main.py run        # monitor, alert, optionally book
    python main.py book       # force a booking attempt now
    python main.py probe      # record the portal's own requests (tuning)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from prenotami import site
from prenotami.booking import (
    attempt_booking,
    get_service_id,
    open_for_manual_booking,
    scan,
)
from prenotami.config import Config, ConfigError
from prenotami.logbook import Journal, setup_logging
from prenotami.notify import Notifier
from prenotami.session import LoginRequired, Portal, WafBlocked
from prenotami.util import in_active_hours, minutes_until_active, sleep_with_jitter

PORTAL_URL = "https://prenotami.esteri.it/Services"


def build(args) -> tuple[Config, Path, "logging.Logger", Journal, Notifier]:
    cfg = Config.load(args.config)
    if args.headless is not None:
        cfg.data["browser"]["headless"] = args.headless
    log_dir = cfg.resolve_path("logging.dir", "logs")
    log = setup_logging(log_dir, cfg.get("logging.level", "INFO"))
    return cfg, log_dir, log, Journal(log_dir), Notifier(cfg, log)


def print_banner(cfg: Config, log) -> None:
    service = cfg.get("service.id", "?")
    name = cfg.get("service.name", "") or ""
    log.info("=" * 62)
    log.info("Prenot@mi bot | service %s %s", service, name)
    log.info("auto_book=%s dry_run=%s headless=%s", cfg.get("booking.auto_book", False),
             cfg.get("booking.dry_run", False), cfg.get("browser.headless", False))
    log.info("=" * 62)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def cmd_login(args, cfg, log_dir, log, journal, notifier) -> int:
    cfg.data["browser"]["headless"] = False  # login always needs a window
    portal = Portal(cfg, log)
    try:
        portal.start()
        portal.ensure_ready(interactive=True, timeout=args.timeout)
        log.info("Session stored in %s", portal.profile_dir)
        state = portal.persist_state()
        if state:
            log.info("Portable session written to %s", state)
            log.info("For a cloud run: base64 that file into a secret "
                     "(see README -> Run it in the cloud).")
        log.info("Check it with: python main.py services")
        return 0
    finally:
        portal.close()


def cmd_export_session(args, cfg, log_dir, log, journal, notifier) -> int:
    """Dump the existing Chrome profile's cookies to a portable JSON file."""
    import base64

    target = cfg.resolve_path("browser.storage_state", "sessions/state.json")
    saved_mode = cfg.data["browser"].get("storage_state")
    cfg.data["browser"]["storage_state"] = ""   # force the persistent profile
    portal = Portal(cfg, log)
    try:
        portal.start()
        portal.ensure_ready(interactive=True, timeout=args.timeout)
        path = portal.persist_state(target)
        if not path:
            log.error("No session to export - run `login` first.")
            return 1
        blob = base64.b64encode(path.read_bytes()).decode()
        (log_dir / "state.b64").write_text(blob, encoding="utf-8")
        log.info("Wrote %s", path)
        log.info("Base64 copy: %s", log_dir / "state.b64")
        log.info("Use that file's contents as the PRENOTAMI_STATE secret.")
        return 0
    finally:
        cfg.data["browser"]["storage_state"] = saved_mode
        portal.close()


def cmd_services(args, cfg, log_dir, log, journal, notifier) -> int:
    portal = Portal(cfg, log)
    try:
        portal.start()
        portal.ensure_ready(interactive=True, timeout=args.timeout)
        items = site.list_services(portal.page)
        if not items:
            log.warning("No bookable services found on /Services for this account.")
            return 1
        log.info("%-8s %s", "ID", "SERVICE")
        for item in items:
            log.info("%-8s %s", item["id"], item["label"] or "(no label)")
        out = log_dir / "services.json"
        out.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("Saved to %s - put the id in config.yaml -> service.id", out)
        return 0
    finally:
        portal.close()


def cmd_check(args, cfg, log_dir, log, journal, notifier) -> int:
    get_service_id(cfg)  # fail before opening a browser window
    portal = Portal(cfg, log)
    try:
        portal.start()
        result = scan(portal, cfg, log, interactive=bool(cfg.get("monitor.interactive", True)))
        log.info("Result: %s", result.summary)
        print(json.dumps(
            {"outcome": result.outcome, "available": result.available,
             "dates": [d.get("dateStr") for d in result.dates],
             "detail": result.detail, "checked_at": result.checked_at},
            ensure_ascii=False, indent=2))
        journal.add("check", outcome=result.outcome, available=result.available,
                    dates=[d.get("iso") for d in result.dates])
        if result.available:
            return 0
        return 1 if result.available is False else 2
    finally:
        portal.close()


def cmd_book(args, cfg, log_dir, log, journal, notifier) -> int:
    get_service_id(cfg)
    portal = Portal(cfg, log)
    try:
        portal.start()
        result = attempt_booking(portal, cfg, log, log_dir)
        log.info("%s: %s", "OK" if result.ok else "FAILED", result.message)
        journal.add("booking_attempt", ok=result.ok, message=result.message,
                    date=result.date, time=result.time_range)
        notifier.notify("Prenot@mi booking", result.message, url=PORTAL_URL)
        notifier.wait()
        return 0 if result.ok else 1
    finally:
        portal.close()


def cmd_run(args, cfg, log_dir, log, journal, notifier) -> int:
    get_service_id(cfg)
    print_banner(cfg, log)
    interval = float(args.interval or cfg.get("monitor.interval_seconds", 180))
    jitter = float(cfg.get("monitor.jitter", 0.3))
    auto = bool(cfg.get("booking.auto_book", False))
    interactive = bool(cfg.get("monitor.interactive", True))
    stop_after = bool(cfg.get("monitor.stop_after_booking", True))
    max_errors = int(cfg.get("monitor.max_errors_before_restart", 3))
    active_hours = cfg.get("monitor.active_hours")

    portal = Portal(cfg, log)
    portal.start()
    errors = 0
    last_state: str | None = None
    checks = 0

    try:
        try:
            portal.ensure_ready(interactive=interactive)
        except LoginRequired as exc:
            if not interactive:
                # Cool down before exiting so a restart loop does not hot-spin
                # (container restart policy / cron).
                notifier.notify("Prenot@mi: no valid session", str(exc), url=PORTAL_URL)
                notifier.wait()
                if not args.once:
                    log.error("Exiting; cooling down 5 min before the next attempt.")
                    time.sleep(300)
            raise
        log.info("Monitoring every ~%ds (jitter %.0f%%). Ctrl+C to stop.", interval, jitter * 100)
        if (not args.once) and (notifier.cfg.get("notify.telegram_token")
                                or notifier.cfg.get("notify.ntfy_topic")):
            notifier.notify("Prenot@mi bot started",
                            f"Monitoring service {get_service_id(cfg)}. "
                            f"auto_book={auto}", url=PORTAL_URL)

        while True:
            if not in_active_hours(active_hours):
                wait = minutes_until_active(active_hours) or 300
                log.info("Outside active window (%s). Sleeping %d min.", active_hours, wait // 60)
                time.sleep(min(wait, 900))
                continue

            try:
                result = scan(portal, cfg, log, interactive=interactive)
                errors = 0
            except WafBlocked as exc:
                log.warning("%s", exc)
                if not interactive:
                    notifier.notify(
                        "Prenot@mi: bot-check CAPTCHA",
                        "This host/IP was challenged by the bot manager, and nobody is here "
                        "to solve it. Move to a residential IP or add browser.proxy.",
                        url=PORTAL_URL)
                    notifier.wait()
                    return 4
                notifier.notify("Prenot@mi: CAPTCHA needed", str(exc), url=PORTAL_URL)
                backoff = int(cfg.get("monitor.backoff_on_captcha_minutes", 30)) * 60
                if portal.wait_for_waf_clear(timeout=backoff + 300):
                    continue
                log.error("CAPTCHA not solved; restarting the browser session.")
                portal.restart()
                continue
            except LoginRequired as exc:
                log.warning("%s", exc)
                if not interactive:
                    notifier.notify(
                        "Prenot@mi: session expired",
                        "Log in again locally with `run.bat login`, then refresh the stored "
                        "session secret (PRENOTAMI_STATE).", url=PORTAL_URL)
                    notifier.wait()
                    return 3
                portal.ensure_ready(interactive=True, timeout=1800)
                continue
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                errors += 1
                log.error("Check failed (%d/%d): %s", errors, max_errors, exc)
                journal.add("error", message=str(exc))
                if errors >= max_errors:
                    portal.restart()
                    errors = 0
                sleep_with_jitter(interval, jitter)
                continue

            if result.outcome in ("auth", "captcha"):
                log.warning("Session problem (%s) - re-authenticating.", result.outcome)
                if not interactive:
                    notifier.notify(
                        "Prenot@mi: session expired",
                        "Log in again locally with `run.bat login`, then refresh the stored "
                        "session secret (PRENOTAMI_STATE).", url=PORTAL_URL)
                    notifier.wait()
                    return 3
                portal.ensure_ready(interactive=True, timeout=1800)
                continue

            checks += 1
            state = "available" if result.available else ("full" if result.available is False else "unknown")
            log.info("[check #%d] %s", checks, result.summary)
            if checks % 5 == 0:
                portal.persist_state()   # keep the cloud copy of the cookies fresh
            journal.add("check", outcome=result.outcome, available=result.available,
                        dates=[d.get("iso") for d in result.dates], summary=result.summary)

            if result.available is True:
                notifier.notify("Prenot@mi: SLOT AVAILABLE", result.summary, url=PORTAL_URL)
                journal.add("slot_found", summary=result.summary,
                            dates=[d.get("dateStr") for d in result.dates])
                if auto:
                    log.info("auto_book is on - attempting to book now.")
                    booking = attempt_booking(portal, cfg, log, log_dir, scan_result=result)
                    log.info("Booking: %s", booking.message)
                    journal.add("booking", ok=booking.ok, message=booking.message,
                                date=booking.date, time=booking.time_range)
                    notifier.notify(
                        "Prenot@mi: " + ("BOOKED" if booking.ok else "booking failed"),
                        booking.message, url=PORTAL_URL)
                    if booking.ok:
                        if stop_after:
                            log.info("Appointment booked - stopping. Details in %s", log_dir)
                            notifier.wait(15)
                            return 0
                    else:
                        open_for_manual_booking(portal, cfg, log,
                                                int(cfg.get("booking.assist_seconds", 600)))
                else:
                    open_for_manual_booking(portal, cfg, log,
                                            int(cfg.get("booking.assist_seconds", 600)))
                last_state = state
                continue

            if state == "unknown" and last_state != "unknown":
                notifier.notify(
                    "Prenot@mi: needs a look",
                    f"I could not read the booking page ({result.outcome}). "
                    "The browser is open - please check manually.", url=PORTAL_URL)

            if args.once:
                return 0

            last_state = state
            sleep_with_jitter(interval, jitter)

    except KeyboardInterrupt:
        log.info("Stopped by user.")
        return 130
    finally:
        portal.close()


def cmd_notify_test(args, cfg, log_dir, log, journal, notifier) -> int:
    notifier.notify(
        "Prenot@mi bot test",
        "If you can read this, alerts work. Slots will arrive here.",
        url=PORTAL_URL,
    )
    notifier.wait(15)
    log.info("Done. Check Telegram / ntfy / this screen for the message.")
    return 0


def cmd_probe(args, cfg, log_dir, log, journal, notifier) -> int:
    """Record every request the portal makes while you click through by hand."""
    portal = Portal(cfg, log)
    probe_path = log_dir / f"probe-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    try:
        portal.start()
        portal.ensure_ready(interactive=True, timeout=args.timeout)
        page = portal.page
        kh = open(probe_path, "a", encoding="utf-8")

        def write(record: dict) -> None:
            kh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            kh.flush()

        def on_request(req):
            if "prenotami.esteri.it" not in req.url:
                return
            if req.resource_type in ("xhr", "fetch") or req.method in ("POST", "PUT"):
                write({"dir": "out", "method": req.method, "url": req.url,
                       "type": req.resource_type, "post_data": req.post_data,
                       "headers": req.headers})

        def on_response(resp):
            if "prenotami.esteri.it" not in resp.url:
                return
            if resp.request.resource_type in ("xhr", "fetch") or resp.request.method == "POST":
                body = ""
                try:
                    if "json" in (resp.headers.get("content-type") or "") or len(
                            resp.request.post_data or "") > 0:
                        body = resp.text()[:4000]
                except Exception:
                    pass
                write({"dir": "in", "status": resp.status, "url": resp.url,
                       "body": body})

        page.on("request", on_request)
        page.on("response", on_response)
        portal.goto("/Services")
        portal.bring_to_front()
        print()
        print("Recorder is ON. In the browser window:")
        print("  1. click PRENOTA on your service")
        print("  2. pick a date and a time as far as the page allows")
        print("  3. do NOT confirm the final booking")
        print("Then press ENTER here.")
        try:
            input()
        except EOFError:
            pass
        kh.close()
        log.info("Recording saved to %s", probe_path)
        return 0
    finally:
        portal.close()


# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prenot@mi slot monitor / booker")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("--headless", dest="headless", action="store_true", default=None,
                        help="force headless (the portal usually blocks it)")
    parser.add_argument("--no-headless", dest="headless", action="store_false",
                        help="force a visible browser window")
    parser.add_argument("--timeout", type=int, default=900,
                        help="seconds to wait for manual login")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="open a browser and store the session")
    sub.add_parser("export-session", help="dump cookies to a portable JSON file")
    sub.add_parser("services", help="list your services and their ids")
    sub.add_parser("check", help="one availability check")
    sub.add_parser("book", help="attempt a booking right now")
    sub.add_parser("probe", help="record portal requests while you click through")
    sub.add_parser("notify-test", help="send a test notification")
    run_p = sub.add_parser("run", help="monitor for slots and book")
    run_p.add_argument("--once", action="store_true", help="stop after the first check")
    run_p.add_argument("--interval", type=float, default=None,
                       help="seconds between checks (overrides config)")

    args = parser.parse_args(argv)
    try:
        cfg, log_dir, log, journal, notifier = build(args)
    except ConfigError as exc:
        print(f"\nConfiguration problem:\n{exc}\n")
        return 2

    handlers = {
        "login": cmd_login,
        "export-session": cmd_export_session,
        "services": cmd_services,
        "check": cmd_check,
        "book": cmd_book,
        "run": cmd_run,
        "probe": cmd_probe,
        "notify-test": cmd_notify_test,
    }
    try:
        return handlers[args.command](args, cfg, log_dir, log, journal, notifier)
    except ConfigError as exc:
        print(f"\nConfiguration problem:\n{exc}\n")
        return 2
    except LoginRequired as exc:
        log.error("%s", exc)
        return 3
    except WafBlocked as exc:
        log.error("%s", exc)
        return 4
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
