"""Akirabox single-file resolver via the gateway.

The gateway returns the CDN URL plus the ``referer`` it must be fetched with;
aria2 only follows the URL, so the handler forwards that header as a "Key:
value" line (``direct_listener`` merges entry ``headers`` into its options).
"""

from __future__ import annotations

from random import uniform
from time import sleep
from typing import Any
from urllib.parse import unquote, urlparse

from requests import Session

from .._common import (
    DirectDownloadLinkException,
    gateway_headers,
    gateway_url,
    safe_name,
    safe_stem,
)
from ..registry import register

AKIRABOX_PATH = "/api/v1/bypass/akirabox"
AKIRABOX_DOMAINS = ("akirabox.to", "akirabox.com")
AKIRABOX_REFERER = "https://akirabox.to/"
AKIRABOX_ATTEMPTS = 3
AKIRABOX_MAX_RETRY_DELAY = 30
AKIRABOX_TIMEOUT = 90
AKIRABOX_RETRY_STATUSES = (408, 425, 429, 502, 503, 504)
AKIRABOX_TRANSIENT_HINTS = (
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


def akirabox_retryable_status(status: int) -> bool:
    """A gateway hiccup or a rate limit; not a rejected link."""
    return status >= 500 or status in AKIRABOX_RETRY_STATUSES


def akirabox_transient(reason: str) -> bool:
    """The gateway also reports transient failures as HTTP 500 + success: false."""
    text = str(reason).lower()
    return any(hint in text for hint in AKIRABOX_TRANSIENT_HINTS)


def akirabox_retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Seconds to wait before attempt+1, jittered."""
    if retry_after:
        try:
            return min(float(retry_after), AKIRABOX_MAX_RETRY_DELAY) + uniform(0, 1.5)
        except (TypeError, ValueError):
            pass
    return min(2**attempt, AKIRABOX_MAX_RETRY_DELAY) + uniform(0, 1.5)


def akirabox_filename(direct_url: str, fallback: str) -> str:
    """The last segment of ``/download/<token>/<filename>``, percent-decoded."""
    parts = [part for part in urlparse(direct_url).path.strip("/").split("/") if part]
    segment = unquote(parts[-1]) if len(parts) >= 3 else ""
    return safe_name(segment, fallback)


def akirabox_code(url: str) -> str:
    """The file code in ``/``<code>``/file``, or a bare code."""
    parts = [part for part in urlparse(url).path.strip("/").split("/") if part]
    return parts[0] if parts and parts[0] != "file" else ""


def akirabox_read(session: Session, target: str, nocache: bool = False) -> ScrapeAnswer:
    """Read the endpoint for one link and classify what came back."""
    params = {"url": target}
    if nocache:
        params["nocache"] = "1"
    try:
        resp = session.get(
            gateway_url(AKIRABOX_PATH),
            params=params,
            headers=gateway_headers(),
            timeout=AKIRABOX_TIMEOUT,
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
            akirabox_retryable_status(resp.status_code),
            retry_after,
        )

    if not response.get("success"):
        reason = response.get("error") or f"HTTP {resp.status_code}"
        retryable = (
            resp.status_code in AKIRABOX_RETRY_STATUSES
            or akirabox_transient(reason)
        )
        return None, reason, retryable, retry_after
    if not str(response.get("url") or "").startswith("http"):
        return None, "no direct link in response", False, None
    return response, None, False, None


def akirabox_scrape(session: Session, target: str) -> dict[str, Any]:
    """Scrape one link, backing off on the answers worth retrying."""
    reason = "unknown error"
    for attempt in range(1, AKIRABOX_ATTEMPTS + 1):
        response, reason, retryable, retry_after = akirabox_read(
            session, target, nocache=attempt > 1
        )
        if response:
            return response
        if not retryable or attempt == AKIRABOX_ATTEMPTS:
            break
        sleep(akirabox_retry_delay(attempt, retry_after))
    raise DirectDownloadLinkException(f"ERROR: {reason}")


@register(*AKIRABOX_DOMAINS, order=97)
def akirabox(url: str) -> dict[str, Any]:
    """Resolve one akirabox file page to the CDN link plus its Referer."""
    with Session() as session:
        response = akirabox_scrape(session, url)

    direct_url = str(response["url"])
    fallback = akirabox_code(url) or "akirabox"
    name = akirabox_filename(direct_url, fallback)
    referer = str(response.get("referer") or "").strip() or AKIRABOX_REFERER
    return {
        "contents": [
            {
                "path": "",
                "filename": name,
                "url": direct_url,
                "headers": [f"Referer: {referer}"],
            }
        ],
        "title": safe_stem(name, fallback),
        "total_size": 0,
    }
