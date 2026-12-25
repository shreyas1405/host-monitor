"""Alert channels. Each takes one event dict; optional ones do nothing until configured."""
import json
import logging
import os
import urllib.request
from pathlib import Path
from typing import Callable, List

LOG_PATH = Path("logs") / "alerts.log"
TIMEOUT_SECONDS = 5


def format_event(event: dict) -> str:
    port = f":{event['port']}" if event["port"] else ""
    error = f" - {event['error']}" if event["error"] else ""
    return f"[{event['event']}] {event['time']} - {event['target']} ({event['host']}{port}){error}"


def _post_json(url: str, payload: dict) -> None:
    if not url.startswith(("http://", "https://")):  # urllib would also open file:// URLs
        raise ValueError("alert URL must start with http:// or https://")
    request = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):  # nosec B310 # scheme checked above
        pass


def console(event: dict) -> None:
    logging.warning(format_event(event))


def file(event: dict) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(format_event(event) + "\n")


def webhook(event: dict) -> None:
    if url := os.environ.get("MONITOR_WEBHOOK_URL"):
        _post_json(url, event)


def telegram(event: dict) -> None:
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if token and chat:
        _post_json(f"https://api.telegram.org/bot{token}/sendMessage", {"chat_id": chat, "text": format_event(event)})


CHANNELS: List[Callable[[dict], None]] = [console, file, webhook, telegram]


def send(event: dict) -> None:
    for channel in CHANNELS:
        try:
            channel(event)
        except Exception as exc:  # one broken channel must not stop the others or the checks
            # Only the type: the message could contain the URL and with it a token.
            logging.error("Alert channel %s failed: %s", channel.__name__, type(exc).__name__)
