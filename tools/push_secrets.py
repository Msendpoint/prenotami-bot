#!/usr/bin/env python
"""Push the repo secrets that GitHub Actions needs, from your local files.

    python tools/push_secrets.py                 # asks for the GitHub token
    GH_TOKEN=ghp_... python tools/push_secrets.py --repo owner/name

Reads config.yaml + sessions/state.json (or logs/state.b64) and creates:
    PRENOTAMI_STATE, PRENOTAMI_SERVICE_ID, PRENOTAMI_IMAP_USER,
    PRENOTAMI_IMAP_PASSWORD, PRENOTAMI_TELEGRAM_TOKEN,
    PRENOTAMI_TELEGRAM_CHAT_ID, PRENOTAMI_NTFY_TOPIC
"""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml
from nacl import encoding, public

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "Msendpoint/prenotami-bot"


def api(token: str, method: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "prenotami-bot-setup",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise SystemExit(f"GitHub API {method} {path} failed: {exc.code} {detail}")


def seal(public_key_b64: str, value: str) -> str:
    pk = public.PublicKey(public_key_b64.encode(), encoding.Base64Encoder)
    box = public.SealedBox(pk)
    return base64.b64encode(box.encrypt(value.encode("utf-8"))).decode()


def load_cfg() -> dict:
    path = ROOT / "config.yaml"
    if not path.exists():
        path = ROOT / "config.example.yaml"
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def session_blob() -> str | None:
    state = ROOT / "sessions" / "state.json"
    if state.exists():
        return base64.b64encode(state.read_bytes()).decode()
    b64 = ROOT / "logs" / "state.b64"
    if b64.exists():
        return b64.read_text(encoding="utf-8").strip()
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    token = args.token or getpass.getpass("GitHub token (repo + secrets:write): ").strip()
    if not token:
        print("No token given.")
        return 2

    cfg = load_cfg()
    svc = (cfg.get("service") or {})
    imap = (cfg.get("imap") or {})
    notify = (cfg.get("notify") or {})

    candidates: dict[str, str] = {}

    blob = session_blob()
    if blob:
        candidates["PRENOTAMI_STATE"] = blob
    else:
        print("! sessions/state.json missing - run: run.bat login && run.bat export-session")

    def add(name: str, value) -> None:
        if value not in (None, "", 0):
            candidates[name] = str(value)

    add("PRENOTAMI_SERVICE_ID", svc.get("id"))
    add("PRENOTAMI_IMAP_USER", imap.get("user"))
    add("PRENOTAMI_IMAP_PASSWORD", imap.get("password"))
    add("PRENOTAMI_TELEGRAM_TOKEN", notify.get("telegram_token"))
    add("PRENOTAMI_TELEGRAM_CHAT_ID", notify.get("telegram_chat_id"))
    add("PRENOTAMI_NTFY_TOPIC", notify.get("ntfy_topic"))

    # Allow ad-hoc additions:  KEY=VALUE  on the command line
    for extra in sys.argv[1:]:
        if "=" in extra and not extra.startswith("-"):
            k, v = extra.split("=", 1)
            candidates[k.strip().upper()] = v.strip()

    if not candidates:
        print("Nothing to upload.")
        return 1

    print(f"repo: {args.repo}")
    for name in sorted(candidates):
        shown = "(empty)" if not candidates[name] else f"{len(candidates[name])} chars"
        print(f"  {name:<28} {shown}")
    if args.dry_run:
        print("dry run - nothing sent.")
        return 0

    key = api(token, "GET", f"/repos/{args.repo}/actions/secrets/public-key")
    for name, value in candidates.items():
        encrypted = seal(key["key"], value)
        api(token, "PUT", f"/repos/{args.repo}/actions/secrets/{name}",
            {"encrypted_value": encrypted, "key_id": key["key_id"]})
        print(f"  set {name}")

    print("\nDone. Check with: GitHub -> Settings -> Secrets and variables -> Actions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
