"""In-page operations against the portal's own JSON endpoints.

Everything runs inside the logged-in page via fetch(), so cookies, WAF state and
session are exactly those of the real browser.
"""
from __future__ import annotations

import logging
from typing import Any

from playwright.sync_api import Page

BASE_URL = "https://prenotami.esteri.it"

_PRELUDE = r"""
const __base = location.origin;
const __pad = (n) => String(n).padStart(2, '0');
const __loose = (text) => {
  let v = text;
  for (let i = 0; i < 3; i++) {
    if (typeof v !== 'string') return v;
    try { v = JSON.parse(v); } catch (e) { return null; }
  }
  return v;
};
const __post = async (path, body, headers) => {
  const r = await fetch(__base + path, {
    method: 'POST',
    credentials: 'include',
    redirect: 'follow',
    headers: headers || {},
    body: body,
  });
  const text = await r.text();
  let pathname = '';
  try { pathname = new URL(r.url).pathname; } catch (e) { pathname = ''; }
  return {ok: r.ok, status: r.status, url: r.url, path: pathname, text: text};
};
const __jsonHeaders = {'content-type': 'application/json; charset=UTF-8', 'X-Requested-With': 'XMLHttpRequest'};
"""


class SiteError(RuntimeError):
    pass


def _eval(page: Page, body: str, arg: Any) -> Any:
    return page.evaluate("async (arg) => {\n" + _PRELUDE + "\n" + body + "\n}", arg)


# ---------------------------------------------------------------------------
# Services list
# ---------------------------------------------------------------------------
_LIST_SERVICES = r"""
return (() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="/Services/Booking/"]').forEach((a) => {
    const m = (a.getAttribute('href') || '').match(/\/Services\/Booking\/(\d+)/);
    if (!m || seen.has(m[1])) return;
    seen.add(m[1]);
    let label = '';
    const row = a.closest('tr') || a.closest('li') || a.closest('.row') || a.parentElement;
    if (row) label = (row.innerText || '').replace(/\s+/g, ' ').trim();
    if (!label) label = (a.innerText || '').replace(/\s+/g, ' ').trim();
    out.push({id: m[1], href: a.getAttribute('href'), label: label.slice(0, 160)});
  });
  return out;
})();
"""


def list_services(page: Page) -> list[dict[str, Any]]:
    page.goto(BASE_URL + "/Services", wait_until="domcontentloaded")
    items = page.evaluate("() => {" + _LIST_SERVICES + "}")
    return items or []


# ---------------------------------------------------------------------------
# Step 1: click "PRENOTA" (also acts as the availability probe)
# ---------------------------------------------------------------------------
_START_BOOKING = r"""
const fd = new FormData();
fd.append('IDServizioErogato', String(arg.service));
fd.append('PrivacyCheck', 'true');
fd.append('PrivacyCheck', 'false');
const r = await __post('/Services/Booking/' + arg.service, fd);
return {status: r.status, url: r.url, path: r.path, text: (r.text || '').slice(0, 1500)};
"""


def start_booking(page: Page, service_id: str) -> dict[str, Any]:
    return _eval(page, _START_BOOKING, {"service": str(service_id)})


_OPEN_BOOKING = r"""
const f = document.createElement('form');
f.method = 'POST';
f.action = '/Services/Booking/' + arg.service;
f.style.display = 'none';
[['IDServizioErogato', String(arg.service)], ['PrivacyCheck', 'true'], ['PrivacyCheck', 'false']]
  .forEach(([name, value]) => {
    const i = document.createElement('input');
    i.type = 'hidden'; i.name = name; i.value = value;
    f.appendChild(i);
  });
document.body.appendChild(f);
f.submit();
return true;
"""


def open_booking_page(page: Page, service_id: str) -> None:
    """Navigate the visible browser into the booking flow (like clicking PRENOTA)."""
    _eval(page, _OPEN_BOOKING, {"service": str(service_id)})
    try:
        page.wait_for_load_state("domcontentloaded", timeout=30_000)
    except Exception:
        pass


