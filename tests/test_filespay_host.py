"""Filespay host: the gateway request it sends and what it makes of the answer.

A filespay link is one file, so the handler has three jobs the tests pin: ask
``/api/v1/bypass/filespay?url=<link>`` for the presigned R2 URL, retry only the
answers worth retrying, and recover the real filename from the presigned URL's
``response-content-disposition`` query parameter.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parent.parent
LINK = "https://filespay.cc/0aa36zrrcbif"
NAME = "NOEEFRTTT 26.12 - TELEGRAM@BagianKenikmatan3.zip"
DIRECT_URL = (
    "https://r2.example/files-upload/u/id/2026/12/file.zip"
    "?response-content-disposition=attachment%3B%20filename%3D%22"
    "NOEEFRTTT%2026.12%20-%20TELEGRAM%40BagianKenikmatan3.zip%22"
    "&X-Amz-Signature=sig"
)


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
def filespay(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load ``hosts/filespay.py`` with its package stubbed out.

    Same recipe as the ``filester`` fixture: the real package pulls in the whole
    generator chain, and this module only needs the gateway helpers plus the two
    name helpers whose behaviour the tests pin.
    """
    path = (
        _ROOT / "bot" / "helper" / "download" / "direct_link_generators" / "hosts"
        / "filespay.py"
    )
    pkg = ModuleType("filespay_stub")
    pkg.__path__ = []
    hosts_pkg = ModuleType("filespay_stub.hosts")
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

    common = ModuleType("filespay_stub._common")
    common.DirectDownloadLinkException = DirectDownloadLinkException
    common.safe_name = _safe_name
    common.safe_stem = _safe_stem
    common.gateway_url = lambda path="": f"https://gateway.test{path}"
    common.gateway_headers = lambda: {
        "accept": "application/json",
        "Authorization": "Bearer test-token",
    }
    registry = ModuleType("filespay_stub.registry")
    registry.register = lambda *args, **kwargs: (lambda func: func)
    for name, mod in {
        "filespay_stub": pkg,
        "filespay_stub.hosts": hosts_pkg,
        "filespay_stub._common": common,
        "filespay_stub.registry": registry,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("filespay_stub.hosts.filespay", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "filespay_stub.hosts.filespay", module)
    spec.loader.exec_module(module)
    return module


def _body(direct_url: object = DIRECT_URL, **over: object) -> dict:
    payload = {"success": True, "url": direct_url}
    payload.update(over)
    return payload


def _url_with_disposition(disposition: str) -> str:
    from urllib.parse import quote

    return (
        "https://r2.example/files-upload/u/id/2026/12/file.zip"
        f"?response-content-disposition={quote(disposition, safe='')}"
        "&X-Amz-Signature=sig"
    )


def _calls(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch, *responses: object
) -> _Session:
    session = _Session(*responses)
    monkeypatch.setattr(module, "Session", lambda: session)
    return session


def test_request_goes_to_the_gateway_endpoint(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _calls(filespay, monkeypatch, _Resp(_body()))
    filespay.filespay(LINK)

    call = session.calls[0]
    assert call["url"] == "https://gateway.test/api/v1/bypass/filespay"
    assert call["params"] == {"url": LINK}
    assert call["timeout"] == 90
    assert call["headers"] == {
        "accept": "application/json",
        "Authorization": "Bearer test-token",
    }


def test_result_is_one_entry_with_the_name_and_the_signed_url(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _calls(filespay, monkeypatch, _Resp(_body()))

    assert filespay.filespay(LINK) == {
        "contents": [{"path": "", "filename": NAME, "url": DIRECT_URL}],
        "title": "NOEEFRTTT 26.12 - TELEGRAM@BagianKenikmatan3.zip",
        "total_size": 0,
    }


def test_quoted_disposition_name_is_used(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _calls(filespay, monkeypatch, _Resp(_body()))
    assert filespay.filespay(LINK)["contents"][0]["filename"] == NAME


def test_rfc2231_disposition_name_is_decoded(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _url_with_disposition("attachment; filename*=UTF-8''caf%C3%A9%20clip.mp4")
    _calls(filespay, monkeypatch, _Resp(_body(direct_url=url)))

    result = filespay.filespay(LINK)
    assert result["contents"][0]["filename"] == "café clip.mp4"
    assert result["title"] == "café clip"


def test_unsafe_disposition_name_is_a_single_path_component(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _url_with_disposition('attachment; filename="a/b:c*d.mp4"')
    _calls(filespay, monkeypatch, _Resp(_body(direct_url=url)))

    filename = filespay.filespay(LINK)["contents"][0]["filename"]
    assert filename == "abcd.mp4"
    assert "/" not in filename


def test_missing_disposition_falls_back_to_the_path_basename(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://r2.example/files-upload/u/id/2026/12/file.zip?X-Amz-Signature=sig"
    _calls(filespay, monkeypatch, _Resp(_body(direct_url=url)))

    assert filespay.filespay(LINK)["contents"][0]["filename"] == "file.zip"


def test_gateway_verdict_fails_the_task_with_its_reason(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = {"success": False, "error": "File not found"}
    session = _calls(filespay, monkeypatch, _Resp(verdict))

    with pytest.raises(filespay.DirectDownloadLinkException) as excinfo:
        filespay.filespay(LINK)
    assert str(excinfo.value) == "ERROR: File not found"
    assert len(session.calls) == 1


def test_missing_page_is_final_despite_http_500(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = {"success": False, "error": "filespay: halaman awal status=404"}
    session = _calls(filespay, monkeypatch, _Resp(verdict, status=500))

    with pytest.raises(filespay.DirectDownloadLinkException) as excinfo:
        filespay.filespay(LINK)
    assert str(excinfo.value) == "ERROR: filespay: halaman awal status=404"
    assert len(session.calls) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_retryable_status_is_retried_with_nocache(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    session = _calls(filespay, monkeypatch, _Resp({}, status), _Resp(_body()))
    delays: list[float] = []
    monkeypatch.setattr(filespay, "sleep", delays.append)

    filespay.filespay(LINK)

    assert len(session.calls) == 2
    assert "nocache" not in session.calls[0]["params"]
    assert session.calls[1]["params"]["nocache"] == "1"
    assert len(delays) == 1


def test_rate_limit_hint_is_retried(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"success": False, "error": "rate limit exceeded"}
    session = _calls(
        filespay,
        monkeypatch,
        _Resp(body, headers={"Retry-After": "2"}),
        _Resp(body),
        _Resp(body),
    )
    delays: list[float] = []
    monkeypatch.setattr(filespay, "sleep", delays.append)

    with pytest.raises(filespay.DirectDownloadLinkException) as excinfo:
        filespay.filespay(LINK)

    assert str(excinfo.value) == "ERROR: rate limit exceeded"
    assert len(session.calls) == 3
    assert 2 <= delays[0] <= 3.5


@pytest.mark.parametrize("direct_url", [None, "ftp://r2.example/file.zip"])
def test_answer_without_http_url_is_final(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch, direct_url: str | None
) -> None:
    session = _calls(filespay, monkeypatch, _Resp(_body(direct_url=direct_url)))

    with pytest.raises(filespay.DirectDownloadLinkException) as excinfo:
        filespay.filespay(LINK)
    assert str(excinfo.value) == "ERROR: no direct link in response"
    assert len(session.calls) == 1


def test_non_json_502_is_retried(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _calls(
        filespay,
        monkeypatch,
        _Resp(ValueError("not json"), status=502),
        _Resp(ValueError("not json"), status=502),
        _Resp(ValueError("not json"), status=502),
    )
    delays: list[float] = []
    monkeypatch.setattr(filespay, "sleep", delays.append)

    with pytest.raises(filespay.DirectDownloadLinkException) as excinfo:
        filespay.filespay(LINK)

    assert str(excinfo.value) == "ERROR: HTTP 502 (non-JSON response)"
    assert len(session.calls) == 3
    assert len(delays) == 2
    assert [c["params"].get("nocache") for c in session.calls] == [None, "1", "1"]


def test_request_exception_is_retried(
    filespay: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _calls(filespay, monkeypatch, OSError("boom"), _Resp(_body()))
    delays: list[float] = []
    monkeypatch.setattr(filespay, "sleep", delays.append)

    filespay.filespay(LINK)

    assert len(session.calls) == 2
    assert len(delays) == 1


def test_retry_delay_caps_retry_after_and_backs_off(filespay: ModuleType) -> None:
    assert 30 <= filespay.filespay_retry_delay(1, "120") <= 31.5
    assert 2 <= filespay.filespay_retry_delay(1) <= 3.5
    assert 4 <= filespay.filespay_retry_delay(2) <= 5.5
    assert 30 <= filespay.filespay_retry_delay(9) <= 31.5
