"""What the downloader does with a file the CDN answered with the gate.

The gate arrives as HTTP 200 and ~114 bytes of JSON, so aria2 counts it as a
complete download and the junk is uploaded as the video. The downloader's half
of the fix is to read what it actually got, drop it, re-mint that one file's
dlink and fetch again -- and to fail the file when the share will not hand it
over at all.

The aria2 client is stood in for: each ``addUri`` writes the body the CDN would
have served, so the listener sees exactly what a real gated download produces.
``sync_to_async`` is inlined because the real one posts to the bot's event loop,
which no test runs.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

GATE = b'{"request_id_string":"1","request_id":1,"errmsg":"need verify","errno":400141}'


class _Engine:
    """The slice of the aria2 client a direct download talks to."""

    def __init__(self, *bodies):
        self.bodies = list(bodies)
        self.added: list[tuple[str, dict]] = []

    async def addUri(self, uris, options, position=0):
        self.added.append((uris[0], dict(options)))
        body = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        Path(options["dir"], options["out"]).write_bytes(body)
        return f"g{len(self.added)}"

    async def tellStatus(self, gid):
        return {"gid": gid, "status": "complete", "totalLength": "10"}


@pytest.fixture
def engine(monkeypatch):
    """The engine and the bodies it answers with, one per ``addUri``."""
    from bot.core.torrent_manager import TorrentManager

    def build(*bodies):
        wired = _Engine(*bodies)
        monkeypatch.setattr(TorrentManager, "aria2", wired)
        return wired

    async def _remove(_download):
        return None

    monkeypatch.setattr(TorrentManager, "aria2_remove", _remove)
    return build


def _listener(path):
    from bot.helper.listeners.direct_listener import DirectListener

    task = SimpleNamespace(
        mid=42, is_cancelled=False, stream_upload=False, name="n"
    )
    return DirectListener(str(path), task, {"follow-torrent": "false"})


def _entry(filename="a.mp4"):
    return {
        "url": "https://cdn.test/stale",
        "path": "",
        "filename": filename,
        "source": "https://terabox.com/s/abc",
    }


def _inline_sync_to_async(monkeypatch):
    from bot.helper.listeners import direct_listener

    async def _inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(direct_listener, "sync_to_async", _inline)


def _refresh_with(monkeypatch, answer):
    from bot.helper.download.direct_link_generators.hosts import terabox

    monkeypatch.setattr(
        terabox, "terabox_refresh", lambda source, filename: answer
    )


async def test_a_gated_file_is_fetched_again_from_a_re_minted_dlink(
    engine, tmp_path, monkeypatch
):
    """The junk is dropped, not uploaded: the file's second fetch is the real one."""
    wired = engine(GATE, b"real video bytes")
    _inline_sync_to_async(monkeypatch)
    _refresh_with(monkeypatch, ("https://cdn.test/fresh", ["Cookie: ndus=fresh"]))
    listener = _listener(tmp_path)

    path = await listener._download_one(_entry())

    assert path == str(tmp_path / "a.mp4")
    assert [url for url, _ in wired.added] == [
        "https://cdn.test/stale",
        "https://cdn.test/fresh",
    ]
    # The re-mint replaces the header wholesale: the old cookie cannot fetch the
    # new dlink, and two Cookie lines would let aria2 send the wrong one.
    assert wired.added[1][1]["header"] == ["Cookie: ndus=fresh"]
    assert Path(path).read_bytes() == b"real video bytes"
    assert listener._failed == 0


async def test_a_gate_left_by_an_interrupted_run_is_not_skipped(
    engine, tmp_path, monkeypatch
):
    """Resume mode reads a file with no ``.aria2`` beside it as already delivered.

    A run that died after aria2 finished on the gate leaves exactly that, so
    skipping it on sight would upload the junk -- which is the same bug through
    the other door.
    """
    wired = engine(GATE, b"real video bytes")
    _inline_sync_to_async(monkeypatch)
    _refresh_with(monkeypatch, ("https://cdn.test/fresh", ["Cookie: ndus=fresh"]))
    listener = _listener(tmp_path)
    listener._resume = True
    (tmp_path / "a.mp4").write_bytes(GATE)

    path = await listener._download_one(_entry())

    assert path == str(tmp_path / "a.mp4")
    assert [url for url, _ in wired.added] == [
        "https://cdn.test/stale",
        "https://cdn.test/fresh",
    ]
    assert Path(path).read_bytes() == b"real video bytes"


async def test_a_gate_no_re_mint_can_clear_fails_the_file(
    engine, tmp_path, monkeypatch
):
    """The junk file is gone and the file counts as failed, so it is reported."""
    wired = engine(GATE)
    _inline_sync_to_async(monkeypatch)
    _refresh_with(monkeypatch, None)
    listener = _listener(tmp_path)

    path = await listener._download_one(_entry())

    assert path is None
    assert listener._failed == 1
    assert len(wired.added) == 1
    assert not (tmp_path / "a.mp4").exists()
