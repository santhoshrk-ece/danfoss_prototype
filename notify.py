"""Best-effort remote notifications for new condition events.

Configured entirely through environment variables so a demo deployment can run
without any notification channel:

    TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID   -> Telegram message
    ALERT_WEBHOOK_URL                       -> JSON POST (Teams/Slack/n8n/...)

Delivery failures are returned, logged and stored in notification_log by the
caller. They never block or fail telemetry ingestion.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import requests

LOG = logging.getLogger("alerts")


def configured() -> bool:
    return bool(_telegram_ready() or os.getenv("ALERT_WEBHOOK_URL"))


def _telegram_ready() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))


def format_message(events: list[dict[str, Any]]) -> str:
    lines = [f"DriveWatch: {len(events)} new condition event(s)"]
    for event in events[:10]:
        lines.append(
            f"- [{event['severity']}] {event['drive_id']}: {event['title']} "
            f"({event.get('occurred_at', '')})"
        )
    if len(events) > 10:
        lines.append(f"... and {len(events) - 10} more")
    return "\n".join(lines)[:3900]


def deliver(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Send one summary per channel. Returns (channel, ok, detail) records."""
    if not events:
        return []

    results: list[dict[str, Any]] = []
    text = format_message(events)
    subject = f"{len(events)} new condition event(s)"

    if _telegram_ready():
        url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
        try:
            response = requests.post(
                url,
                json={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text, "disable_web_page_preview": True},
                timeout=6,
            )
            ok = response.status_code == 200
            results.append({"channel": "telegram", "subject": subject, "ok": ok, "detail": f"HTTP {response.status_code}"})
        except requests.RequestException as exc:
            results.append({"channel": "telegram", "subject": subject, "ok": False, "detail": str(exc)[:200]})

    webhook = os.getenv("ALERT_WEBHOOK_URL")
    if webhook:
        try:
            response = requests.post(
                webhook,
                json={"text": text, "events": events},
                timeout=6,
            )
            ok = 200 <= response.status_code < 300
            results.append({"channel": "webhook", "subject": subject, "ok": ok, "detail": f"HTTP {response.status_code}"})
        except requests.RequestException as exc:
            results.append({"channel": "webhook", "subject": subject, "ok": False, "detail": str(exc)[:200]})

    for result in results:
        if not result["ok"]:
            LOG.warning("Notification via %s failed: %s", result["channel"], result["detail"])
    return results
