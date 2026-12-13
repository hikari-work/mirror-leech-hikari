"""Tests for the rss download bridge's handling of a send that never landed.

``send_rss`` forwards ``send_rich_message``, whose signature is
``-> types.Message | None``. ``None`` means nothing was sent, so the bridge has
to report that instead of dereferencing it -- which is what it used to do, since
only the error-string case was guarded.

``bot`` is side-effectful on import, so the package is stubbed, in the style of
``tests/test_rss_package.py``.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def _pkg(name):
    mod = ModuleType(name)
    mod.__path__ = []
    return mod


@pytest.fixture
def bridge(monkeypatch):
    """Import ``bot.modules.rss.download_bridge`` with the bot package stubbed.

    Returns (module, stubs): the module under test and the doubles it talks to,
    so a test can assert what the failure path reported.
    """
    errors = []
    bot_pkg = ModuleType("bot")
    bot_pkg.__path__ = [str(_ROOT / "bot")]
    bot_pkg.LOGGER = SimpleNamespace(
        info=lambda message: None,
        warning=lambda message: None,
        error=errors.append,
    )

    core = _pkg("bot.core")
    config_manager = ModuleType("bot.core.config_manager")
    config_manager.Config = SimpleNamespace(CMD_SUFFIX="")

    telegram_manager = ModuleType("bot.core.telegram_manager")
    bot_client = SimpleNamespace(
        get_users=AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    telegram_manager.TgClient = SimpleNamespace(bot=bot_client)

    helper = _pkg("bot.helper")
    telegram = _pkg("bot.helper.telegram")
    message_utils = ModuleType("bot.helper.telegram.message_utils")
    message_utils.send_rss = AsyncMock(return_value=None)

    modules = _pkg("bot.modules")
    rss = _pkg("bot.modules.rss")
    rss.__path__ = [str(_ROOT / "bot" / "modules" / "rss")]

    for name, mod in {
        "bot": bot_pkg,
        "bot.core": core,
        "bot.core.config_manager": config_manager,
        "bot.core.telegram_manager": telegram_manager,
        "bot.helper": helper,
        "bot.helper.telegram": telegram,
        "bot.helper.telegram.message_utils": message_utils,
        "bot.modules": modules,
        "bot.modules.rss": rss,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    sys.modules.pop("bot.modules.rss.download_bridge", None)
    return importlib.import_module("bot.modules.rss.download_bridge"), SimpleNamespace(
        send_rss=message_utils.send_rss, errors=errors
    )


async def test_a_send_that_returns_none_is_reported_not_dereferenced(bridge):
    module, stubs = bridge
    handler = AsyncMock()
    module._resolve_command = lambda command: handler

    await module.start_rss_download(
        "https://host/file.zip", "ql -doc", 7, -100, None, "Title"
    )

    assert any("Failed to send to RSS_CHAT" in m for m in stubs.errors)
    handler.assert_not_awaited()
