"""Akirabox host: the gateway request it sends and what it makes of the answer.

An akirabox link is one file served from a CDN whose download URL needs the
gateway's ``referer`` header. The handler has three jobs the tests pin: ask
``/api/v1/bypass/akirabox?url=<link>`` for the signed URL, retry only the
answers worth retrying, and attach the ``Referer`` line aria2 must send.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parent.parent
LINK = "https://akirabox.com/N2p3DQ1kzMa5/file"
NAME = "Sacred.Gold.v252042.SteamGG.NET.zip"
DIRECT_URL = (
    "https://akirabox.com/download/tok/Sacred.Gold.v252042.SteamGG.NET.zip"
    "?expiration=1&t=2&s=3&b=4"
)
REFERER = "https://akirabox.to/"


class _Resp:
    def __init__(
        self, payload: object, status: int = 200, headers: dict | None = None
    ) -> None:
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload

    def json(self) -> object:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Session:
    """Replays the canned responses in order and records what was asked for."""

    def __init__(self, *responses: object) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url: str, **kwargs: object) -> object:
        self.calls.append({"url": url, **kwargs})
        if not self.responses:
            raise AssertionError("no canned response left")
        out = self.responses.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


@pytest.fixture
def akirabox(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load ``hosts/akirabox.py`` with its package stubbed out.

    Same recipe as the ``filespay`` fixture: the real package pulls in the
    whole generator chain, and this module only needs the gateway helpers plus
    the two name helpers whose behaviour the tests pin.
    """
    path = (
        _ROOT / "bot" / "helper" / "download" / "direct_link_generators" / "hosts"
        / "akirabox.py"
    )
    pkg = ModuleType("akirabox_stub")
    pkg.__path__ = []
    hosts_pkg = ModuleType("akirabox_stub.hosts")
    hosts_pkg.__path__ = []

    class DirectDownloadLinkException(Exception):
        pass

    media_exts = frozenset(
        (
            ".mp4", ".mkv", ".webm", ".mov", ".avi",
            ".m4v", ".ts", ".flv", ".wmv", ".m3u8",
        )
    )

    def _safe_name(name: str | None, fallback: str) -> str:
        from re import sub

        cleaned = sub(r'[<>:"/\\|?*\x00-\x1f]', "", (name or "").strip()).strip(" .")
        return cleaned[:200] or fallback

    def _safe_stem(title: str | None, fallback: str) -> str:
        from os import path as ospath

        stem, ext = ospath.splitext(_safe_name(title, fallback))
        return stem if ext.lower() in media_exts else _safe_name(title, fallback)

    common = ModuleType("akirabox_stub._common")
    common.DirectDownloadLinkException = DirectDownloadLinkException
    common.safe_name = _safe_name
    common.safe_stem = _safe_stem
    common.gateway_url = lambda path="": f"https://gateway.test{path}"
    common.gateway_headers = lambda: {
        "accept": "application/json",
        "Authorization": "Bearer test-token",
    }
    registry = ModuleType("akirabox_stub.registry")
    registry.register = lambda *args, **kwargs: (lambda func: func)
    for name, mod in {
        "akirabox_stub": pkg,
        "akirabox_stub.hosts": hosts_pkg,
        "akirabox_stub._common": common,
        "akirabox_stub.registry": registry,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("akirabox_stub.hosts.akirabox", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "akirabox_stub.hosts.akirabox", module)
    spec.loader.exec_module(module)
    return module


def _body(direct_url: object = DIRECT_URL, **over: object) -> dict:
    payload = {"success": True, "url": direct_url, "referer": REFERER}
    payload.update(over)
    return payload


def _calls(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch, *responses: object
) -> _Session:
    session = _Session(*responses)
    monkeypatch.setattr(module, "Session", lambda: session)
    return session


def test_request_goes_to_the_gateway_endpoint(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _calls(akirabox, monkeypatch, _Resp(_body()))
    akirabox.akirabox(LINK)

    call = session.calls[0]
    assert call["url"] == "https://gateway.test/api/v1/bypass/akirabox"
    assert call["params"] == {"url": LINK}
    assert call["timeout"] == 90
    assert call["headers"] == {
        "accept": "application/json",
        "Authorization": "Bearer test-token",
    }


def test_result_carries_the_name_the_url_and_the_referer_header(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _calls(akirabox, monkeypatch, _Resp(_body()))

    assert akirabox.akirabox(LINK) == {
        "contents": [
            {
                "path": "",
                "filename": NAME,
                "url": DIRECT_URL,
                "headers": ["Referer: https://akirabox.to/"],
            }
        ],
        "title": "Sacred.Gold.v252042.SteamGG.NET.zip",
        "total_size": 0,
    }


def test_filename_is_percent_decoded(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://akirabox.com/download/tok/caf%C3%A9%20clip.mp4?t=1"
    _calls(akirabox, monkeypatch, _Resp(_body(direct_url=url)))

    result = akirabox.akirabox(LINK)
    assert result["contents"][0]["filename"] == "café clip.mp4"
    assert result["title"] == "café clip"


def test_unsafe_filename_is_a_single_path_component(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://akirabox.com/download/tok/a%2Fb%3Ac%2Ad.mp4?t=1"
    _calls(akirabox, monkeypatch, _Resp(_body(direct_url=url)))

    filename = akirabox.akirabox(LINK)["contents"][0]["filename"]
    assert filename == "abcd.mp4"


def test_missing_filename_segment_falls_back_to_the_link_code(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://akirabox.com/download/tok?t=1"
    _calls(akirabox, monkeypatch, _Resp(_body(direct_url=url)))

    assert akirabox.akirabox(LINK)["contents"][0]["filename"] == "N2p3DQ1kzMa5"


def test_link_without_code_falls_back_to_the_host_name(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _calls(akirabox, monkeypatch, _Resp(_body(direct_url="https://akirabox.com/")))

    assert akirabox.akirabox("https://akirabox.com/")["contents"][0]["filename"] == (
        "akirabox"
    )


def test_missing_referer_field_still_sends_the_default_referer(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _calls(akirabox, monkeypatch, _Resp(_body(referer=None)))

    headers = akirabox.akirabox(LINK)["contents"][0]["headers"]
    assert headers == ["Referer: https://akirabox.to/"]


def test_gateway_verdict_fails_the_task_with_its_reason(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = {
        "success": False,
        "error": "URL must be an akirabox.to / akirabox.com /<code>/file link, "
        "or a file code",
    }
    session = _calls(akirabox, monkeypatch, _Resp(verdict, status=400))

    with pytest.raises(akirabox.DirectDownloadLinkException) as excinfo:
        akirabox.akirabox(LINK)
    assert str(excinfo.value) == f"ERROR: {verdict['error']}"
    assert len(session.calls) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_retryable_status_is_retried_with_nocache(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    session = _calls(akirabox, monkeypatch, _Resp({}, status), _Resp(_body()))
    delays: list[float] = []
    monkeypatch.setattr(akirabox, "sleep", delays.append)

    akirabox.akirabox(LINK)

    assert len(session.calls) == 2
    assert "nocache" not in session.calls[0]["params"]
    assert session.calls[1]["params"] == {"url": LINK, "nocache": "1"}
    assert len(delays) == 1


def test_gateway_502_with_a_captcha_error_is_retried(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = {"success": False, "error": "bad-captcha"}
    session = _calls(akirabox, monkeypatch, _Resp(verdict, status=502), _Resp(_body()))
    delays: list[float] = []
    monkeypatch.setattr(akirabox, "sleep", delays.append)

    result = akirabox.akirabox(LINK)

    assert result["contents"][0]["url"] == DIRECT_URL
    assert session.calls[1]["params"] == {"url": LINK, "nocache": "1"}
    assert len(delays) == 1


def test_rate_limit_hint_exhausts_the_attempts_with_the_last_reason(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"success": False, "error": "rate limit exceeded"}
    session = _calls(
        akirabox, monkeypatch, *(_Resp(body) for _ in range(akirabox.AKIRABOX_ATTEMPTS))
    )
    delays: list[float] = []
    monkeypatch.setattr(akirabox, "sleep", delays.append)

    with pytest.raises(akirabox.DirectDownloadLinkException) as excinfo:
        akirabox.akirabox(LINK)

    assert str(excinfo.value) == "ERROR: rate limit exceeded"
    assert len(session.calls) == akirabox.AKIRABOX_ATTEMPTS
    assert len(delays) == akirabox.AKIRABOX_ATTEMPTS - 1
    assert [c["params"].get("nocache") for c in session.calls] == [None, "1", "1"]


def test_non_json_502_is_retried(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _calls(
        akirabox,
        monkeypatch,
        *(_Resp(ValueError("not json"), status=502) for _ in range(3)),
    )
    delays: list[float] = []
    monkeypatch.setattr(akirabox, "sleep", delays.append)

    with pytest.raises(akirabox.DirectDownloadLinkException) as excinfo:
        akirabox.akirabox(LINK)

    assert str(excinfo.value) == "ERROR: HTTP 502 (non-JSON response)"
    assert len(session.calls) == 3
    assert len(delays) == 2
    assert [c["params"].get("nocache") for c in session.calls] == [None, "1", "1"]


@pytest.mark.parametrize("direct_url", [None, "ftp://akirabox.com/file.zip"])
def test_answer_without_http_url_is_final(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch, direct_url: str | None
) -> None:
    session = _calls(akirabox, monkeypatch, _Resp(_body(direct_url=direct_url)))

    with pytest.raises(akirabox.DirectDownloadLinkException) as excinfo:
        akirabox.akirabox(LINK)
    assert str(excinfo.value) == "ERROR: no direct link in response"
    assert len(session.calls) == 1


def test_request_exception_is_retried(
    akirabox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _calls(akirabox, monkeypatch, OSError("boom"), _Resp(_body()))
    delays: list[float] = []
    monkeypatch.setattr(akirabox, "sleep", delays.append)

    akirabox.akirabox(LINK)

    assert len(session.calls) == 2
    assert len(delays) == 1


def test_retry_delay_caps_retry_after_and_backs_off(akirabox: ModuleType) -> None:
    assert 30 <= akirabox.akirabox_retry_delay(1, "120") <= 31.5
    assert 2 <= akirabox.akirabox_retry_delay(1) <= 3.5
    assert 4 <= akirabox.akirabox_retry_delay(2) <= 5.5
    assert 30 <= akirabox.akirabox_retry_delay(9) <= 31.5