def classify_start(result: dict[str, Any]) -> str:
    """Return: calendar | full | queue | captcha | auth | error | http_<code>."""
    path = (result.get("path") or "").lower()
    url = (result.get("url") or "").lower()
    text = (result.get("text") or "").lower()
    status = int(result.get("status") or 0)

    if "perfdrive" in url:
        return "captcha"
    if "bookingcalendar" in path:
        return "calendar"
    if "sala d'attesa" in text or "waiting room" in text or "coda" in text:
        return "queue"
    if status in (401, 403):
        return "auth"
    if "pingid" in text or "effettuare il login" in text:
        return "auth"
    if path in ("/services", "/services/"):
        return "full"
    if path.startswith("/services/booking"):
        return "error"
    if status >= 500:
        return f"http_{status}"
    return "unknown"


# ---------------------------------------------------------------------------
# Step 2: calendar availability per month
# ---------------------------------------------------------------------------
_CALENDAR = r"""
const now = new Date();
const months = arg.months || 4;
const payloadFor = (style, d) => {
  const iso = d.getFullYear() + '-' + __pad(d.getMonth() + 1) + '-01T00:00:00';
  if (style === 0) return {_Servizio: arg.service, selectedDay: iso};
  if (style === 1) return {idService: arg.service, selectedDay: iso};
  return {_Servizio: arg.service, selectedDay: d};
};
const post = (payload) => __post(
  '/BookingCalendar/RetrieveCalendarAvailability',
  JSON.stringify(payload),
  __jsonHeaders
);

let style = -1;
const result = {style: -1, items: [], auth: true, months: [], errors: []};

for (let i = 0; i < months; i++) {
  const d = new Date(now.getFullYear(), now.getMonth() + i, 1);
  let last = null;
  let parsed = null;

  if (style >= 0) {
    last = await post(payloadFor(style, d));
    parsed = __loose(last.text);
  } else {
    for (let s = 0; s < 3; s++) {
      last = await post(payloadFor(s, d));
      parsed = __loose(last.text);
      if (Array.isArray(parsed)) { style = s; result.style = s; break; }
      if (last.status === 401 || last.status === 403) break;
      if ((last.text || '').trim().startsWith('<')) break;
    }
  }

  result.months.push({
    month: d.getFullYear() + '-' + __pad(d.getMonth() + 1),
    status: last ? last.status : 0,
    sample: last ? (last.text || '').slice(0, 220) : '',
  });

  if (last && (last.status === 401 || last.status === 403)) result.auth = false;

  if (Array.isArray(parsed)) {
    for (const item of parsed) {
      if (!item || typeof item !== 'object') continue;
      const free = Number(item.SlotLiberi ?? item.slotLiberi ?? 0) || 0;
      const dateStr = item.DateLibere ?? item.dateLibere ?? '';
      let iso = '';
      const m = String(dateStr).match(/(\d{2})\/(\d{2})\/(\d{4})/);
      if (m) iso = m[3] + '-' + m[2] + '-' + m[1];
      result.items.push({raw: item, free: free, dateStr: String(dateStr), iso: iso});
    }
  } else if (last) {
    result.errors.push({month: d.getMonth() + 1, status: last.status,
                        sample: (last.text || '').slice(0, 220)});
  }
}

result.style = style;
return result;
"""


def calendar_availability(
    page: Page, service_id: str, months: int = 4
) -> dict[str, Any]:
    return _eval(page, _CALENDAR, {"service": str(service_id), "months": int(months)})


# ---------------------------------------------------------------------------
# Step 3: time slots for a free date
# ---------------------------------------------------------------------------
_TIME_SLOTS = r"""
const variants = [
  {idService: arg.service, selectedDay: arg.day},
  {_Servizio: arg.service, selectedDay: arg.day},
];
let last = null;
for (const payload of variants) {
  last = await __post('/BookingCalendar/RetrieveTimeSlots', JSON.stringify(payload), __jsonHeaders);
  const data = __loose(last.text);
  if (Array.isArray(data)) {
    return {ok: true, status: last.status, slots: data, payload: payload};
  }
}
return {ok: false, status: last ? last.status : 0, sample: last ? (last.text || '').slice(0, 400) : ''};
"""


