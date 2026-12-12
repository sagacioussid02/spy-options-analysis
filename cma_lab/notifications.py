"""Transport helpers for operator notifications."""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from urllib.parse import urlsplit


def _compact(value: object, limit: int = 300) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def send_ntfy_text(
    title: str,
    body: str,
    *,
    priority: str = "default",
    lookup: Callable[..., str | None] | None = None,
) -> dict[str, str]:
    if lookup is None:
        from lab import lab_env

        lookup = lab_env

    topic = (lookup("SPY_NTFY_TOPIC") or "").strip()
    if not topic:
        return {"status": "disabled", "detail": "SPY_NTFY_TOPIC is not configured."}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", topic):
        return {
            "status": "error",
            "detail": "SPY_NTFY_TOPIC must be 1-128 letters, digits, underscores, or hyphens.",
        }

    server = (lookup("SPY_NTFY_SERVER", "https://ntfy.sh") or "https://ntfy.sh").strip().rstrip("/")
    parsed = urlsplit(server)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return {
            "status": "error",
            "detail": "SPY_NTFY_SERVER must be an HTTPS base URL without credentials, query, or fragment.",
        }

    url = f"{server}/{urllib.parse.quote(topic, safe='')}"
    headers = {
        "Title": title.replace("\r", " ").replace("\n", " ")[:120],
        "Priority": priority,
        "Content-Type": "text/plain; charset=utf-8",
    }
    token = (lookup("SPY_NTFY_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        return {"status": "error", "detail": f"ntfy returned HTTP {exc.code}."}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "detail": _compact(f"ntfy request failed: {exc}", 300)}
    return {
        "status": "sent",
        "detail": f"Notification posted to configured ntfy server ({parsed.hostname}).",
    }
