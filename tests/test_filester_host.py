"""Filester host: the gateway request it sends and what it makes of the answer.

A filester link is one file, so the handler has three jobs the tests pin: ask
the endpoint for the right thing (a ``.sh`` alias has to be rewritten, the
endpoint's allowlist rejects it), retry only the answers worth retrying, and
turn the answer into the single ``contents`` entry the downloader consumes.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parent.parent
LINK = "https://filester.si/d/gXpxvpV"
ME_LINK = "https://filester.me/d/gXpxvpV"


class _Resp:
    def __init__(self, payload, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload

    def json(self):
        return self._payload


class _Session:
    """Replays the canned responses in order and records what was asked for."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if not self.responses:
            raise AssertionError("no canned response left")
        return self.responses.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def filester(monkeypatch):
    """Load ``hosts/filester.py`` with its package stubbed out.

    Same recipe as the ``erome`` fixture: the real package pulls in the whole
    generator chain, and this module only needs the gateway helpers plus the two
    name helpers whose behaviour the tests pin.
    """
    path = (
        _ROOT / "bot" / "helper" / "download" / "direct_link_generators" / "hosts"
        / "filester.py"
    )
    pkg = ModuleType("filester_stub")
    pkg.__path__ = []
    hosts_pkg = ModuleType("filester_stub.hosts")
    hosts_pkg.__path__ = []

    class DirectDownloadLinkException(Exception):
        pass

    media_exts = frozenset(
        (
            ".mp4", ".mkv", ".webm", ".mov", ".avi",
            ".m4v", ".ts", ".flv", ".wmv", ".m3u8",
        )
    )

    def _safe_name(name, fallback):
        from re import sub

        cleaned = sub(r'[<>:"/\\|?*\x00-\x1f]', "", (name or "").strip()).strip(" .")
        return cleaned[:200] or fallback

    def _safe_stem(title, fallback):
        from os import path as ospath

        stem, ext = ospath.splitext(_safe_name(title, fallback))
        return stem if ext.lower() in media_exts else _safe_name(title, fallback)

    common = ModuleType("filester_stub._common")
    common.DirectDownloadLinkException = DirectDownloadLinkException
    common.safe_name = _safe_name
    common.safe_stem = _safe_stem
    common.gateway_url = lambda path="": f"https://gateway.test{path}"
    common.gateway_headers = lambda accept_json=True: {"accept": "application/json"}
    registry = ModuleType("filester_stub.registry")
    registry.register = lambda *args, **kwargs: (lambda func: func)
    for name, mod in {
        "filester_stub": pkg,
        "filester_stub.hosts": hosts_pkg,
        "filester_stub._common": common,
        "filester_stub.registry": registry,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("filester_stub.hosts.filester", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "filester_stub.hosts.filester", module)
    spec.loader.exec_module(module)
    return module


def _body(**over):
    payload = {
        "success": True,
        "file_code": "gXpxvpV",
        "name": "clip_720p.mp4",
        "direct_url": "https://fsc2.cdn.cr/v2/x.mp4?token=t",
    }
    payload.update(over)
    return payload


def _calls(module, monkeypatch, *responses):
    session = _Session(*responses)
    monkeypatch.setattr(module, "Session", lambda: session)
    return session


# ── the request ──────────────────────────────────────────────────────
def test_request_goes_to_the_gateway_endpoint(filester, monkeypatch):
    session = _calls(filester, monkeypatch, _Resp(_body()))
    filester.filester(LINK)

    call = session.calls[0]
    assert call["url"] == "https://gateway.test/api/v1/scrape/filester"
    assert call["params"] == {"q": LINK}
    assert call["timeout"] == 90


def test_sh_link_is_asked_for_as_filester_me(filester, monkeypatch):
    assert filester.filester_query("https://filester.sh/d/gXpxvpV") == ME_LINK
    assert filester.filester_query("https://www.filester.sh/d/gXpxvpV") == ME_LINK
    assert filester.filester_query(LINK) == LINK

    session = _calls(filester, monkeypatch, _Resp(_body()))
    filester.filester("https://filester.sh/d/gXpxvpV")
    assert session.calls[0]["params"]["q"] == ME_LINK


# ── the answer ───────────────────────────────────────────────────────
def test_result_is_one_entry_with_the_name_and_the_signed_url(filester, monkeypatch):
    _calls(filester, monkeypatch, _Resp(_body()))

    assert filester.filester(LINK) == {
        "contents": [
            {
                "path": "",
                "filename": "clip_720p.mp4",
                "url": "https://fsc2.cdn.cr/v2/x.mp4?token=t",
            }
        ],
        "title": "clip_720p",
        "total_size": 0,
    }


def test_unsafe_name_is_a_single_path_component(filester, monkeypatch):
    _calls(filester, monkeypatch, _Resp(_body(name="a/b:c*d.mp4")))
    filename = filester.filester(LINK)["contents"][0]["filename"]
    assert filename == "abcd.mp4"
    assert "/" not in filename

    _calls(filester, monkeypatch, _Resp(_body(name=None)))
    assert filester.filester(LINK)["contents"][0]["filename"] == "gXpxvpV"


# ── the verdicts ─────────────────────────────────────────────────────
def test_gateway_verdict_fails_the_task_with_its_reason(filester, monkeypatch):
    verdict = {"success": False, "error": "File not found"}
    session = _calls(filester, monkeypatch, _Resp(verdict))

    with pytest.raises(filester.DirectDownloadLinkException) as excinfo:
        filester.filester(LINK)
    assert str(excinfo.value) == "ERROR: File not found"
    assert len(session.calls) == 1


def test_retryable_status_is_retried_with_nocache(filester, monkeypatch):
    session = _calls(filester, monkeypatch, _Resp({}, 500), _Resp(_body()))
    delays: list[float] = []
    monkeypatch.setattr(filester, "sleep", delays.append)

    filester.filester(LINK)

    assert len(session.calls) == 2
    assert "nocache" not in session.calls[0]["params"]
    assert session.calls[1]["params"]["nocache"] == "1"
    assert len(delays) == 1


def test_rate_limit_hint_is_retried(filester, monkeypatch):
    body = {"success": False, "error": "rate limit exceeded"}
    session = _calls(
        filester,
        monkeypatch,
        _Resp(body, headers={"Retry-After": "2"}),
        _Resp(body),
        _Resp(body),
    )
    delays: list[float] = []
    monkeypatch.setattr(filester, "sleep", delays.append)

    with pytest.raises(filester.DirectDownloadLinkException) as excinfo:
        filester.filester(LINK)

    assert str(excinfo.value) == "ERROR: rate limit exceeded"
    assert len(session.calls) == 3
    assert 2 <= delays[0] <= 3.5


def test_answer_without_direct_url_is_final(filester, monkeypatch):
    session = _calls(filester, monkeypatch, _Resp(_body(direct_url=None)))

    with pytest.raises(filester.DirectDownloadLinkException) as excinfo:
        filester.filester(LINK)
    assert str(excinfo.value) == "ERROR: no direct link in response"
    assert len(session.calls) == 1
