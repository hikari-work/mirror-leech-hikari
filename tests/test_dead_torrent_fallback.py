"""Dead-torrent fallback through a PikPak task and listener wiring."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bot.helper.download import pikpak_download
from bot.helper.listeners import aria2_listener, qbit_listener
from bot.helper.net.pikpak_client import PikPakError, PikPakTask
from bot.helper.progress.queue_status import QueueStatus

MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
SHARE_URL = "https://mypikpak.com/s/Vnew"


class _Listener:
    def __init__(self, mid: int = 42) -> None:
        self.mid = mid
        self.size = 0
        self.is_cancelled = False
        self.link: object = MAGNET
        self.is_qbit = True
        self.is_torrent = True
        self.seed = True
        self.dir = "/downloads/42/"
        self.folder_name = "movie"
        self.errors: list[str] = []

    async def on_download_error(self, error, button=None):
        self.errors.append(str(error))


class _TaskClient:
    def __init__(self, *, task=None, error=None, cancel=None) -> None:
        self.task = task
        self.error = error
        self.cancel = cancel
        self.urls: list[str] = []
        self.closed = False

    async def add_task(self, url: str):
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        if self.cancel is not None:
            self.cancel.is_cancelled = True
        return self.task

    async def aclose(self) -> None:
        self.closed = True


def _wire(monkeypatch):
    listener = _Listener()
    state = {
        "task_dict": {listener.mid: object()},
        "non_queued_dl": {listener.mid},
    }
    monkeypatch.setattr(pikpak_download, "task_dict", state["task_dict"])
    monkeypatch.setattr(pikpak_download, "non_queued_dl", state["non_queued_dl"])
    monkeypatch.setattr(pikpak_download, "task_dict_lock", asyncio.Lock())
    monkeypatch.setattr(pikpak_download, "queue_dict_lock", asyncio.Lock())
    calls = {"clean": [], "pikpak": []}

    async def clean_download(path):
        calls["clean"].append(path)

    async def add_pikpak_download(target, path):
        calls["pikpak"].append((target, path))

    monkeypatch.setattr(pikpak_download, "clean_download", clean_download)
    monkeypatch.setattr(
        pikpak_download, "add_pikpak_download", add_pikpak_download
    )
    return listener, state, calls


async def test_fallback_rewires_listener_and_clears_slot(monkeypatch):
    listener, state, calls = _wire(monkeypatch)
    client = _TaskClient(
        task=PikPakTask(
            task_id="t1",
            file_id="f1",
            filename="movie.mp4",
            share_url=SHARE_URL,
            share_id="Vnew",
        )
    )
    monkeypatch.setattr(pikpak_download, "PikPakClient", lambda: client)

    result = await pikpak_download.fallback_dead_torrent(
        listener, MAGNET, "gid-1"
    )

    assert result is None
    assert listener.link == {
        "pikpak": {"url": SHARE_URL, "share_id": "Vnew"}
    }
    assert listener.is_qbit is False
    assert listener.is_torrent is False
    assert listener.seed is False
    assert isinstance(state["task_dict"][listener.mid], QueueStatus)
    assert state["task_dict"][listener.mid].gid() == "gid-1"
    assert listener.mid not in state["non_queued_dl"]
    assert calls["clean"] == [listener.dir]
    assert calls["pikpak"] == [
        (listener, f"{listener.dir}{listener.folder_name}")
    ]
    assert client.urls == [MAGNET]
    assert client.closed is True
    assert listener.errors == []


async def test_fallback_returns_gateway_failure_without_touching_listener(
    monkeypatch,
):
    listener, state, calls = _wire(monkeypatch)
    client = _TaskClient(error=PikPakError("boom"))
    monkeypatch.setattr(pikpak_download, "PikPakClient", lambda: client)

    result = await pikpak_download.fallback_dead_torrent(
        listener, MAGNET, "gid-1"
    )

    assert result == "boom"
    assert listener.link == MAGNET
    assert calls["clean"] == []
    assert calls["pikpak"] == []
    assert state["non_queued_dl"] == {listener.mid}
    assert client.closed is True


async def test_fallback_stops_when_cancelled_during_gateway_wait(monkeypatch):
    listener, _, calls = _wire(monkeypatch)
    client = _TaskClient(cancel=listener)
    monkeypatch.setattr(pikpak_download, "PikPakClient", lambda: client)

    result = await pikpak_download.fallback_dead_torrent(
        listener, MAGNET, "gid-1"
    )

    assert result is None
    assert listener.is_cancelled is True
    assert listener.link == MAGNET
    assert calls["pikpak"] == []
    assert client.closed is True


class _Torrent:
    def __init__(self, magnet_uri: str | None = MAGNET) -> None:
        self.hash = "abcdef1234567890"
        self.tags = ["tag-1"]
        self.name = "movie"
        if magnet_uri is not None:
            self.magnet_uri = magnet_uri


class _Task:
    def __init__(self, listener) -> None:
        self.listener = listener


async def test_qbit_dead_torrent_removes_before_pikpak_fallback(monkeypatch):
    listener = _Listener()
    tor = _Torrent()
    events: list[str] = []

    async def get_task(gid):
        assert gid == tor.hash[:12]
        return _Task(listener)

    async def remove_torrent(hash_, tag):
        events.append("remove")

    async def fallback(target, magnet, gid):
        events.append("fallback")
        assert target is listener
        assert magnet == MAGNET
        assert gid == tor.hash[:12]
        assert "tag-1" not in qbit_listener.qb_torrents
        return "quota"

    monkeypatch.setattr(qbit_listener, "get_task_by_gid", get_task)
    monkeypatch.setattr(qbit_listener, "_remove_torrent", remove_torrent)
    monkeypatch.setattr(qbit_listener, "qb_listener_lock", asyncio.Lock())
    monkeypatch.setattr(qbit_listener, "qb_torrents", {"tag-1": {}})
    monkeypatch.setattr(pikpak_download, "fallback_dead_torrent", fallback)

    await qbit_listener._on_dead_torrent.__wrapped__(tor)

    assert events == ["remove", "fallback"]
    assert listener.errors == [
        "Dead Torrent! PikPak fallback failed: quota"
    ]


async def test_qbit_dead_torrent_without_magnet_keeps_old_failure(monkeypatch):
    listener = _Listener()
    tor = _Torrent(magnet_uri=None)
    calls = {"error": [], "fallback": []}

    async def get_task(gid):
        return _Task(listener)

    async def on_error(err, tor_info):
        calls["error"].append((err, tor_info))

    async def fallback(*args):
        calls["fallback"].append(args)

    monkeypatch.setattr(qbit_listener, "get_task_by_gid", get_task)
    monkeypatch.setattr(qbit_listener, "_on_download_error", on_error)
    monkeypatch.setattr(pikpak_download, "fallback_dead_torrent", fallback)

    await qbit_listener._on_dead_torrent.__wrapped__(tor)

    assert calls["error"] == [("Dead Torrent!", tor)]
    assert calls["fallback"] == []


async def test_aria2_dead_magnet_removes_entry_then_runs_fallback(monkeypatch):
    listener = _Listener()
    entry = {"gid": "gid-1"}
    events: list[str] = []

    async def no_sleep(seconds):
        return None

    async def get_task(gid):
        return _Task(listener)

    async def status(gid):
        events.append("status")
        return entry

    async def remove(download):
        events.append("remove")
        assert download is entry

    async def fallback(target, magnet, gid):
        events.append("fallback")
        assert target is listener
        assert magnet == MAGNET
        assert gid == "gid-1"
        return "no space"

    manager = SimpleNamespace(aria2_status=status, aria2_remove=remove)
    monkeypatch.setattr(aria2_listener, "sleep", no_sleep)
    monkeypatch.setattr(aria2_listener, "get_task_by_gid", get_task)
    monkeypatch.setattr(aria2_listener, "TorrentManager", manager)
    monkeypatch.setattr(pikpak_download, "fallback_dead_torrent", fallback)

    await aria2_listener._on_download_stopped(
        None, {"params": [{"gid": "gid-1"}]}
    )

    assert events == ["status", "remove", "fallback"]
    assert listener.errors == [
        "Dead torrent! PikPak fallback failed: no space"
    ]


async def test_aria2_dead_magnet_without_status_still_runs_fallback(monkeypatch):
    listener = _Listener()
    removed: list[object] = []
    fallback_calls: list[tuple] = []

    async def no_sleep(seconds):
        return None

    async def get_task(gid):
        return _Task(listener)

    async def status(gid):
        raise RuntimeError("gone")

    async def remove(download):
        removed.append(download)

    async def fallback(target, magnet, gid):
        fallback_calls.append((target, magnet, gid))
        return None

    manager = SimpleNamespace(aria2_status=status, aria2_remove=remove)
    monkeypatch.setattr(aria2_listener, "sleep", no_sleep)
    monkeypatch.setattr(aria2_listener, "get_task_by_gid", get_task)
    monkeypatch.setattr(aria2_listener, "TorrentManager", manager)
    monkeypatch.setattr(pikpak_download, "fallback_dead_torrent", fallback)

    await aria2_listener._on_download_stopped(
        None, {"params": [{"gid": "gid-1"}]}
    )

    assert removed == [{"gid": "gid-1"}]
    assert fallback_calls == [(listener, MAGNET, "gid-1")]
    assert listener.errors == []


async def test_aria2_dead_non_magnet_keeps_old_failure(monkeypatch):
    listener = _Listener()
    listener.link = "https://example.com/file.bin"
    fallback_calls: list[tuple] = []

    async def no_sleep(seconds):
        return None

    async def get_task(gid):
        return _Task(listener)

    async def unexpected(gid):
        raise AssertionError("aria2 entry touched for a non-magnet task")

    async def fallback(*args):
        fallback_calls.append(args)

    manager = SimpleNamespace(aria2_status=unexpected, aria2_remove=unexpected)
    monkeypatch.setattr(aria2_listener, "sleep", no_sleep)
    monkeypatch.setattr(aria2_listener, "get_task_by_gid", get_task)
    monkeypatch.setattr(aria2_listener, "TorrentManager", manager)
    monkeypatch.setattr(pikpak_download, "fallback_dead_torrent", fallback)

    await aria2_listener._on_download_stopped(
        None, {"params": [{"gid": "gid-1"}]}
    )

    assert listener.errors == ["Dead torrent!"]
    assert fallback_calls == []
