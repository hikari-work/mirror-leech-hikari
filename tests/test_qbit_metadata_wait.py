"""Waiting for a magnet's metadata must not hammer the qBittorrent API.

A magnet link has no file list until qBittorrent has fetched the metadata, and
`/select` cannot be offered before then, so the bot polls. The poll used to have
no delay at all: it called the API again the instant the previous call returned,
for as long as the metadata took -- minutes on a cold swarm. qBittorrent serves
its WebUI from a single thread, so that is not a slow loop, it is the whole API
being held under a stream of requests.

What is pinned here is the gap. The wait is its own function so that it can be
driven directly, without standing up the rest of ``add_qb_torrent``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import bot.helper.download.qbit_download as qbd
from bot.core.config_manager import Config


class _Info:
    """``torrents.info`` answering a scripted run of states, then one final one.

    ``empty`` makes it report no torrent at all, which is what qBittorrent
    answers with once the tag has been removed or the torrent deleted.
    """

    def __init__(self, states, *, empty=False):
        self._states = list(states)
        self._empty = empty
        self.polls = 0

    async def __call__(self, tag=None):
        self.polls += 1
        if self._empty:
            return []
        state = self._states.pop(0) if self._states else "downloading"
        return [SimpleNamespace(state=state, hash=f"hash-{self.polls}")]


@pytest.fixture
def qbit(monkeypatch):
    """The poll, with the API and the placeholder message replaced."""
    slept: list[float] = []
    deleted: list = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    async def fake_delete(message):
        deleted.append(message)

    monkeypatch.setattr(qbd, "sleep", fake_sleep)
    monkeypatch.setattr(qbd, "delete_message", fake_delete)

    def wire(states, *, empty=False):
        info = _Info(states, empty=empty)
        monkeypatch.setattr(
            qbd,
            "TorrentManager",
            SimpleNamespace(
                qbittorrent=SimpleNamespace(torrents=SimpleNamespace(info=info))
            ),
        )
        return info

    return SimpleNamespace(wire=wire, slept=slept, deleted=deleted)


async def test_the_metadata_poll_waits_between_calls(qbit):
    """Two calls with the metadata still coming means one wait, not none."""
    info = qbit.wire(["metaDL", "metaDL", "downloading"])
    listener = SimpleNamespace(mid=10032)

    torrent = await qbd._wait_for_metadata(listener, "meta")

    assert torrent.hash == "hash-3"
    assert info.polls == 3
    assert qbit.slept == [1, 1]


async def test_a_torrent_that_never_arrives_stops_polling(qbit):
    """An empty answer is the caller's signal to give up, placeholder and all."""
    info = qbit.wire([], empty=True)
    listener = SimpleNamespace(mid=10032)

    assert await qbd._wait_for_metadata(listener, "meta") is None
    assert info.polls == 1
    assert qbit.deleted == ["meta"]
    assert qbit.slept == []


class _Form:
    def __getattr__(self, name):
        def call(*args):
            return self

        return call


class _Torrents:
    def __init__(self, calls):
        self.calls = calls

    async def add(self, form):
        return None

    async def info(self, tag=None):
        return [SimpleNamespace(name="t", hash="a" * 40, state="downloading")]

    async def stop(self, hashes):
        self.calls.append(("stop", hashes))

    async def start(self, hashes):
        self.calls.append(("start", hashes))


class _AddListener:
    def __init__(self, errors):
        self.link = "magnet:?xt=urn:btih:abc"
        self.mid = 7
        self.select = True
        self.select_pending = False
        self.name = ""
        self.is_cancelled = False
        self.message = object()
        self.errors = errors

    async def on_download_start(self):
        return None

    async def on_download_error(self, error, button=None):
        self.errors.append(str(error))


async def _nothing(*args, **kwargs):
    return None


async def _wait_meta(listener, meta):
    return SimpleNamespace(name="t", hash="a" * 40, state="downloading")


async def test_select_pending_survives_poll_and_clears_on_queue_release(
    monkeypatch,
):
    calls = []
    errors = []

    monkeypatch.setattr(
        qbd,
        "TorrentManager",
        SimpleNamespace(
            qbittorrent=SimpleNamespace(torrents=_Torrents(calls))
        ),
    )
    monkeypatch.setattr(
        qbd,
        "AddFormBuilder",
        SimpleNamespace(with_client=lambda client: _Form()),
    )
    monkeypatch.setattr(qbd, "on_download_start", _nothing)
    monkeypatch.setattr(qbd, "_wait_for_metadata", _wait_meta)
    monkeypatch.setattr(qbd, "send_message", _nothing)
    monkeypatch.setattr(qbd, "send_status_message", _nothing)
    monkeypatch.setattr(qbd, "bt_selection_buttons", lambda ext_hash: None)
    monkeypatch.setattr(qbd, "sleep", _nothing)
    monkeypatch.setattr(qbd, "task_dict", {})
    monkeypatch.setattr(qbd, "task_dict_lock", asyncio.Lock())
    monkeypatch.setattr(Config, "BASE_URL", "https://example.invalid")

    async def not_queued(listener):
        return False, None

    monkeypatch.setattr(qbd, "check_running_tasks", not_queued)
    listener = _AddListener(errors)

    await qbd.add_qb_torrent(listener, "/downloads/7", 0, 0)

    assert listener.select_pending is True
    assert ("stop", ["a" * 40]) in calls
    assert errors == []

    event = asyncio.Event()
    event.set()

    async def queued(listener):
        return True, event

    monkeypatch.setattr(qbd, "check_running_tasks", queued)
    listener = _AddListener(errors)
    calls.clear()

    await qbd.add_qb_torrent(listener, "/downloads/7", 0, 0)

    assert listener.select_pending is False
    assert ("start", ["a" * 40]) in calls
    assert errors == []
