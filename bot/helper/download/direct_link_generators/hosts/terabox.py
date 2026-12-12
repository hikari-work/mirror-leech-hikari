"""Terabox direct link handler: scrape the gateway, fetch the CDN directly.

The bot keeps its own Terabox session (``Config.TERABOX_NDUS``) so no relay is
needed: the listing is scraped with that session, and each file's ``dlink`` is
fetched straight from the CDN with the ``ndus`` cookie header. When no cookie is
configured the gateway mints the links with its own pool and hands back the
session in ``download.cookie``, which the same header reuses.
"""

from json import loads
from os import path as ospath
from random import uniform
from time import sleep

from requests import Session

from .._common import (
    LOGGER,
    Config,
    DirectDownloadLinkException,
    gateway_headers,
    gateway_url,
    user_agent,
)
from ..registry import register

_TERABOX_DOMAINS = (
    "terabox.com",
    "nephobox.com",
    "4funbox.com",
    "mirrobox.com",
    "momerybox.com",
    "teraboxapp.com",
    "1024tera.com",
    "terabox.app",
    "gibibox.com",
    "goaibox.com",
    "terasharelink.com",
    "teraboxlink.com",
    "freeterabox.com",
    "1024terabox.com",
    "teraboxshare.com",
    "terafileshare.com",
    "terabox.club",
)

_API_TIMEOUT = 120
"""Seconds to wait on one scrape, well past the gateway's own 85s budget.

At the old 30s the request timed out before the gateway had finished, so a
single slow scrape was fatal and the share read as dead.
"""

TERABOX_ATTEMPTS = 3
TERABOX_MAX_RETRY_DELAY = 30

# The anti-bot gate: a gated dlink answers HTTP 200 with a ~114 byte
# ``{"errno":400141,"errmsg":"need verify"}`` document instead of the file, so a
# download has to be judged by its body and not by its status.
TERABOX_GATE_ERRNO = 400141
TERABOX_PROBE_BYTES = 2048
TERABOX_PROBE_TIMEOUT = 30

# "Come back later" statuses. A bulk used to give up on the first 429 and report
# the share as dead, which is how half a batch could fail while every link in it
# was fine.
TERABOX_RETRY_STATUSES = (408, 425, 429)


def terabox_retryable_status(status: int) -> bool:
    """A gateway hiccup or a rate limit; not a share that is really gone."""
    return status >= 500 or status in TERABOX_RETRY_STATUSES


