"""Filester single-file resolver via the gateway.

The gateway answers ``/api/v1/scrape/filester?q=<page url>`` with the file's name
and a CDN link that carries a 30-minute token (``expires_in`` 1800), so the link is
minted here and fetched right after: one link is one file, and nothing downstream
waits long enough to need a ``lazy`` entry. The CDN wants no header set, unlike
doodstream's.

``filester.sh`` serves the same files as ``filester.me`` but the endpoint's URL
allowlist rejects it, so the query is rewritten onto the host the gateway accepts.
A ``/f/<slug>`` folder link is not a file link: the endpoint rejects it and that
reason is what the user gets.
"""

from __future__ import annotations

from random import uniform
from time import sleep
from typing import Any
from urllib.parse import urlparse

from requests import Session

from .._common import (
    DirectDownloadLinkException,
    gateway_headers,
    gateway_url,
    safe_name,
    safe_stem,
)
from ..registry import register

FILESTER_PATH = "/api/v1/scrape/filester"
FILESTER_DOMAINS = ("filester.me", "filester.si", "filester.gg", "filester.sh")
# The alias the endpoint's allowlist accepts, and what a .sh link is rewritten to.
FILESTER_HOST = "filester.me"
FILESTER_ATTEMPTS = 3
FILESTER_MAX_RETRY_DELAY = 30
FILESTER_TIMEOUT = 90
FILESTER_RETRY_STATUSES = (408, 425, 429)
FILESTER_RATE_LIMIT_HINTS = (
    "rate limit",
    "rate-limit",
    "too many request",
    "slow down",
)
ScrapeAnswer = tuple[dict[str, Any] | None, str | None, bool, str | None]


def filester_query(url: str) -> str:
    """The URL to ask the gateway for: a ``.sh`` alias rewritten onto the host its
    allowlist accepts, every other spelling untouched."""
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if hostname != "filester.sh" and not hostname.endswith(".filester.sh"):
        return url
    return parsed._replace(netloc=FILESTER_HOST).geturl()


def filester_retryable_status(status: int) -> bool:
    """A gateway hiccup or a rate limit; not a removed file."""
    return status >= 500 or status in FILESTER_RETRY_STATUSES


def filester_rate_limited(reason: str) -> bool:
    """The gateway also reports a rate limit as HTTP 200 + success: false."""
    text = str(reason).lower()
    return any(hint in text for hint in FILESTER_RATE_LIMIT_HINTS)


def filester_retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Seconds to wait before attempt+1, jittered."""
    if retry_after:
        try:
            return min(float(retry_after), FILESTER_MAX_RETRY_DELAY) + uniform(0, 1.5)
        except (TypeError, ValueError):
            pass
    return min(2**attempt, FILESTER_MAX_RETRY_DELAY) + uniform(0, 1.5)


def filester_read(session: Session, target: str, nocache: bool = False) -> ScrapeAnswer:
    """Read the endpoint for one link and classify what came back.

    Returns ``(response, reason, retryable, retry_after)``: the JSON envelope when
    it carries a ``direct_url``, otherwise the reason and whether another attempt is
    worth it. ``nocache`` asks the gateway to skip its stored answer and is only set
    by a retry -- the gateway keeps a failed response longer than this module's
    retry window, so without it every attempt is served the same stored failure.
    """
    params = {"q": target}
    if nocache:
        params["nocache"] = "1"
    try:
        resp = session.get(
            gateway_url(FILESTER_PATH),
            params=params,
            headers=gateway_headers(),
            timeout=FILESTER_TIMEOUT,
        )
    except Exception as e:
        return None, e.__class__.__name__, True, None

    resp_headers = getattr(resp, "headers", None)
    retry_after = resp_headers.get("Retry-After") if resp_headers else None
    retryable = filester_retryable_status(resp.status_code)

    try:
        response = resp.json()
    except Exception:
        return (
            None,
            f"HTTP {resp.status_code} (non-JSON response)",
            retryable,
            retry_after,
        )

    if not response.get("success"):
        reason = response.get("error") or f"HTTP {resp.status_code}"
        return None, reason, retryable or filester_rate_limited(reason), retry_after
    if not str(response.get("direct_url") or "").startswith("http"):
        return None, "no direct link in response", False, None
    return response, None, False, None


def filester_scrape(session: Session, target: str) -> dict[str, Any]:
    """Scrape one link, backing off on the answers worth retrying.

    Raises with the last reason once the attempts are spent, or as soon as one
    answer is final -- a removed file is not worth a third request.
    """
    reason = "unknown error"
    for attempt in range(1, FILESTER_ATTEMPTS + 1):
        response, reason, retryable, retry_after = filester_read(
            session, target, nocache=attempt > 1
        )
        if response:
            return response
        if not retryable or attempt == FILESTER_ATTEMPTS:
            break
        sleep(filester_retry_delay(attempt, retry_after))
    raise DirectDownloadLinkException(f"ERROR: {reason}")


@register(*FILESTER_DOMAINS, order=95)
def filester(url: str) -> dict[str, Any]:
    """Resolve one filester file page to the signed CDN link it points at."""
    with Session() as session:
        response = filester_scrape(session, filester_query(url))

    code = str(response.get("file_code") or "")
    name = safe_name(response.get("name"), code or "filester")
    return {
        "contents": [
            {"path": "", "filename": name, "url": str(response["direct_url"])}
        ],
        "title": safe_stem(name, code or "filester"),
        "total_size": 0,
    }
