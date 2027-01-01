"""Per-task 125GB cap: parsing, refusal message, and every admission guard.

A task whose size is known up front is refused before it queues (direct, mega,
telegram, yt-dlp, PikPak) or as soon as metadata reports it (qBittorrent, aria2).
Hosts that never declare a size are stopped once measured bytes cross the cap
(direct listener, multi-video progress). Recovered tasks are exempt so a restart
does not delete work that was already admitted.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

import bot.helper.util.task_manager as tm
from bot.core.config_manager import Config

# 125 * 1024^3
LIMIT = 134217728000


class _Listener:
    def __init__(self, size=0, recovered=False, user_id=42, select_pending=False):
        self.size = size
        self.recovered = recovered
        self.user_id = user_id
        self.select_pending = select_pending
        self.errors: list[str] = []
        self.name = ""
        self.is_torrent = False
        self.is_cancelled = False
        self.completed = False

    async def on_download_error(self, error, button=None):
        self.errors.append(str(error))

    async def on_download_complete(self):
        self.completed = True


def test_the_default_task_limit_is_125_gb():
    assert Config.TASK_SIZE_LIMIT == "125GB"
    assert tm._size_limit_bytes("TASK_SIZE_LIMIT") == LIMIT


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("125GB", LIMIT),
        ("1k", 1024),
        ("1073741824", 1073741824),
        (LIMIT, LIMIT),
        ("0", 0),
        (0, 0),
        ("", 0),
    ],
)
def test_task_size_limit_is_read_the_way_it_is_written(monkeypatch, written, expected):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", written)
    assert tm._size_limit_bytes("TASK_SIZE_LIMIT") == expected


@pytest.mark.parametrize("written", [0, "0", ""])
def test_a_zero_task_limit_is_off_without_a_warning(monkeypatch, caplog, written):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", written)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert tm._size_limit_bytes("TASK_SIZE_LIMIT") == 0
    assert caplog.text == ""


def test_an_unreadable_task_limit_is_off_and_warns(monkeypatch, caplog):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "100 elephants")
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert tm._size_limit_bytes("TASK_SIZE_LIMIT") == 0
    assert "TASK_SIZE_LIMIT" in caplog.text
    assert "which is not a size this bot understands" in caplog.text


def test_a_task_at_the_limit_is_allowed(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    assert tm.task_size_refusal(_Listener(size=LIMIT)) is None
    assert tm.task_size_refusal(_Listener(size=0)) is None


def test_a_task_one_byte_over_the_limit_is_refused(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    refusal = tm.task_size_refusal(_Listener(size=LIMIT + 1))
    assert refusal == (
        f"Task is {tm.get_readable_file_size(LIMIT + 1)}, over the per-task limit"
        f" of {tm.get_readable_file_size(LIMIT)}."
    )
    assert "125.00GB" in refusal


def test_the_owner_is_not_exempt_from_the_task_limit(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    listener = _Listener(size=LIMIT + 1, user_id=Config.OWNER_ID)
    assert tm.task_size_refusal(listener) is not None


def test_a_recovered_task_is_exempt(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    listener = _Listener(size=LIMIT + 1, recovered=True)
    assert tm.task_size_refusal(listener) is None


def test_an_explicit_size_overrides_the_listener_size(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    assert tm.task_size_refusal(_Listener(size=0), LIMIT + 1) is not None
    assert tm.task_size_refusal(_Listener(size=LIMIT + 1), LIMIT) is None


class _DirectTask(_Listener):
    def __init__(self, details):
        super().__init__(size=0)
        self.link = details
        self.mid = 1
        self.multi = 1
        self.is_rss = False
        self.message = None
        self.started = False

    async def on_download_start(self):
        self.started = True


def _details(total_size):
    return {
        "contents": [{"url": "https://cdn.test/file.bin"}],
        "total_size": total_size,
        "title": "file.bin",
    }


async def test_direct_download_over_the_limit_is_refused_before_it_starts(monkeypatch):
    from bot.helper.download import direct_downloader as dd

    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    built = []
    monkeypatch.setattr(dd, "DirectListener", lambda *a, **k: built.append(a))

    listener = _DirectTask(_details(LIMIT + 1))
    await dd.add_direct_download(listener, "/downloads/1")

    assert len(listener.errors) == 1
    assert "over the per-task limit of 125.00GB" in listener.errors[0]
    assert built == []
    assert listener.started is False


async def test_direct_download_at_the_limit_proceeds(monkeypatch):
    from bot.helper.download import direct_downloader as dd

    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    built = []

    class _FakeDirect:
        async def download(self, contents):
            self.contents = contents

    def _make_direct(*args, **kwargs):
        instance = _FakeDirect()
        built.append(instance)
        return instance

    async def no_queue(listener):
        return False, None

    async def no_send(message):
        return None

    class _NullLock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(dd, "DirectListener", _make_direct)
    monkeypatch.setattr(dd, "check_running_tasks", no_queue)
    monkeypatch.setattr(dd, "send_status_message", no_send)
    monkeypatch.setattr(dd, "DirectStatus", lambda *a, **k: object())
    monkeypatch.setattr(dd, "task_dict", {})
    monkeypatch.setattr(dd, "task_dict_lock", _NullLock())

    listener = _DirectTask(_details(LIMIT))
    await dd.add_direct_download(listener, "/downloads/1")

    assert listener.errors == []
    assert listener.size == LIMIT
    assert listener.started is True
    assert len(built) == 1
    assert built[0].contents == listener.link["contents"]


def _torrent(tag="42", size=0, total_size=0, state="downloading", name="big"):
    return SimpleNamespace(
        tags=[tag],
        state=state,
        name=name,
        size=size,
        total_size=total_size,
        hash="abc123",
    )


async def _run_qbit_poll(monkeypatch, torrent, listener=None):
    from bot.helper.listeners import qbit_listener as ql

    errors = []
    polls = {"count": 0}

    async def info():
        polls["count"] += 1
        return [torrent] if polls["count"] == 1 else []

    async def on_error(err, tor):
        errors.append((err, tor))

    async def no_sleep(seconds):
        return None

    _info = info

    class _Torrents:
        info = staticmethod(_info)

    monkeypatch.setattr(
        ql,
        "TorrentManager",
        SimpleNamespace(qbittorrent=SimpleNamespace(torrents=_Torrents())),
    )
    monkeypatch.setattr(ql, "_on_download_error", on_error)
    monkeypatch.setattr(ql, "qb_torrents", {torrent.tags[0]: {}})
    monkeypatch.setattr(ql, "qb_listener_lock", asyncio.Lock())
    monkeypatch.setattr(ql, "intervals", {"qb": ""})
    monkeypatch.setattr(
        ql,
        "task_dict",
        {42: SimpleNamespace(listener=listener or _Listener(size=0))},
    )
    monkeypatch.setattr(ql, "task_dict_lock", asyncio.Lock())
    monkeypatch.setattr(ql, "sleep", no_sleep)

    await ql._qb_listener.__wrapped__()
    return errors


async def test_qbit_refuses_a_torrent_whose_metadata_exceeds_the_limit(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    tor = _torrent(size=LIMIT + 1, total_size=LIMIT + 1)

    errors = await _run_qbit_poll(monkeypatch, tor)

    assert len(errors) == 1
    refusal, tor_info = errors[0]
    assert tor_info is tor
    assert "over the per-task limit of 125.00GB" in refusal


async def test_qbit_admits_a_torrent_at_the_limit(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    tor = _torrent(size=LIMIT, total_size=LIMIT)

    assert await _run_qbit_poll(monkeypatch, tor) == []


async def test_qbit_measures_the_limit_on_selected_files(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    tor = _torrent(size=LIMIT, total_size=1_800_000_000_000)

    assert await _run_qbit_poll(monkeypatch, tor) == []


async def test_qbit_defers_the_limit_while_file_selection_is_pending(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    tor = _torrent(size=LIMIT + 1, total_size=LIMIT + 1, state="stoppedDL")

    errors = await _run_qbit_poll(
        monkeypatch, tor, _Listener(size=0, select_pending=True)
    )

    assert errors == []


async def test_qbit_refuses_after_selection_is_confirmed(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    tor = _torrent(size=LIMIT + 1, total_size=1_800_000_000_000)

    errors = await _run_qbit_poll(
        monkeypatch, tor, _Listener(size=0, select_pending=False)
    )

    assert len(errors) == 1
    refusal, tor_info = errors[0]
    assert tor_info is tor
    assert "over the per-task limit of 125.00GB" in refusal


async def _run_aria2_started(monkeypatch, total_length):
    from bot.helper.listeners import aria2_listener as al

    listener = _Listener(size=0)
    removed = []

    async def tell_status(gid):
        assert gid == "g1"
        return {
            "gid": "g1",
            "totalLength": str(total_length),
            "dir": "/d/1",
            "files": [{"path": "/d/1/f.bin"}],
        }

    async def get_option(gid):
        return {}

    async def get_task(gid):
        assert gid == "g1"
        return SimpleNamespace(listener=listener, queued=False)

    async def no_sleep(seconds):
        return None

    async def remove(job):
        removed.append(job)

    class _Api:
        tellStatus = staticmethod(tell_status)
        getOption = staticmethod(get_option)

    monkeypatch.setattr(al, "get_task_by_gid", get_task)
    monkeypatch.setattr(al, "sleep", no_sleep)
    monkeypatch.setattr(al, "TorrentManager", SimpleNamespace(aria2_remove=remove))

    await al._on_download_started(_Api(), {"params": [{"gid": "g1"}]})
    return listener, removed


async def test_aria2_refuses_a_download_whose_size_exceeds_the_limit(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")

    listener, removed = await _run_aria2_started(monkeypatch, LIMIT + 1)

    assert len(removed) == 1
    assert len(listener.errors) == 1
    assert "over the per-task limit of 125.00GB" in listener.errors[0]


async def test_aria2_admits_a_download_at_the_limit(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")

    listener, removed = await _run_aria2_started(monkeypatch, LIMIT)

    assert removed == []
    assert listener.errors == []
    assert listener.name == "f.bin"


def _multi_video_helper():
    from bot.helper.download.multi_video_download import MultiVideoDownloadHelper

    return MultiVideoDownloadHelper(SimpleNamespace(is_cancelled=False, size=0))


def test_multi_video_progress_over_the_limit_aborts(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    helper = _multi_video_helper()
    helper._processed = LIMIT

    with pytest.raises(SystemExit) as exc:
        helper._on_progress({"status": "downloading", "downloaded_bytes": 1})

    refusal = str(exc.value)
    assert helper._limit_refusal == refusal
    assert "over the per-task limit of 125.00GB" in refusal


def test_multi_video_progress_at_the_limit_continues(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    helper = _multi_video_helper()
    helper._processed = LIMIT - 10

    helper._on_progress({"status": "downloading", "downloaded_bytes": 10})

    assert helper._limit_refusal == ""


def _direct_listener(monkeypatch, tell_status):
    from bot.helper.listeners import direct_listener as dl

    removed = []

    async def remove(job):
        removed.append(job)

    async def no_sleep(seconds):
        return None

    torrent_manager = SimpleNamespace(
        aria2=SimpleNamespace(tellStatus=tell_status),
        aria2_remove=remove,
    )
    monkeypatch.setattr(dl, "TorrentManager", torrent_manager)
    monkeypatch.setattr(dl, "sleep", no_sleep)
    listener = _Listener(size=0)
    return dl.DirectListener("/downloads/1", listener, {}), listener, removed


async def test_direct_runtime_refusal_stops_and_errors_once(monkeypatch):
    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    polls = {"count": 0}

    async def tell_status(gid):
        polls["count"] += 1
        status = "active" if polls["count"] <= 2 else "complete"
        return {"gid": gid, "totalLength": str(LIMIT + 1), "status": status}

    direct, listener, removed = _direct_listener(monkeypatch, tell_status)

    assert await direct._await_download("g1", "/downloads/1/a.bin") is None
    assert len(listener.errors) == 1
    assert "over the per-task limit" in listener.errors[0]
    assert direct._size_refusal == listener.errors[0]
    assert len(removed) == 1

    assert await direct._await_download("g2", "/downloads/1/b.bin") is None
    assert len(listener.errors) == 1
    assert len(removed) == 2


async def test_a_refused_direct_batch_does_not_complete(monkeypatch):
    async def tell_status(gid):
        return {"gid": gid, "totalLength": "0", "status": "active"}

    direct, listener, removed = _direct_listener(monkeypatch, tell_status)
    direct._size_refusal = "Task is over the limit."

    async def download_one(content):
        return None

    monkeypatch.setattr(direct, "_download_one", download_one)
    await direct._download_batch([{"url": "https://cdn.test/a.bin"}])

    assert listener.completed is False
    assert listener.errors == []


async def test_a_refused_direct_stream_does_not_finalize(monkeypatch):
    from bot.helper.upload import stream_uploader as su

    async def tell_status(gid):
        return {"gid": gid, "totalLength": "0", "status": "active"}

    direct, listener, removed = _direct_listener(monkeypatch, tell_status)
    listener.stream_upload = True
    finalized = []

    class _Stream:
        def __init__(self, target, path):
            pass

        async def start(self):
            return True

        async def submit(self, path):
            return None

        async def drain(self):
            return None

        async def finalize(self):
            finalized.append(True)

    monkeypatch.setattr(su, "StreamUploader", _Stream)

    async def download_one(content):
        direct._size_refusal = "Task is over the limit."
        return None

    monkeypatch.setattr(direct, "_download_one", download_one)
    await direct._download_stream([{"url": "https://cdn.test/a.bin"}])

    assert finalized == []
    assert listener.completed is False


async def test_aria2_add_refuses_an_oversized_download(monkeypatch, tmp_path):
    from bot.helper.download import aria2_download as ad

    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    listener = _Listener(size=0)
    listener.link = f"{tmp_path}/missing.torrent"
    removed = []
    built = []

    async def no_queue(target):
        return False, None

    async def add_uri(uris, options):
        return "g1"

    async def tell_status(gid):
        return {"gid": gid, "totalLength": str(LIMIT + 1), "errorMessage": ""}

    async def remove(job):
        removed.append(job)

    monkeypatch.setattr(ad, "check_running_tasks", no_queue)
    monkeypatch.setattr(
        ad,
        "TorrentManager",
        SimpleNamespace(
            aria2=SimpleNamespace(addUri=add_uri),
            aria2_status=tell_status,
            aria2_remove=remove,
        ),
    )
    monkeypatch.setattr(ad, "Aria2Status", lambda *a, **k: built.append(a))

    await ad.add_aria2_download(listener, "/downloads/1", None, None, None)

    assert len(listener.errors) == 1
    assert "over the per-task limit" in listener.errors[0]
    assert len(removed) == 1
    assert built == []


async def test_pikpak_refuses_an_oversized_share(monkeypatch, tmp_path):
    from bot.helper.download import pikpak_download as pd

    monkeypatch.setattr(Config, "TASK_SIZE_LIMIT", "125GB")
    listener = _Listener(size=0)
    listener.link = {
        "pikpak": {"url": "https://mypikpak.com/s/Vbig", "share_id": "Vbig"}
    }
    started = []

    async def list_files(url, share_id):
        return [SimpleNamespace(size=LIMIT + 1)]

    async def start():
        started.append(True)
        return True

    helper = pd.PikPakDownloadHelper(listener, client=object())
    monkeypatch.setattr(helper, "_list_files", list_files)
    monkeypatch.setattr(helper, "_start", start)

    await helper.add_download(str(tmp_path))

    assert len(listener.errors) == 1
    assert "over the per-task limit" in listener.errors[0]
    assert started == []