def terabox_retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Seconds to wait before attempt+1, jittered.

    The jitter is the point: a bulk scrapes in lockstep, so a fixed sleep only
    reschedules the same burst.
    """
    if retry_after:
        try:
            return min(float(retry_after), TERABOX_MAX_RETRY_DELAY) + uniform(0, 1.5)
        except (TypeError, ValueError):
            pass
    return min(2**attempt, TERABOX_MAX_RETRY_DELAY) + uniform(0, 1.5)


def _build_header(download_info: dict, header_cookie: str = "") -> list[str]:
    """The CDN request header as a list of "Key: value" lines, cookie first.

    Cookie precedence: the gateway's ``X-Terabox-Cookies`` response header, then
    the ``download`` block, then ``Config.TERABOX_NDUS``. The first is what the
    dlinks were actually minted with, so it wins; the last is only a fallback for
    a gateway that reported no session at all.
    """
    cookie = (header_cookie or download_info.get("cookie") or "").strip()
    if not cookie:
        name = (download_info.get("cookie_name") or "").strip()
        value = (download_info.get("cookie_value") or "").strip()
        if name and value:
            cookie = f"{name}={value}"
    if not cookie and (ndus := (Config.TERABOX_NDUS or "").strip()):
        cookie = f"ndus={ndus}"

    header = [
        f"User-Agent: {(download_info.get('user_agent') or '').strip() or user_agent}",
        "Referer: https://www.terabox.com/",
    ]
    if cookie:
        header.insert(0, f"Cookie: {cookie}")
    return header


def terabox_gate_body(data: bytes) -> bool:
    """Whether *data* is Terabox's anti-bot document rather than the file's bytes.

    A gated dlink answers HTTP 200 with a ~114 byte ``{"errno":400141,
    "errmsg":"need verify"}`` instead of the file, which is why the gate has to
    be read from the body: the status says the download worked.
    """
    if b"400141" not in data:
        return False
    try:
        payload = loads(data.decode("utf-8", "replace"))
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("errno") == TERABOX_GATE_ERRNO


def terabox_gated(session: Session, url: str, header: list[str]) -> bool:
    """One ranged read of *url*: is the CDN answering with the gate?

    Fail-open on purpose: a probe that cannot read is no evidence of a gate, and
    failing a whole share over a probe hiccup costs more than the junk it looks
    for. The header is the one the download itself will use, because the gate is
    a property of the session, not of the URL.
    """
    try:
        headers = dict(line.split(": ", 1) for line in header)
        headers["Range"] = f"bytes=0-{TERABOX_PROBE_BYTES - 1}"
        # Plain bytes, because aria2 sends no Accept-Encoding either and a
        # gzipped gate document hides the errno this looks for. Measured on the
        # CDN: one dlink answered a request with HTTP 200 and gzipped JSON.
        headers["Accept-Encoding"] = "identity"
        with session.get(
            url, headers=headers, timeout=TERABOX_PROBE_TIMEOUT, stream=True
        ) as resp:
            data = resp.raw.read(TERABOX_PROBE_BYTES) or b""
    except Exception:
        return False
    return terabox_gate_body(data)


def terabox_read(
    session: Session, params: dict, nocache: bool = False
) -> tuple[dict | None, str, str | None, bool, str | None]:
    """Read the gateway scrape and classify what came back.

    Returns ``(response, header_cookie, reason, retryable, retry_after)``. A
    gateway hiccup or a rate limit is worth another attempt, a share that is
    really gone is not; ``retry_after`` is the gateway's own hint when it sent
    one, and ``header_cookie`` is the session the dlinks were minted with, which
    the gateway reports as ``X-Terabox-Cookies``.

    ``nocache`` asks the gateway to skip its stored answer. The gateway keeps a
    failed response for a while, which is longer than this module's own retry
    window: without this, every attempt would be served the same stored failure
    and a transient hiccup would read as a dead share. Only a retry sets it, so
    the first attempt still takes the cached answer.
    """
    if nocache:
        params = {**params, "nocache": "1"}
    try:
        resp = session.get(
            gateway_url("/api/v1/scrape/terabox"),
            params=params,
            headers=gateway_headers(),
            timeout=_API_TIMEOUT,
        )
    except Exception as e:
        return None, "", e.__class__.__name__, True, None

    header_cookie = ""
    resp_headers = getattr(resp, "headers", None)
    if resp_headers:
        header_cookie = resp_headers.get("X-Terabox-Cookies", "")
    retry_after = resp_headers.get("Retry-After") if resp_headers else None
    retryable = terabox_retryable_status(resp.status_code)

    try:
        response = resp.json()
    except Exception:
        reason = f"HTTP {resp.status_code} (non-JSON response)"
        return None, "", reason, retryable, retry_after

    if not response.get("success"):
        reason = response.get("error") or f"HTTP {resp.status_code}"
        return None, "", reason, retryable, retry_after

    warning = response.get("warning", "")
    files = [f for f in (response.get("files") or []) if f.get("dlink")]
    if not files:
        reason = warning.split(";")[0] if warning else "No download links found"
        # A listed share with no dlinks in it is a final answer -- but the
        # status still decides: the gateway answers a throttled scrape with 429,
        # and that is worth another attempt however the body reads.
        return None, "", reason, retryable, retry_after

    return response, header_cookie, None, False, None


def _share_params(source: str) -> dict:
    """The gateway query for one share, with the configured session when set."""
    params = {"q": source}
    if ndus := (Config.TERABOX_NDUS or "").strip():
        params["ndus"] = ndus
    return params


def _resolve_share(
    params: dict, wanted: str = ""
) -> tuple[dict, list[dict], list[str]]:
    """Scrape until a scrape hands back a session the CDN actually serves.

    Answers ``(response, files, header)``. "Usable" is decided by the CDN, not by
    the gateway: a listing full of dlinks can still download as errno 400141
    documents, so the probe turns that into the retry the gateway cache alone
    cannot give -- a fresh scrape is minted under a fresh session. *wanted* picks
    which dlink to probe by filename (the per-file retry); empty probes the first.
    Raises ``DirectDownloadLinkException`` once the attempts are spent.
    """
    reason, retryable, retry_after = "unknown error", False, None
    with Session() as session:
        for attempt in range(1, TERABOX_ATTEMPTS + 1):
            response, header_cookie, reason, retryable, retry_after = terabox_read(
                session, params, nocache=attempt > 1
            )
            if response:
                files = [f for f in (response.get("files") or []) if f.get("dlink")]
                header = _build_header(response.get("download") or {}, header_cookie)
                if wanted:
                    probe = next((f for f in files if f.get("name") == wanted), None)
                else:
                    probe = files[0] if files else None
                if probe is None or not terabox_gated(session, probe["dlink"], header):
                    return response, files, header
                reason, retryable = "Terabox anti-bot gate: need verify", True
            if not retryable or attempt == TERABOX_ATTEMPTS:
                break
            delay = terabox_retry_delay(attempt, retry_after)
            LOGGER.info(
                f"Terabox: {reason}, retrying in {delay:.1f}s "
                f"[{attempt}/{TERABOX_ATTEMPTS}]"
            )
            sleep(delay)
    raise DirectDownloadLinkException(f"ERROR: {reason}")


def terabox_refresh(source: str, filename: str) -> tuple[str, list[str]] | None:
    """Re-mint one file's dlink after the CDN answered it with the gate.

    The downloader calls this once per gated file; ``None`` means the share
    cannot hand that file over and the file counts as failed.
    """
    try:
        _, files, header = _resolve_share(_share_params(source), wanted=filename)
    except DirectDownloadLinkException as e:
        LOGGER.warning(f"Terabox: could not re-mint {filename}: {e}")
        return None
    for file in files:
        if file.get("name") == filename:
            return file["dlink"], header
    return None


def _collect_contents(files: list[dict], source: str) -> tuple[list[dict], int]:
    """Flatten the gateway's file list into ``contents`` entries and a total size."""
    contents: list[dict] = []
    total_size = 0
    for file in files:
        contents.append(
            {
                "path": ospath.dirname(file.get("path", "")).lstrip("/"),
                "filename": file.get("name", ""),
                "url": file["dlink"],
                # The downloader re-mints a single file through this when the CDN
                # answers it with the gate instead of the file.
                "source": source,
            }
        )
        try:
            total_size += int(file.get("size") or 0)
        except (TypeError, ValueError):
            pass
    return contents, total_size


@register(*_TERABOX_DOMAINS, order=35)
def terabox(url: str) -> str | tuple[str, list[str]] | dict:
    if "/file/" in url:
        return url

    response, files, header = _resolve_share(_share_params(url))

    # The gateway's own session wins: it is the one the dlinks were minted with.
    # Config.TERABOX_NDUS is only the fallback when the header is absent.
    if not any(line.startswith("Cookie:") for line in header):
        LOGGER.warning(
            f"Terabox: no cookie for CDN; dlinks may 403. {response.get('warning', '')}"
        )

    contents, total_size = _collect_contents(files, url)
    details = {
        "contents": contents,
        "title": response.get("title", ""),
        "total_size": total_size,
    }

    if not details["title"]:
        details["title"] = details["contents"][0]["filename"]

    LOGGER.info(f"Terabox: listed {len(files)} file(s), direct CDN download")

    if len(details["contents"]) == 1:
        return details["contents"][0]["url"], header

    details["header"] = "\n".join(header)
    return details
