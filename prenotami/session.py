"""Real Chrome session with a persistent profile (survives logins)."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright

from .config import Config

BASE_URL = "https://prenotami.esteri.it"
LOGIN_URL = BASE_URL + "/"


class WafBlocked(RuntimeError):
    """Radware bot-manager interstitial: needs a human CAPTCHA."""


class LoginRequired(RuntimeError):
    """Session is gone and the caller asked for a non-interactive run."""


class Portal:
    def __init__(self, cfg: Config, log: logging.Logger) -> None:
        self.cfg = cfg
        self.log = log
        self.profile_dir: Path = cfg.resolve_path("browser.profile_dir", ".browser-profile")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw: Playwright | None = None
        self._ctx: BrowserContext | None = None
        self._browser = None
        self._page: Page | None = None
        self._last_nav: float = 0.0
        # When set, the browser runs stateless and borrows a saved session
        # (cookies) from this file - that is how a cloud runner skips the login.
        self.state_file: Path | None = (
            cfg.resolve_path("browser.storage_state", "sessions/state.json")
            if cfg.get("browser.storage_state")
            else None
        )

    # -- lifecycle -------------------------------------------------------
    def start(self) -> "Portal":
        if self._ctx is not None:
            return self
        self._pw = sync_playwright().start()
        headless = bool(self.cfg.get("browser.headless", False))
        if headless:
            self.log.warning(
                "Headless mode is configured. The site blocks headless Chrome with a "
                "CAPTCHA; if that happens, set browser.headless: false."
            )
        width = int(self.cfg.get("browser.width", 1280))
        height = int(self.cfg.get("browser.height", 900))
        configured = self.cfg.get("browser.channel", "chrome")
        configured = None if str(configured).lower() in ("bundled", "chromium", "none") else configured
        wanted = [configured, "chrome", "msedge", None]
        errors: list[str] = []
        seen: set[str | None] = set()
        proxy = self._proxy()
        locale = self.cfg.get("browser.locale", "it-IT")
        timezone = self.cfg.get("browser.timezone", "Europe/Rome")
        viewport = {"width": width, "height": height}
        for channel in wanted:
            if channel in seen:
                continue
            seen.add(channel)
            try:
                if self.state_file is not None:
                    stored = str(self.state_file) if self.state_file.exists() else None
                    if stored is None:
                        self.log.warning(
                            "No saved session at %s - the portal will need a login.",
                            self.state_file,
                        )
                    self._browser = self._pw.chromium.launch(
                        channel=channel,
                        headless=headless,
                        proxy=proxy,
                        ignore_default_args=["--enable-automation"],
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                    self._ctx = self._browser.new_context(
                        storage_state=stored,
                        locale=locale,
                        timezone_id=timezone,
                        viewport=viewport,
                    )
                else:
                    self._ctx = self._pw.chromium.launch_persistent_context(
                        user_data_dir=str(self.profile_dir),
                        channel=channel,
                        headless=headless,
                        proxy=proxy,
                        locale=locale,
                        timezone_id=timezone,
                        viewport=viewport,
                        ignore_default_args=["--enable-automation"],
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                self.log.info(
                    "Browser started (%s, %s session).",
                    channel or "bundled chromium",
                    "saved-cookie" if self.state_file is not None else "profile",
                )
                break
            except Exception as exc:
                errors.append(f"{channel or 'bundled'}: {exc}")
                self._browser = None
        if self._ctx is None:
            raise RuntimeError(
                "Could not start Chrome. Close any Chrome window using the bot profile "
                "and try again.\n" + "\n".join(errors)
            )

        self._ctx.set_default_timeout(45_000)
        self._ctx.set_default_navigation_timeout(60_000)
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        return self

    @property
    def page(self) -> Page:
        if self._page is None:
            raise RuntimeError("Portal.start() was not called")
        return self._page

    def close(self) -> None:
        try:
            self.persist_state()
        except Exception as exc:
            self.log.debug("could not save session state: %s", exc)
        try:
            if self._ctx is not None:
                self._ctx.close()
        except Exception:
            pass
        self._ctx = None
        self._page = None
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        self._browser = None
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None

    # -- session portability ---------------------------------------------
    def persist_state(self, path: Path | None = None) -> Path | None:
        """Write cookies/localStorage to a portable JSON file (for cloud runs)."""
        target = path or self.state_file
        if target is None or self._ctx is None:
            return None
        try:
            cookies = [c for c in self._ctx.cookies() if "esteri.it" in c.get("domain", "")]
        except Exception:
            return None
        if not cookies:
            self.log.warning("No portal cookies in this session - not saving state.")
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        self._ctx.storage_state(path=str(target))
        self.log.info("Session saved to %s (%d cookies).", target, len(cookies))
        return target

    def _proxy(self) -> dict | None:
        server = self.cfg.get("browser.proxy.server")
        if not server:
            return None
        proxy: dict[str, str] = {"server": server}
        if self.cfg.get("browser.proxy.username"):
            proxy["username"] = str(self.cfg.get("browser.proxy.username"))
            proxy["password"] = str(self.cfg.get("browser.proxy.password", ""))
        return proxy

    def restart(self) -> None:
        self.log.info("Restarting browser...")
        self.close()
        time.sleep(2)
        self.start()

    # -- navigation ------------------------------------------------------
    def goto(self, path: str = "/", tries: int = 2):
        url = BASE_URL + path
        last_error: Exception | None = None
        for attempt in range(tries):
            try:
                resp = self.page.goto(url, wait_until="domcontentloaded")
                self._last_nav = time.time()
                self.raise_if_waf()
                return resp
            except WafBlocked:
                raise
            except Exception as exc:
                last_error = exc
                if attempt + 1 < tries:
                    time.sleep(2)
        raise RuntimeError(f"Could not open {url}: {last_error}")

    def screenshot(self, folder: Path, name: str) -> Path | None:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{time.strftime('%Y%m%d-%H%M%S')}_{name}.png"
        try:
            self.page.screenshot(path=str(target), full_page=False)
            return target
        except Exception as exc:
            self.log.debug("screenshot failed: %s", exc)
            return None

    # -- state -----------------------------------------------------------
    def raise_if_waf(self) -> None:
        try:
            url = self.page.url or ""
            title = self.page.title() or ""
        except Exception:
            return
        if "validate.perfdrive.com" in url or "Radware" in title:
            raise WafBlocked(
                "Radware bot manager shows a CAPTCHA. Solve it in the open browser "
                "window (and avoid VPN/proxy); the bot will continue once it clears."
            )

    def is_logged_in(self) -> bool:
        try:
            url = self.page.url or ""
            if "prenotami.esteri.it" not in url:
                return False
            if self.page.locator("#pingid-button").count() > 0:
                return False
            if url.rstrip("/").endswith("/Services"):
                return True
            for selector in ("a[href='/Services']", "a[href='/BookingCalendar']",
                             "a[href*='ogout']"):
                if self.page.locator(selector).count() > 0:
                    return True
            body = (self.page.inner_text("body") or "").lower()
            return "esci" in body or "log out" in body or "logout" in body
        except Exception:
            return False

    def ensure_on_portal(self, interactive: bool = True, refresh_after: float = 600) -> None:
        """Stay on one already-loaded portal page when possible.

        Full page loads are what the bot manager scores; the JSON endpoints can be
        called from the current document, so only re-navigate occasionally.
        """
        url = self.page.url or ""
        fresh = (time.time() - self._last_nav) < refresh_after
        if "prenotami.esteri.it" in url and fresh:
            self.raise_if_waf()
            return
        self.ensure_ready(interactive=interactive)

    def open_services(self, interactive: bool = True, timeout: float = 600) -> None:
        """Navigate to /Services, surviving the WAF interstitial if it appears."""
        try:
            self.goto("/Services")
        except WafBlocked:
            if not interactive:
                raise LoginRequired("Bot-check CAPTCHA on /Services; a human must solve it.")
            if not self.wait_for_waf_clear(timeout):
                raise LoginRequired("Bot-check CAPTCHA was not cleared in time.")
            self.goto("/Services")
        if not self.is_logged_in():
            raise LoginRequired("Not logged in (or /Services redirected away).")

    def wait_for_waf_clear(self, timeout: float = 900) -> bool:
        self.log.warning(
            "CAPTCHA/bot-check detected. Solve it in the browser window; waiting up to %d min.",
            timeout // 60,
        )
        deadline = time.time() + timeout
        self.bring_to_front()
        while time.time() < deadline:
            time.sleep(5)
            try:
                url = self.page.url or ""
                title = self.page.title() or ""
            except Exception:
                continue
            if "validate.perfdrive.com" not in url and "Radware" not in title:
                self.log.info("Bot check cleared.")
                return True
        return False

    def bring_to_front(self) -> None:
        try:
            self.page.bring_to_front()
        except Exception:
            pass

    # -- login -----------------------------------------------------------
    def ensure_ready(self, interactive: bool = True, timeout: float = 900) -> None:
        """Make sure we have a logged-in session on the portal.

        Always lands on the home page first: deep-linking to /Services without a
        valid session triggers the WAF CAPTCHA.
        """
        try:
            self.goto("/")
        except WafBlocked:
            if not interactive:
                raise LoginRequired("Bot-check CAPTCHA present; a human must solve it.")
            if self.wait_for_waf_clear(timeout):
                self.goto("/")

        if self.is_logged_in():
            self.open_services(interactive=interactive, timeout=timeout)
            return

        if not interactive:
            raise LoginRequired(
                "Not logged in. Run `python main.py login` once in a browser window."
            )

        self.log.warning(
            "Not logged in. In the browser window: click 'Effettuare il Login', finish the "
            "SSO login (and any email code), and come back here. Waiting up to %d min...",
            timeout // 60,
        )
        self.bring_to_front()
        deadline = time.time() + timeout
        last_nudge = 0.0
        while time.time() < deadline:
            time.sleep(3)
            if self.is_logged_in():
                break
            if time.time() - last_nudge > 60:
                last_nudge = time.time()
                remaining = int(deadline - time.time())
                self.log.info("Still waiting for login... (%ds left)", remaining)
                # Nudge the page towards the portal login if we drifted somewhere odd.
                try:
                    if "esteri.it" not in (self.page.url or ""):
                        self.goto("/")
                except Exception:
                    pass
        else:
            raise LoginRequired("Timed out waiting for login.")

        self.open_services(interactive=True, timeout=timeout)
        self.log.info("Logged in and ready.")
