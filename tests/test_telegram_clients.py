"""Tests for Telegram client creation with proxy configurations."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from bot.core.config_manager import Config
from bot.core.telegram_manager import TgClient, get_user_client


async def test_start_bot_empty_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty TG_PROXY dict should not crash Kurigram Client with ValueError."""
    monkeypatch.setattr(Config, "BOT_TOKEN", "123456789:ABCDefghIJKLmnOPqrSTuvWXyz")
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(Config, "TG_PROXY", {})

    with patch("pyrogram.Client.start", new_callable=AsyncMock):
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"username": "testbot"})(),
        ):
            await TgClient.start_bot()
            assert TgClient.bot is not None
            assert TgClient.bot.proxy is None


async def test_start_bot_valid_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured TG_PROXY dict should be normalized and stored on Client."""
    monkeypatch.setattr(Config, "BOT_TOKEN", "123456789:ABCDefghIJKLmnOPqrSTuvWXyz")
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(
        Config,
        "TG_PROXY",
        {"scheme": "socks5", "hostname": "127.0.0.1", "port": 1080},
    )

    with patch("pyrogram.Client.start", new_callable=AsyncMock):
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"username": "testbot"})(),
        ):
            await TgClient.start_bot()
            assert TgClient.bot is not None
            assert TgClient.bot.proxy is not None


async def test_start_user_empty_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """start_user with empty TG_PROXY should instantiate Client without error."""
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "BQAAAAA...")
    monkeypatch.setattr(Config, "TG_PROXY", {})

    with patch("pyrogram.Client.start", new_callable=AsyncMock):
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"is_premium": False})(),
        ):
            await TgClient.start_user()
            assert TgClient.user is not None
            assert TgClient.user.proxy is None


async def test_get_user_client_empty_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_user_client with empty TG_PROXY should instantiate Client without error."""
    from bot import user_data

    user_id = 99999
    user_data[user_id] = {"USER_SESSION_STRING": "BQAAAAA..."}
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(Config, "TG_PROXY", {})

    with patch("pyrogram.Client.start", new_callable=AsyncMock):
        client = await get_user_client(user_id)
        assert client is not None
        assert client.proxy is None


def test_user_credentials_fall_back_to_bot_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator who set no user pair keeps using the bot's, as before."""
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "bot-hash")
    monkeypatch.setattr(Config, "USER_TELEGRAM_API", 0)
    monkeypatch.setattr(Config, "USER_TELEGRAM_HASH", "")

    assert Config.user_credentials() == (12345, "bot-hash")


def test_user_credentials_use_user_pair_when_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A complete user pair is what the user-account clients sign in with."""
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "bot-hash")
    monkeypatch.setattr(Config, "USER_TELEGRAM_API", 6789)
    monkeypatch.setattr(Config, "USER_TELEGRAM_HASH", "user-hash")

    assert Config.user_credentials() == (6789, "user-hash")


def test_user_credentials_half_set_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Half a pair would pair one app's id with another's hash; use neither."""
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "bot-hash")
    monkeypatch.setattr(Config, "USER_TELEGRAM_API", 6789)
    monkeypatch.setattr(Config, "USER_TELEGRAM_HASH", "")

    assert Config.user_credentials() == (12345, "bot-hash")


async def test_start_user_uses_user_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The USER_SESSION_STRING client is a user account, so it takes the pair."""
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(Config, "USER_TELEGRAM_API", 6789)
    monkeypatch.setattr(
        Config, "USER_TELEGRAM_HASH", "fedcba9876543210fedcba9876543210"
    )
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "BQAAAAA...")
    monkeypatch.setattr(Config, "TG_PROXY", {})

    with patch("pyrogram.Client.start", new_callable=AsyncMock):
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"is_premium": False})(),
        ):
            await TgClient.start_user()
            assert TgClient.user is not None
            assert TgClient.user.api_id == 6789
            assert TgClient.user.api_hash == "fedcba9876543210fedcba9876543210"
    TgClient.user = None


async def test_get_user_client_uses_user_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sessions born from /login are used with the pair they were made under."""
    from bot import user_clients, user_data

    user_id = 99998
    user_data[user_id] = {"USER_SESSION_STRING": "BQAAAAA..."}
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(Config, "USER_TELEGRAM_API", 6789)
    monkeypatch.setattr(
        Config, "USER_TELEGRAM_HASH", "fedcba9876543210fedcba9876543210"
    )
    monkeypatch.setattr(Config, "TG_PROXY", {})

    with patch("pyrogram.Client.start", new_callable=AsyncMock):
        client = await get_user_client(user_id)

    try:
        assert client is not None
        assert client.api_id == 6789
        assert client.api_hash == "fedcba9876543210fedcba9876543210"
    finally:
        user_clients.pop(user_id, None)
        user_data.pop(user_id, None)

MAIN_TOKEN = "123456789:ABCDefghIJKLmnOPqrSTuvWXyz"
HELPER_TOKEN = "987654321:ABCDefghIJKLmnOPqrSTuvWXyz"
STAGING_CHAT = "-1001234567890"


