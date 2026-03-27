#!/usr/bin/env python3
"""
alertmanager-discord: Alertmanager webhook → Discord bridge.

Env vars:
  DISCORD_WEBHOOK       (required) Discord webhook URL
  LISTEN_ADDRESS        (default: 0.0.0.0:9094)
  DISCORD_USERNAME      (default: Alertmanager)
  DISCORD_AVATAR_URL    (optional)
  VERBOSE               (optional, set to "true" to log payloads)
"""

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

DISCORD_WEBHOOK   = os.environ.get("DISCORD_WEBHOOK", "").strip()
LISTEN_ADDRESS    = os.environ.get("LISTEN_ADDRESS", "0.0.0.0:9094")
DISCORD_USERNAME  = os.environ.get("DISCORD_USERNAME", "Alertmanager")
DISCORD_AVATAR    = os.environ.get("DISCORD_AVATAR_URL", "")
VERBOSE           = os.environ.get("VERBOSE", "").lower() in ("true", "on", "1")

# Discord embed colours (decimal)
COLOR_FIRING   = 13697028   # #D10000 – red
COLOR_RESOLVED = 3581519    # #36A64F – green
COLOR_UNKNOWN  = 8421504    # #808080 – grey

# Discord limits: max 10 embeds per message
DISCORD_MAX_EMBEDS = 10

# ── Helpers ───────────────────────────────────────────────────────────────────

def status_color(status: str) -> int:
    return {
        "firing":   COLOR_FIRING,
        "resolved": COLOR_RESOLVED,
    }.get(status.lower(), COLOR_UNKNOWN)


def severity_icon(labels: dict, status: str) -> str:
    if status == "resolved":
        return "💚"
    sev = labels.get("severity", "").lower()
    return {"critical": "🔥", "warning": "⚠️", "info": "ℹ️"}.get(sev, "🔥")


def truncate(value: str, limit: int = 1024) -> str:
    return value if len(value) <= limit else value[:limit - 1] + "…"


# ── Embed builders ────────────────────────────────────────────────────────────

def build_header_embed(data: dict) -> dict:
    status        = data.get("status", "unknown")
    alerts        = data.get("alerts", [])
    group_labels  = data.get("groupLabels", {})
    common_labels = data.get("commonLabels", {})
    external_url  = data.get("externalURL", "")

    firing_count = sum(1 for a in alerts if a.get("status") == "firing")
    alertname    = group_labels.get("alertname") or common_labels.get("alertname", "Unknown")
    icon         = severity_icon(common_labels, status)
    status_str   = "FIRING" if status == "firing" else "RESOLVED"

    embed: dict = {
        "title": f"[{status_str}:{firing_count}] {alertname} {icon}",
        "color": status_color(status),
    }

    parsed = urlparse(external_url)
    if parsed.scheme and parsed.netloc and "." in (parsed.hostname or ""):
        embed["url"] = external_url

    return embed


def build_alert_embed(alert: dict) -> dict:
    status      = alert.get("status", "unknown")
    labels      = alert.get("labels", {})
    annotations = alert.get("annotations", {})

    severity = labels.get("severity", "")
    summary  = annotations.get("summary", labels.get("alertname", "Unknown"))

    title = f"*Alert:* {summary}"
    if severity:
        title += f" - `{severity}`"

    embed: dict = {
        "title":  title,
        "color":  status_color(status),
        "fields": [],
    }

    # Message and Description annotations
    for key in ("message", "description"):
        value = annotations.get(key, "").strip()
        if value:
            embed["fields"].append({
                "name":   f"*{key.title()}:*",
                "value":  truncate(value),
            })

    # Labels as bullet list under Details (alertname already in header)
    # skip_labels = {"alertname"}
    # label_lines = [
    #     f"• *{k}:* `{v}`"
    #     for k, v in sorted(labels.items())
    #     if k not in skip_labels and not k.startswith("container_label_")
    # ]
    # embed["fields"].append({
    #     "name":   "*Details:*",
    #     "value":  truncate("\n".join(label_lines)) if label_lines else "-",
    #     "inline": False,
    # })

    if alert.get("startsAt") and alert["startsAt"] != "0001-01-01T00:00:00Z":
        embed["timestamp"] = alert["startsAt"]

    return embed


# ── Message builder ───────────────────────────────────────────────────────────

def build_discord_messages(data: dict) -> list[dict]:
    alerts = data.get("alerts", [])

    # Order: firing first, then resolved, then unknown
    ordered = []
    for s in ("firing", "resolved"):
        ordered.extend(a for a in alerts if a.get("status") == s)
    ordered.extend(a for a in alerts if a.get("status") not in ("firing", "resolved"))

    header   = build_header_embed(data)
    embeds   = [build_alert_embed(a) for a in ordered]

    messages = []

    # First message: header + up to (MAX-1) alert embeds
    first_chunk = embeds[:DISCORD_MAX_EMBEDS - 1]
    msg: dict = {"embeds": [header] + first_chunk}
    if DISCORD_USERNAME:
        msg["username"] = DISCORD_USERNAME
    if DISCORD_AVATAR:
        msg["avatar_url"] = DISCORD_AVATAR
    messages.append(msg)

    # Remaining alert embeds in subsequent messages
    for i in range(DISCORD_MAX_EMBEDS - 1, len(embeds), DISCORD_MAX_EMBEDS):
        chunk = embeds[i:i + DISCORD_MAX_EMBEDS]
        msg = {"embeds": chunk}
        if DISCORD_USERNAME:
            msg["username"] = DISCORD_USERNAME
        if DISCORD_AVATAR:
            msg["avatar_url"] = DISCORD_AVATAR
        messages.append(msg)

    return messages


# ── Discord poster ────────────────────────────────────────────────────────────

def post_to_discord(payload: dict):
    body = json.dumps(payload).encode()
    if VERBOSE:
        log.info("→ Discord payload: %s", body.decode())

    req = Request(
        DISCORD_WEBHOOK,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (alertmanager-discord, 1.0)",
        },
        method="POST",
    )
    try:
        with urlopen(req) as resp:
            status        = resp.status
            response_body = resp.read().decode()
        if VERBOSE:
            log.info("← Discord response %d: %s", status, response_body)
        if status not in (200, 204):
            log.error("Discord returned %d: %s", status, response_body)
    except HTTPError as e:
        response_body = e.read().decode()
        log.error("Discord returned %d: %s", e.code, response_body)
        raise


# ── HTTP Handler ──────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # silence default access log
        log.debug(format, *args)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)

        if VERBOSE:
            log.info("← Alertmanager payload: %s", raw.decode())

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            log.error("Bad JSON from Alertmanager: %s", e)
            self.send_response(400)
            self.end_headers()
            return

        try:
            messages = build_discord_messages(data)
            for msg in messages:
                post_to_discord(msg)
        except Exception as e:
            log.exception("Failed to forward alert: %s", e)
            self.send_response(500)
            self.end_headers()
            return

        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"alertmanager-discord ok\n")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    if not DISCORD_WEBHOOK:
        raise SystemExit("DISCORD_WEBHOOK environment variable is required")

    host, _, port_str = LISTEN_ADDRESS.rpartition(":")
    host = host or "0.0.0.0"
    port = int(port_str or 9094)

    log.info("Listening on %s:%d", host, port)
    server = HTTPServer((host, port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
