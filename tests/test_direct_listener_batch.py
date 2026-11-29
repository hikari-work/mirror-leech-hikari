"""The direct-listener batch cap: files download a few at a time.

The real ``bot`` package pulls in the whole dependency chain with import side
effects, so the module is loaded with the package stubbed, like the bunkr and
vidara fixtures in conftest.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def direct_listener(monkeypatch):
    """Load ``listeners/direct_listener.py`` with the ``bot`` package stubbed."""
    for name in ("bot", "bot.core", "bot.helper", "bot.helper.listeners"):
        package = types.ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)

    class _Logger:
        @staticmethod
        def info(msg):
            pass

        error = warning = debug = info

    sys.modules["bot"].LOGGER = _Logger()
    torrent_manager = types.ModuleType("bot.core.torrent_manager")
    torrent_manager.TorrentManager = types.SimpleNamespace(aria2=None)
    torrent_manager.aria2_name = lambda _download: "x"
    monkeypatch.setitem(sys.modules, "bot.core.torrent_manager", torrent_manager)

    spec = importlib.util.spec_from_file_location(
        "bot.helper.listeners.direct_listener",
        _ROOT / "bot" / "helper" / "listeners" / "direct_listener.py",
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(
        sys.modules, "bot.helper.listeners.direct_listener", module
    )
    spec.loader.exec_module(module)
    return module


class _Listener:
    name = "t"
    is_cancelled = False
    stream_upload = False

    async def on_download_complete(self):
        pass

    async def on_download_error(self, error):
        raise AssertionError(error)


async def test_batch_downloads_at_most_ten_files_at_once(direct_listener):
    class _Counting(direct_listener.DirectListener):
        def __init__(self):
            super().__init__("", _Listener(), {})
            self.active = 0
            self.peak = 0

        async def _download_one(self, content):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0.01)
            finally:
                self.active -= 1
            return content

    listener = _Counting()
    contents = [
        {"url": f"https://cdn.test/{i}", "filename": f"f{i}", "path": ""}
        for i in range(30)
    ]

    await listener._download_batch(contents)

    assert listener.peak == 10