def _configure_main_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Config, "BOT_TOKEN", MAIN_TOKEN)
    monkeypatch.setattr(Config, "TELEGRAM_API", 12345)
    monkeypatch.setattr(Config, "TELEGRAM_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(Config, "TG_PROXY", {})


async def test_helper_bot_starts_when_token_and_staging_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both helper keys present starts a second, update-less client."""
    _configure_main_bot(monkeypatch)
    monkeypatch.setattr(Config, "HELPER_BOT_TOKEN", HELPER_TOKEN)
    monkeypatch.setattr(Config, "HELPER_STAGING_CHAT", STAGING_CHAT)
    monkeypatch.setattr(TgClient, "helper", None)

    with patch("pyrogram.Client.start", new_callable=AsyncMock) as start:
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"username": "testbot"})(),
        ):
            await TgClient.start_bot()

    assert TgClient.helper is not None
    assert TgClient.helper.name == HELPER_TOKEN.split(":", 1)[0]
    assert TgClient.helper.bot_token == HELPER_TOKEN
    assert TgClient.helper.no_updates is True
    assert start.await_count == 2


@pytest.mark.parametrize(
    ("helper_token", "staging_chat"),
    [
        ("", STAGING_CHAT),
        (HELPER_TOKEN, ""),
    ],
)
async def test_helper_bot_not_started_without_both_keys(
    monkeypatch: pytest.MonkeyPatch,
    helper_token: str,
    staging_chat: str,
) -> None:
    """A helper missing its token or staging chat is not started."""
    _configure_main_bot(monkeypatch)
    monkeypatch.setattr(Config, "HELPER_BOT_TOKEN", helper_token)
    monkeypatch.setattr(Config, "HELPER_STAGING_CHAT", staging_chat)
    monkeypatch.setattr(TgClient, "helper", None)

    with patch("pyrogram.Client.start", new_callable=AsyncMock) as start:
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"username": "testbot"})(),
        ):
            await TgClient.start_bot()

    assert TgClient.helper is None
    assert start.await_count == 1


async def test_helper_bot_rejects_same_token_as_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper token must belong to a different bot than BOT_TOKEN."""
    _configure_main_bot(monkeypatch)
    monkeypatch.setattr(Config, "HELPER_BOT_TOKEN", MAIN_TOKEN)
    monkeypatch.setattr(Config, "HELPER_STAGING_CHAT", STAGING_CHAT)
    monkeypatch.setattr(TgClient, "helper", None)

    with patch("pyrogram.Client.start", new_callable=AsyncMock) as start:
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"username": "testbot"})(),
        ):
            await TgClient.start_bot()

    assert TgClient.helper is None
    assert start.await_count == 1


async def test_helper_bot_start_failure_keeps_main_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A helper that fails to start is dropped without stopping the main bot."""
    _configure_main_bot(monkeypatch)
    monkeypatch.setattr(Config, "HELPER_BOT_TOKEN", HELPER_TOKEN)
    monkeypatch.setattr(Config, "HELPER_STAGING_CHAT", STAGING_CHAT)
    monkeypatch.setattr(TgClient, "helper", None)

    with patch("pyrogram.Client.start", new_callable=AsyncMock) as start:
        start.side_effect = [None, RuntimeError("helper boom")]
        with patch(
            "bot.core.telegram_manager.own_account",
            return_value=type("User", (), {"username": "testbot"})(),
        ):
            await TgClient.start_bot()

    assert TgClient.bot is not None
    assert TgClient.helper is None


async def test_stop_stops_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stopping the clients also stops the helper client."""
    helper = type("Helper", (), {"stop": AsyncMock(), "restart": AsyncMock()})()
    bot = type("Bot", (), {"stop": AsyncMock(), "restart": AsyncMock()})()
    monkeypatch.setattr(TgClient, "bot", bot)
    monkeypatch.setattr(TgClient, "helper", helper)
    monkeypatch.setattr(TgClient, "user", None)

    with patch(
        "bot.core.telegram_manager.fast_upload.discard", new_callable=AsyncMock
    ) as discard:
        with patch(
            "bot.core.telegram_manager.stop_user_clients", new_callable=AsyncMock
        ):
            await TgClient.stop()

    helper.stop.assert_awaited_once()
    discard.assert_any_await(helper)


async def test_reload_restarts_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reloading the clients also restarts the helper client."""
    helper = type("Helper", (), {"stop": AsyncMock(), "restart": AsyncMock()})()
    bot = type("Bot", (), {"stop": AsyncMock(), "restart": AsyncMock()})()
    monkeypatch.setattr(TgClient, "bot", bot)
    monkeypatch.setattr(TgClient, "helper", helper)
    monkeypatch.setattr(TgClient, "user", None)

    with patch(
        "bot.core.telegram_manager.fast_upload.discard", new_callable=AsyncMock
    ) as discard:
        await TgClient.reload()

    helper.restart.assert_awaited_once()
    discard.assert_any_await(helper)
