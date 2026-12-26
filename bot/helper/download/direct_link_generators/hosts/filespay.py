"""Filespay single-file resolver via the gateway.

The gateway answers ``/api/v1/bypass/filespay?url=<page url>`` with a presigned
R2 URL whose ``response-content-disposition`` query parameter carries the real
filename; the URL object alone only says ``file.zip``. The disposition header is
therefore what names the download, and the path basename is the fallback.

``filespay.cc`` and ``fpsite.lat`` serve the same files; both are sent as given.
"""

from __future__ import annotations

from email.message import Message
from pathlib import PurePosixPath
from random import uniform
from time import sleep
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from requests import Session

from .._common import (
    DirectDownloadLinkException,
    gateway_headers,
    gateway_url,
    safe_name,
    safe_stem,
)
from ..registry import register

FILESPAY_PATH = "/api/v1/bypass/filespay"
FILESPAY_DOMAINS = ("filespay.cc", "fpsite.lat")
FILESPAY_ATTEMPTS = 3
FILESPAY_MAX_RETRY_DELAY = 30
FILESPAY_TIMEOUT = 90
FILESPAY_RETRY_STATUSES = (408, 425, 429, 502, 503, 504)
FILESPAY_TRANSIENT_HINTS = (
    "rate limit",
    "rate-limit",
    "too many request",
    "slow down",
    "timeout",
    "timed out",
    "temporarily",
    "try again",
)
ScrapeAnswer = tuple[dict[str, Any] | None, str | None, bool, str | None]


def filespay_retryable_status(status: int) -> bool:
    """A gateway hiccup or a rate limit; not a removed file."""
    return status >= 500 or status in FILESPAY_RETRY_STATUSES


def filespay_transient(reason: str) -> bool:
    """The gateway also reports transient failures as HTTP 500 + success: false."""
    text = str(reason).lower()
    return any(hint in text for hint in FILESPAY_TRANSIENT_HINTS)


def filespay_retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Seconds to wait before attempt+1, jittered."""
    if retry_after:
        try:
            return min(float(retry_after), FILESPAY_MAX_RETRY_DELAY) + uniform(0, 1.5)
        except (TypeError, ValueError):
            pass
    return min(2**attempt, FILESPAY_MAX_RETRY_DELAY) + uniform(0, 1.5)


def filespay_name(direct_url: str) -> str:
    """The filename the presigned URL asks the browser to save as."""
    parsed = urlparse(direct_url)
    values = parse_qs(parsed.query).get("response-content-disposition") or [""]
    msg = Message()
    msg["content-disposition"] = values[0]
    name = msg.get_filename() or ""
    return name or unquote(PurePosixPath(parsed.path).name)


def filespay_read(session: Session, target: str, nocache: bool = False) -> ScrapeAnswer:
    """Read the endpoint for one link and classify what came back.

    Returns ``(response, reason, retryable, retry_after)``: the JSON envelope when
    it carries a ``url``, otherwise the reason and whether another attempt is
    worth it. ``nocache`` asks the gateway to skip its stored answer and is only
    set by a retry.
    """
    params = {"url": target}
    if nocache:
        params["nocache"] = "1"
    try:
        resp = session.get(
            gateway_url(FILESPAY_PATH),
            params=params,
            headers=gateway_headers(),
            timeout=FILESPAY_TIMEOUT,
        )
    except Exception as e:
        return None, e.__class__.__name__, True, None

    resp_headers = getattr(resp, "headers", None)
    retry_after = resp_headers.get("Retry-After") if resp_headers else None

    try:
        response = resp.json()
    except Exception:
        return (
            None,
            f"HTTP {resp.status_code} (non-JSON response)",
            filespay_retryable_status(resp.status_code),
            retry_after,
        )

    if not response.get("success"):
        reason = response.get("error") or f"HTTP {resp.status_code}"
        retryable = (
            resp.status_code in FILESPAY_RETRY_STATUSES or filespay_transient(reason)
        )
        return None, reason, retryable, retry_after
    if not str(response.get("url") or "").startswith("http"):
        return None, "no direct link in response", False, None
    return response, None, False, None


def filespay_scrape(session: Session, target: str) -> dict[str, Any]:
    """Scrape one link, backing off on the answers worth retrying.

    Raises with the last reason once the attempts are spent, or as soon as one
    answer is final -- a missing page is not worth a third request.
    """
    reason = "unknown error"
    for attempt in range(1, FILESPAY_ATTEMPTS + 1):
        response, reason, retryable, retry_after = filespay_read(
            session, target, nocache=attempt > 1
        )
        if response:
            return response
        if not retryable or attempt == FILESPAY_ATTEMPTS:
            break
        sleep(filespay_retry_delay(attempt, retry_after))
    raise DirectDownloadLinkException(f"ERROR: {reason}")


@register(*FILESPAY_DOMAINS, order=96)
def filespay(url: str) -> dict[str, Any]:
    """Resolve one filespay file page to the presigned R2 link it points at."""
    with Session() as session:
        response = filespay_scrape(session, url)

    direct_url = str(response["url"])
    code = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    fallback = code or "filespay"
    name = safe_name(filespay_name(direct_url), fallback)
    return {
        "contents": [{"path": "", "filename": name, "url": direct_url}],
        "title": safe_stem(name, fallback),
        "total_size": 0,
    }
