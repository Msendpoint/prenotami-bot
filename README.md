# Prenot@mi slot watcher & booker

A self-hosted bot for [prenotami.esteri.it](https://prenotami.esteri.it/Reservation) that

1. keeps a **real, logged-in Chrome session** alive (the login is SSO + Google reCAPTCHA, so a
   human does the login once and the bot reuses the profile),
2. asks the portal's own JSON endpoints whether your service has free slots — **without reloading
   pages**, which is what keeps it under the bot-detection radar,
3. pings you the moment a slot opens (Telegram / ntfy push / desktop popup),
4. optionally **completes the booking for you**: picks the first free date and time, requests the
   OTP, reads the code from your mailbox over IMAP, and submits — or, if you prefer, just leaves
   the browser parked on the booking page for you to click through.

---

## Read this first (honest limits)

* **This automates your own account.** That is still a grey area for the portal's terms of use.
  Accounts have been locked for aggressive automation. Keep the polling interval civil
  (3–5 min is the default) and never run several accounts from one machine.
* **The login cannot be automated reliably** (SSO + reCAPTCHA Enterprise). The bot deliberately
  does not try to beat the CAPTCHA: it opens a window, you log in, it takes over. Sessions expire,
  so occasionally you will be asked to log in again.
* **Radware (the site's bot manager) can challenge the browser** with a CAPTCHA after unusual
  traffic. When that happens the bot pauses and waits for you to solve it in the window, then
  continues. Avoid VPNs/proxies.
* **Automatic booking is best-effort.** It depends on the portal's private endpoints staying the
  same, and on the OTP arriving quickly. If the final submit is rejected, the bot stops there with
  the browser on the booking page and the OTP already in hand, so you finish in a few clicks.
* Slots are released unpredictably by each consulate — there is no schedule this bot can predict.

---

## Quick start

Already installed here: Python venv, Playwright and Chrome are set up.

```bat
cd C:\Users\Admin\Desktop\prenotami-bot

:: 1. log in once (a Chrome window opens - finish the SSO login there)
run.bat login

:: 2. find your service id
run.bat services

:: 3. edit config.yaml -> service.id: <the id>
:: 4. single check
run.bat check

:: 5. monitor (Ctrl+C to stop)
run.bat run
```

`run.bat` is just `python main.py <command>` inside the venv. Any command works the same way.

## Commands

| Command | What it does |
|---|---|
| `login` | Opens Chrome, waits while you finish the SSO login, stores the session in `.browser-profile/`. |
| `services` | Lists the services on your account with their numeric ids. Pick the one you want. |
| `check` | One availability check. Exit code 0 = slot(s) free, 1 = none, 2 = could not tell. |
| `run` | The monitor loop. Alerts you and (if enabled) books. `--once` for a single pass. |
| `book` | Force a booking attempt right now. |
| `probe` | Records the portal's own requests while you click through by hand (see *Tuning*). |
| `export-session` | Writes the saved login to `sessions/state.json` + `logs/state.b64` for a cloud host. |

Flags: `--config path.yaml`, `--interval 120`, `--no-headless` (force a visible window; the default
config already does that), `--timeout 900` (how long to wait for you to log in).

## Configuration (`config.yaml`)

Only two things are required to start monitoring:

```yaml
service:
  id: "1234"        # from `run.bat services`
```

The parts that matter:

| Key | Meaning |
|---|---|
| `monitor.interval_seconds` | Base delay between checks (default 180). Jitter of ±30 % is added. |
| `monitor.months_ahead` | How many months of calendar to scan per check (default 4). |
| `monitor.active_hours` | e.g. `"07:00-23:00"` to only poll during waking hours. |
| `booking.auto_book` | `false` = alert + park the browser on the booking page. `true` = try to book alone. |
| `booking.dry_run` | `true` = do everything except the final submit (safe rehearsal). |
| `booking.otp_method` | `imap` (automatic) or `manual` (you type the code). |
| `booking.prefer` | `any`, `morning` or `afternoon`. |
| `notify.telegram_*` | Telegram bot token + chat id. |
| `notify.ntfy_topic` | A secret topic on [ntfy.sh](https://ntfy.sh) — easiest phone push, no account. |
| `notify.desktop` | Popup + beep on this PC. |

### Turning on automatic booking

1. **Notifications** (strongly recommended — a slot found at 03:00 is useless if you sleep
   through it):
   * Telegram: talk to `@BotFather` → `/newbot` → copy the token. Get your chat id from
     `@userinfobot`. Send your bot `/start` once.
   * or ntfy: install the ntfy app, subscribe to a random long topic, put it in `notify.ntfy_topic`.
2. **Mailbox access for the OTP.** The portal emails a 6-digit code at submit time. Use an
   *app password*, never your main password:
   * Gmail: Google Account → Security → 2-Step Verification → App passwords.
     Then set `imap.user`, `imap.password` (`imap.host` is auto-detected as `imap.gmail.com`).
   * Outlook/Yahoo/iCloud are auto-detected too; otherwise set `imap.host` yourself.
3. Set `booking.auto_book: true`, keep `booking.dry_run: true` for the first slot to watch the
   flow in the logs, then flip it to `false`.

What a successful automatic booking looks like in the logs / `logs/events.jsonl`:

```
[check #41] 1 free date(s): 12/01/2027
OTP requested (status 200)
OTP found in email: 483920
Submitting booking...
  insert attempt selectedHour='9:0+-+11:30' -> 200
Screenshot: logs\screens\20261225-074512_booking_result.png
BOOKED 12/01/2027 9:00-11:30 (confirmation page seen)
```

## How it works

```
login once ──► persistent Chrome profile (.browser-profile)
                     │
      every ~3 min   ▼
   POST /Services/Booking/{id}          ← the same call the PRENOTA button makes
        ├── redirect to /Services  → "everything booked", sleep, repeat
        └── redirect to /BookingCalendar
                 │
                 ▼
   POST /BookingCalendar/RetrieveCalendarAvailability   (per month)
                 │  first date with SlotLiberi > 0
                 ▼
   POST /BookingCalendar/RetrieveTimeSlots  →  pick a slot
                 ▼
   GET  /BookingCalendar/GenerateOTP  →  code via IMAP  →  POST /BookingCalendar/InsertNewBooking
                 ▼
            screenshot + Telegram/ntfy/desktop alert
```

The availability probe is literally the "PRENOTA" click: if the portal has nothing it bounces you
back to `/Services`, which is how the bot knows. Everything runs as `fetch()` from the already-open
page, so the bot normally performs **zero page loads between checks** — much gentler than bots that
reload the page.

## Running it unattended

### On this PC

* Windows: Task Scheduler → *Run only when user is logged on* → action
  `C:\Users\Admin\Desktop\prenotami-bot\run.bat run`, start in the project folder.
  A visible session is required (the browser must exist and the CAPTCHA must be solvable).
* Keep the machine awake (Power & sleep → *Never*), or the timer and Chrome get throttled.
* A locked screen is fine; a logged-out Windows session is not.
* Don't run two copies against the same profile — Chrome will refuse to open it.

### Run it in the cloud (no PC required)

**What can be fully automatic:** everything after the login — polling, slot detection, OTP, the
booking itself. **What cannot:** the login itself. This is not a limitation of this bot, it is the
portal: the sign-in is an SSO round trip through `iam.esteri.it` with a Google reCAPTCHA Enterprise
token. No honest tool can "type your password" past that. So the design is: **log in once, anywhere,
and ship the resulting cookies to the server.**

```bat
run.bat login            :: local, one time - finishes the SSO login in a window
run.bat export-session   :: writes sessions/state.json + logs/state.b64
```

From then on the server needs no display and no human: it starts Chrome, injects those cookies,
and polls. The cookies are refreshed by every run and re-exported, so a healthy session lasts weeks.

**Four ways to host it, and what to expect:**

| Host | Cost | Will the bot manager accept it? | Verdict |
|---|---|---|---|
| GitHub Actions | free | ❌ usually not — Azure/datacenter IPs get CAPTCHA'd, and cron drifts 5–15 min | Good for *watching* if you're lucky; bad for a race decided in seconds |
| Cheap VPS (Hetzner, Oracle free tier) | €0–5/mo | ⚠️ depends on the IP range — EU consumer-ish ranges often pass | Best value; add a proxy if challenged |
| VPS + residential proxy | +€3–10/mo | ✅ looks like a home connection | The only "cloud" setup that behaves like your laptop |
| Raspberry Pi / old laptop at home | free (electricity) | ✅ your own residential IP, best score | Highest success rate, still "not your main PC" |

#### Option A — VPS with Docker (recommended)

```bash
# on your PC
scp -r prenotami-bot user@your-vps:~/
scp prenotami-bot/sessions/state.json user@your-vps:~/prenotami-bot/sessions/

# on the VPS
cd ~/prenotami-bot
cp .env.example .env && nano .env     # service id, IMAP app password, Telegram, auto_book=true
docker compose up -d --build
docker compose logs -f
```

The image runs **headed Chromium inside Xvfb**, so the user agent is a normal browser rather than
`HeadlessChrome`. If the portal still challenges the IP, put a residential proxy in `.env`:

```
PRENOTAMI__BROWSER__PROXY__SERVER=http://gateway.provider.com:8000
PRENOTAMI__BROWSER__PROXY__USERNAME=...
PRENOTAMI__BROWSER__PROXY__PASSWORD=...
```

#### Option B — GitHub Actions (free, with caveats)

1. Push this folder to a **private** repo.
2. `run.bat export-session`, then set the secrets (the workflow is already in
   `.github/workflows/monitor.yml`):

```bash
gh secret set PRENOTAMI_STATE          < logs/state.b64
gh secret set PRENOTAMI_SERVICE_ID     --body 1234
gh secret set PRENOTAMI_IMAP_USER      --body you@gmail.com
gh secret set PRENOTAMI_IMAP_PASSWORD  --body xxxxxxxxxxxxxxxx
gh secret set PRENOTAMI_TELEGRAM_TOKEN --body 123:abc
gh secret set PRENOTAMI_TELEGRAM_CHAT_ID --body 123456789
```

3. Actions → *prenotami-monitor* → *Run workflow* to test. It then runs every 10 minutes, parks the
   refreshed session and logs as an artifact, and pings you through Telegram/ntfy.

Expect the first runs to tell you `bot-check CAPTCHA` — that is the datacenter IP, not a bug in the
bot. Scheduled runs are also best-effort: GitHub can delay them by 5–15 minutes, which is fatal for
slot races. Treat this option as a free experiment, not the plan.

#### Refreshing the login (the only recurring interaction)

When a run reports `session expired`, repeat the two local commands and push the new state:

* VPS: `scp sessions/state.json user@vps:~/prenotami-bot/sessions/` then `docker compose restart`
* GitHub: `run.bat export-session` and re-set the `PRENOTAMI_STATE` secret

That happens on the order of weeks, not minutes — and the bot tells you by notification when it is
needed instead of failing silently.

#### Config for servers

`monitor.interactive: false` (or `PRENOTAMI__MONITOR__INTERACTIVE=false`) makes every run strictly
non-blocking: no waiting for a human to log in, no waiting 30 minutes on a CAPTCHA. It alerts and
exits instead, so cron/restart loops behave.

## Tuning / troubleshooting

| Symptom | What to do |
|---|---|
| `Bot-check CAPTCHA` / "Accesso temporaneamente limitato" | Solve the CAPTCHA in the window; the bot resumes. Then stop using VPN, raise the interval, and leave it alone for a while. |
| `Not logged in` / session died | Run `run.bat login` (or leave the loop running: it waits for you). |
| `Missing config value: service.id` | Run `run.bat services` and copy the id. |
| Booking POST rejected (`logs/booking-*.json`) | The private endpoint changed shape. Run `run.bat probe`, click PRENOTA → pick a date/time by hand, and send me the `logs/probe-*.jsonl` — the payloads are then easy to update. In the meantime the browser is left on the booking page for you. |
| No OTP email found | Check the app password, that the mailbox is the one registered on Prenot@mi, and `imap.sender`. Use `booking.otp_method: manual` as a fallback. |
| Slot found but gone on submit | Normal — someone clicked faster. The loop keeps watching. |

## Files

```
main.py                 CLI
config.yaml             your settings (copy of config.example.yaml)
prenotami/session.py    Chrome profile / saved-cookie session, login, WAF handling
prenotami/site.py       the portal's internal endpoints (all in-page fetch)
prenotami/booking.py    scan → pick → OTP → submit
prenotami/otp.py        IMAP OTP reader
prenotami/notify.py     Telegram / ntfy / desktop
Dockerfile              headed Chromium in Xvfb (cloud image)
docker-compose.yml      one-command server deploy
.github/workflows/      GitHub Actions cron variant
.env.example            secrets for container / CI mode (PRENOTAMI__* vars)
logs/                   prenotami.log, events.jsonl, screens/, booking-*.json, probe-*.jsonl
sessions/               state.json — the exported login (treat like a password)
.browser-profile/       your logged-in Chrome profile — keep it, don't share it
```

Secrets in config: any setting can be overridden from the environment as
`PRENOTAMI__SECTION__KEY` (double underscore), e.g.
`PRENOTAMI__IMAP__PASSWORD`, `PRENOTAMI__BROWSER__PROXY__SERVER`. Env wins over the file, which is
how the container and CI get their credentials without a config file at all.
