# Prenot@mi bot - container image
#
# Runs real, *headed* Chromium inside a virtual display (Xvfb). Headless Chrome
# is fingerprinted and CAPTCHA'd by the portal's bot manager; headed-in-Xvfb
# reports a normal user agent.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PRENOTAMI__BROWSER__HEADLESS=false \
    PRENOTAMI__BROWSER__CHANNEL=bundled \
    PRENOTAMI__BROWSER__STORAGE_STATE=sessions/state.json \
    PRENOTAMI__MONITOR__INTERACTIVE=false

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium

COPY . .

VOLUME ["/app/logs", "/app/sessions"]

CMD ["xvfb-run", "-a", "python", "main.py", "run"]
