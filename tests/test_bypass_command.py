"""Tests for the /bypass command's shortlink branch and its dispatcher predicate.

/bypass used to answer a Linkvertise link with "No bypass scraper for
linkvertise.com": the command only knew about thread scrapers, while the
shortener resolvers were reachable from /mirror and /leech alone. These pin the
two behaviours the command now has to keep apart — resolve a shortlink and stop,
versus resolve it and carry on into the page prompt when the target is a thread.
They also pin the shortlink branch walking nested shortlinks end to end, and
answering with the last URL the API did resolve when a later hop fails.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_DU = "bot.helper.download"
_DISPATCHER = f"{_DU}.bypass_dispatcher"


class _DirectDownloadLinkException(Exception):
    pass


@pytest.fixture
def dispatcher(monkeypatch):
    """Import ``bypass_dispatcher`` without the side-effectful ``bot`` package."""
    pkgs = {}
    for name in (
        "bot",
        "bot.helper",
        "bot.helper.util",
        _DU,
    ):
        mod = ModuleType(name)
        mod.__path__ = []
        pkgs[name] = mod
    pkgs[_DU].__path__ = [
        str(_ROOT / "bot" / "helper" / "download")
    ]

    exceptions_mod = ModuleType("bot.helper.util.exceptions")
    exceptions_mod.DirectDownloadLinkException = _DirectDownloadLinkException
    pkgs["bot.helper.util.exceptions"] = exceptions_mod

    semprot_mod = ModuleType(f"{_DU}.semprot_scraper")
    semprot_mod.scrape_pages = AsyncMock(return_value=("Title", [], 1))
    pkgs[f"{_DU}.semprot_scraper"] = semprot_mod

    for name, mod in pkgs.items():
        monkeypatch.setitem(sys.modules, name, mod)

    sys.modules.pop(_DISPATCHER, None)
    return importlib.import_module(_DISPATCHER)


@pytest.fixture
def bypass_cmd(monkeypatch):
    """Import ``bot.modules.bypass`` with its bot-side dependencies stubbed.

    Returns (module, stubs) where ``stubs`` exposes the doubles the command
    talks to, so a test can assert on what the user was actually shown.
    """
    stubs = SimpleNamespace(
        bypass_shortener_targets=MagicMock(return_value=None),
        is_scrape_target=MagicMock(return_value=False),
        bypass_scrape=AsyncMock(return_value=("Thread", [], 3)),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        send_file=AsyncMock(),
        delete_message=AsyncMock(),
    )

    bot_pkg = ModuleType("bot")
    bot_pkg.__path__ = [str(_ROOT / "bot")]
    bot_pkg.bot_loop = MagicMock()

    def _pkg(name):
        mod = ModuleType(name)
        mod.__path__ = []
        return mod

    helper_pkg = _pkg("bot.helper")
    util_pkg = _pkg("bot.helper.util")
    du_pkg = _pkg(_DU)
    tg_pkg = _pkg("bot.helper.telegram")
    tg_pkg.__path__ = [str(_ROOT / "bot" / "helper" / "telegram")]
    modules_pkg = _pkg("bot.modules")
    modules_pkg.__path__ = [str(_ROOT / "bot" / "modules")]

    bot_utils = ModuleType("bot.helper.util.bot_utils")
    bot_utils.new_task = lambda func: func

    async def _sync_to_async(func, *args, **kwargs):
        return func(*args, **kwargs)

    bot_utils.sync_to_async = _sync_to_async

    exceptions_mod = ModuleType("bot.helper.util.exceptions")
    exceptions_mod.DirectDownloadLinkException = _DirectDownloadLinkException

    dispatcher_mod = ModuleType(_DISPATCHER)
    dispatcher_mod.bypass_scrape = stubs.bypass_scrape
    dispatcher_mod.is_scrape_target = stubs.is_scrape_target

    shortener_mod = ModuleType(f"{_DU}.url_shortener_bypass")
    shortener_mod.bypass_shortener_targets = stubs.bypass_shortener_targets

    message_utils = ModuleType("bot.helper.telegram.message_utils")
    message_utils.send_message = stubs.send_message
    message_utils.edit_message = stubs.edit_message
    message_utils.send_file = stubs.send_file
    message_utils.delete_message = stubs.delete_message

    shortener_name = f"{_DU}.url_shortener_bypass"
    for name, mod in {
        "bot": bot_pkg,
        "bot.helper": helper_pkg,
        "bot.helper.util": util_pkg,
        "bot.helper.util.bot_utils": bot_utils,
        "bot.helper.util.exceptions": exceptions_mod,
        _DU: du_pkg,
        _DISPATCHER: dispatcher_mod,
        shortener_name: shortener_mod,
        "bot.helper.telegram": tg_pkg,
        "bot.helper.telegram.message_utils": message_utils,
        "bot.modules": modules_pkg,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    sys.modules.pop("bot.modules.bypass", None)
    sys.modules.pop("bot.helper.telegram.conversation", None)
    return importlib.import_module("bot.modules.bypass"), stubs


def _message(text):
    return SimpleNamespace(
        text=text,
        reply_to_message=None,
        from_user=SimpleNamespace(id=7),
        chat=SimpleNamespace(id=-100),
    )


def _shown(mock):
    """Every message body passed to a send/edit double."""
    return [call.args[-1] for call in mock.await_args_list]


def test_is_scrape_target(dispatcher):
    assert dispatcher.is_scrape_target("https://semprot.com/threads/foo.1/")
    assert dispatcher.is_scrape_target("https://senang.top/threads/foo.1/")
    assert not dispatcher.is_scrape_target("https://linkvertise.com/1/slug")
    assert not dispatcher.is_scrape_target("not a url")


async def test_shortlink_answered_with_target(bypass_cmd):
    module, stubs = bypass_cmd
    stubs.bypass_shortener_targets.return_value = ["https://mega.nz/file/abc#key"]

    await module.bypass_scrape_cmd(
        MagicMock(), _message("/bypass https://linkvertise.com/12345/slug")
    )

    stubs.bypass_shortener_targets.assert_any_call(
        "https://linkvertise.com/12345/slug"
    )
    assert "https://mega.nz/file/abc#key" in _shown(stubs.edit_message)[-1]
    stubs.bypass_scrape.assert_not_awaited()


async def test_nested_shortlinks_are_followed_to_the_end(bypass_cmd):
    module, stubs = bypass_cmd
    chain = {
        "https://linkvertise.com/1/first": ["https://ouo.io/second"],
        "https://ouo.io/second": ["https://linkvertise.com/2/third"],
        "https://linkvertise.com/2/third": ["https://mega.nz/file/abc#key"],
    }
    stubs.bypass_shortener_targets.side_effect = chain.get

    await module.bypass_scrape_cmd(
        MagicMock(), _message("/bypass https://linkvertise.com/1/first")
    )

    assert stubs.bypass_shortener_targets.call_count == 4
    assert "https://mega.nz/file/abc#key" in _shown(stubs.edit_message)[-1]
    stubs.bypass_scrape.assert_not_awaited()


async def test_chain_failure_shows_the_last_resolved_link(bypass_cmd):
    module, stubs = bypass_cmd
    chain = {
        "https://linkvertise.com/1/first": "https://ouo.io/second",
        "https://ouo.io/second": "https://linkvertise.com/2/third",
    }

    def _resolve(link):
        if link in chain:
            return [chain[link]]
        raise _DirectDownloadLinkException(
            "ERROR: ouo bypass failed: Content Not Found."
        )

    stubs.bypass_shortener_targets.side_effect = _resolve

    await module.bypass_scrape_cmd(
        MagicMock(), _message("/bypass https://linkvertise.com/1/first")
    )

    body = _shown(stubs.edit_message)[-1]
    assert "https://linkvertise.com/2/third" in body
    assert "<b>Source:</b>\nhttps://linkvertise.com/1/first" in body
    assert "https://ouo.io/second" not in body
    assert "Content Not Found" not in body
    stubs.bypass_scrape.assert_not_awaited()


async def test_shortlink_cycle_stops_at_the_last_hop(bypass_cmd):
    module, stubs = bypass_cmd
    chain = {
        "https://linkvertise.com/1/a": ["https://ouo.io/b"],
        "https://ouo.io/b": ["https://linkvertise.com/1/a"],
    }
    stubs.bypass_shortener_targets.side_effect = chain.__getitem__

    await module.bypass_scrape_cmd(
        MagicMock(), _message("/bypass https://linkvertise.com/1/a")
    )

    assert stubs.bypass_shortener_targets.call_count == 2
    assert "https://linkvertise.com/1/a" in _shown(stubs.edit_message)[-1]
    stubs.bypass_scrape.assert_not_awaited()


async def test_shortlink_target_is_html_escaped(bypass_cmd):
    module, stubs = bypass_cmd
    stubs.bypass_shortener_targets.return_value = ["https://host/f?a=1&b=2"]

    await module.bypass_scrape_cmd(MagicMock(), _message("/bypass https://ouo.io/x"))

    body = _shown(stubs.edit_message)[-1]
    assert "a=1&amp;b=2" in body


async def test_shortlink_onto_thread_continues_into_page_prompt(bypass_cmd):
    module, stubs = bypass_cmd
    stubs.bypass_shortener_targets.return_value = ["https://semprot.com/threads/foo.1/"]
    stubs.is_scrape_target.side_effect = (
        lambda url: url == "https://semprot.com/threads/foo.1/"
    )

    async def _no_reply(*_args, **_kwargs):
        return None

    module._ask_reply = _no_reply

    await module.bypass_scrape_cmd(
        MagicMock(), _message("/bypass https://linkvertise.com/12345/slug")
    )

    stubs.bypass_scrape.assert_awaited_once_with(
        "https://semprot.com/threads/foo.1/", "1", ""
    )
    assert any("<b>Total pages:</b> 3" in body for body in _shown(stubs.edit_message))


async def test_shortlink_failure_is_reported(bypass_cmd):
    module, stubs = bypass_cmd
    stubs.bypass_shortener_targets.side_effect = _DirectDownloadLinkException(
        "ERROR: linkvertise bypass failed: Content Not Found."
    )

    await module.bypass_scrape_cmd(
        MagicMock(), _message("/bypass https://linkvertise.com/12345/gone")
    )

    assert "Content Not Found" in _shown(stubs.edit_message)[-1]
    stubs.bypass_scrape.assert_not_awaited()


async def test_plain_thread_url_skips_the_shortener(bypass_cmd):
    module, stubs = bypass_cmd
    stubs.is_scrape_target.side_effect = (
        lambda url: url == "https://semprot.com/threads/foo.1/"
    )

    async def _no_reply(*_args, **_kwargs):
        return None

    module._ask_reply = _no_reply

    await module.bypass_scrape_cmd(
        MagicMock(), _message("/bypass https://semprot.com/threads/foo.1/ vidara.to")
    )

    stubs.bypass_shortener_targets.assert_not_called()
    stubs.bypass_scrape.assert_awaited_once_with(
        "https://semprot.com/threads/foo.1/", "1", "vidara.to"
    )


async def test_shortlink_answer_shows_source_destination_and_duration(
    bypass_cmd, monkeypatch
):
    module, stubs = bypass_cmd
    stubs.bypass_shortener_targets.return_value = ["https://mega.nz/file/abc#key"]
    ticks = iter([100.0, 117.0])
    monkeypatch.setattr(module, "monotonic", lambda: next(ticks), raising=False)

    await module.bypass_scrape_cmd(
        MagicMock(),
        _message("/bypass https://link-center.net/878797/1PkqF0ShcwwC"),
    )

    assert _shown(stubs.edit_message)[-1] == (
        "<b>Source:</b>\n"
        "https://link-center.net/878797/1PkqF0ShcwwC\n\n"
        "<b>Destination:</b>\n"
        "https://mega.nz/file/abc#key\n\n"
        "<b>Duration:</b> 17s"
    )

async def test_plain_non_semprot_link_is_answered_with_itself(bypass_cmd, monkeypatch):
    module, stubs = bypass_cmd
    ticks = iter([100.0, 105.0])
    monkeypatch.setattr(module, "monotonic", lambda: next(ticks), raising=False)

    await module.bypass_scrape_cmd(
        MagicMock(),
        _message("/bypass https://mega.nz/file/abc#key"),
    )

    stubs.bypass_scrape.assert_not_awaited()
    assert _shown(stubs.edit_message)[-1] == (
        "<b>Source:</b>\n"
        "https://mega.nz/file/abc#key\n\n"
        "<b>Destination:</b>\n"
        "https://mega.nz/file/abc#key\n\n"
        "<b>Duration:</b> 5s"
    )


async def test_paste_links_are_all_answered_and_chain_stops(bypass_cmd, monkeypatch):
    module, stubs = bypass_cmd
    link = "https://linkvertise.com/337950/773194/dynamic/?r=x"
    chain = {
        link: ["https://rentry.co/zkov8r34?hash=x"],
        "https://rentry.co/zkov8r34?hash=x": [
            "https://www.gigafans.net",
            "https://mega.nz/folder/rXZgCZxA#key",
            "https://t.me/gigafans1",
        ],
    }
    stubs.bypass_shortener_targets.side_effect = chain.get
    ticks = iter([100.0, 105.0])
    monkeypatch.setattr(module, "monotonic", lambda: next(ticks), raising=False)

    await module.bypass_scrape_cmd(MagicMock(), _message(f"/bypass {link}"))

    assert stubs.bypass_shortener_targets.call_count == 2
    stubs.bypass_scrape.assert_not_awaited()
    assert _shown(stubs.edit_message)[-1] == (
        f"<b>Source:</b>\n{link}\n\n"
        "<b>Destination:</b>\n"
        "https://www.gigafans.net\n"
        "https://mega.nz/folder/rXZgCZxA#key\n"
        "https://t.me/gigafans1\n\n"
        "<b>Duration:</b> 5s"
    )