def time_slots(page: Page, service_id: str, day: str) -> dict[str, Any]:
    return _eval(page, _TIME_SLOTS, {"service": str(service_id), "day": day})


# ---------------------------------------------------------------------------
# Step 4: OTP
# ---------------------------------------------------------------------------
_OTP = r"""
const r = await fetch(__base + '/BookingCalendar/GenerateOTP', {
  method: 'GET', credentials: 'include', redirect: 'follow',
  headers: {'X-Requested-With': 'XMLHttpRequest'},
});
const text = await r.text();
return {ok: r.ok, status: r.status, text: (text || '').slice(0, 800), data: __loose(text)};
"""


def generate_otp(page: Page) -> dict[str, Any]:
    return _eval(page, _OTP, {})


# ---------------------------------------------------------------------------
# Step 5: submit the booking
# ---------------------------------------------------------------------------
_INSERT = r"""
const slot = arg.slot;
const datePart = String(slot.Data || slot.data || '').split(' ')[0];
const parts = datePart.split('/');
if (parts.length !== 3) return {ok: false, attempts: [{error: 'unparsable date: ' + datePart}]};
const [dd, mm, yyyy] = parts;
const h1 = Number(slot.OrarioInizioFascia.Hours), m1 = Number(slot.OrarioInizioFascia.Minutes);
const h2 = Number(slot.OrarioFineFascia.Hours), m2 = Number(slot.OrarioFineFascia.Minutes);

const hourFormats = [
  `${h1}:${m1}+-+${h2}:${m2}`,
  `${__pad(h1)}:${__pad(m1)} - ${__pad(h2)}:${__pad(m2)}`,
  `${__pad(h1)}:${__pad(m1)}+-+${__pad(h2)}:${__pad(m2)}`,
  `${__pad(h1)}:${__pad(m1)}`,
];

const attempts = [];
for (const selectedHour of hourFormats) {
  const body = new FormData();
  body.append('idCalendarioGiornaliero', slot.IDCalendarioServizioGiornaliero);
  body.append('selectedDay', `${yyyy}-${mm}-${dd}`);
  body.append('selectedHour', selectedHour);
  body.append('code', arg.otp);
  const r = await __post('/BookingCalendar/InsertNewBooking', body);
  const lowered = (r.text || '').toLowerCase();
  const looksLikeError = /errore|error|non .*possibile|scadut|invalid/.test(lowered);
  attempts.push({selectedHour: selectedHour, status: r.status, path: r.path,
                 url: r.url, snippet: (r.text || '').slice(0, 400)});
  if (r.ok && !looksLikeError) {
    return {ok: true, status: r.status, url: r.url, path: r.path,
            text: (r.text || '').slice(0, 1500), attempts: attempts};
  }
  if (r.ok && looksLikeError) break;   // a 2xx with an error body: do not hammer it
}
return {ok: false, attempts: attempts};
"""


def insert_booking(page: Page, slot: dict[str, Any], otp: str) -> dict[str, Any]:
    return _eval(page, _INSERT, {"slot": slot, "otp": str(otp)})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def page_text(page: Page) -> str:
    try:
        return (page.inner_text("body") or "").strip()
    except Exception:
        return ""


def looks_booked(page: Page, log: logging.Logger) -> bool:
    """Best-effort confirmation check after a successful InsertNewBooking."""
    try:
        page.goto(BASE_URL + "/BookingCalendar", wait_until="domcontentloaded")
        text = page_text(page).lower()
    except Exception as exc:
        log.debug("confirmation check failed: %s", exc)
        return False
    positive = ["confermat", "prenotazione effettuata", "riepilogo", "appuntamento"]
    negative = ["non ci sono", "nessun", "nessuna prenotazione", "seleziona"]
    hits_pos = [w for w in positive if w in text]
    hits_neg = [w for w in negative if w in text]
    return bool(hits_pos) and not hits_neg
