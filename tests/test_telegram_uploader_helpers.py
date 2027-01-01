"""Unit tests for the per-file helpers extracted out of _upload_file.

Covers thumbnail resolution and cleanup, sender dispatch, and the split-file
media group bookkeeping. The album itself is exercised by
test_telegram_uploader_album.py.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def _stub(name, **attrs):
    mod = ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _pkg(name, path=None):
    mod = ModuleType(name)
    mod.__path__ = [] if path is None else [path]
    return mod


class _InputMedia:
    def __init__(self, media=None, caption=None, **kwargs):
        self.media = media
        self.caption = caption


class _ReplyParameters:
    def __init__(self, message_id=None, **kwargs):
        self.message_id = message_id


class _Err(Exception):
    pass


@pytest.fixture
def uploader_module(monkeypatch):
    """Import the Telegram uploader with its dependencies stubbed out."""
    root = Path(__file__).resolve().parent.parent

    def _passthrough(*_args, **_kwargs):
        return lambda func: func

    tg_client = SimpleNamespace(user=AsyncMock(), bot=AsyncMock(), helper=None)

    aiofiles_os = _stub(
        "aiofiles.os",
        remove=AsyncMock(),
        rename=AsyncMock(),
        path=SimpleNamespace(
            exists=AsyncMock(return_value=False),
            isfile=AsyncMock(return_value=False),
            getsize=AsyncMock(return_value=1),
        ),
    )

    modules = {
        "PIL": _stub("PIL", Image=SimpleNamespace(open=lambda *_a, **_k: None)),
        "natsort": _stub("natsort", natsorted=sorted),
        "aiofiles": _pkg("aiofiles"),
        "aiofiles.os": aiofiles_os,
        "tenacity": _stub(
            "tenacity",
            retry=_passthrough,
            wait_exponential=_passthrough,
            stop_after_attempt=_passthrough,
            retry_if_exception_type=_passthrough,
            RetryError=type("RetryError", (Exception,), {}),
        ),
        "pyrogram": _pkg("pyrogram"),
        "pyrogram.errors": _stub(
            "pyrogram.errors",
            FloodWait=type("FloodWait", (_Err,), {}),
            FloodPremiumWait=type("FloodPremiumWait", (_Err,), {}),
            RPCError=type("RPCError", (_Err,), {}),
            BadRequest=type("BadRequest", (_Err,), {}),
        ),
        "pyrogram.types": _stub(
            "pyrogram.types",
            InputMediaVideo=type("InputMediaVideo", (_InputMedia,), {}),
            InputMediaDocument=type("InputMediaDocument", (_InputMedia,), {}),
            InputMediaPhoto=type("InputMediaPhoto", (_InputMedia,), {}),
            ReplyParameters=_ReplyParameters,
        ),
        "bot": _stub("bot", intervals={"stopAll": False}),
        "bot.core": _pkg("bot.core"),
        "bot.core.config_manager": _stub(
            "bot.core.config_manager",
            Config=SimpleNamespace(
                DATABASE_URL="",
                MEDIA_GROUP=False,
                LEECH_FILENAME_PREFIX="",
                FILES_LINKS=False,
                HELPER_BOT_TOKEN="",
                HELPER_STAGING_CHAT="",
            ),
        ),
        "bot.core.telegram_manager": _stub(
            "bot.core.telegram_manager",
            TgClient=tg_client,
            user_session=lambda: tg_client.user,
        ),
        "bot.helper": _pkg("bot.helper"),
        "bot.helper.util": _pkg("bot.helper.util"),
        "bot.helper.storage": _pkg(
            "bot.helper.storage",
            str(root / "bot" / "helper" / "storage"),
        ),
        "bot.helper.storage.db_handler": _stub(
            "bot.helper.storage.db_handler",
            database=SimpleNamespace(
                add_uploaded_file=AsyncMock(),
                get_uploaded_files=AsyncMock(return_value=[]),
                rewrite_uploaded_album=AsyncMock(),
            ),
        ),
        "bot.helper.util.bot_utils": _stub(
            "bot.helper.util.bot_utils", sync_to_async=AsyncMock()
        ),
        "bot.helper.util.files_utils": _stub(
            "bot.helper.util.files_utils",
            is_archive=lambda _p: False,
            get_base_name=lambda p: p,
        ),
        "bot.helper.util.media_utils": _stub(
            "bot.helper.util.media_utils",
            get_media_info=AsyncMock(return_value=(10, "artist", "title")),
            get_document_type=AsyncMock(return_value=(False, False, True)),
            get_video_thumbnail=AsyncMock(return_value=None),
            get_audio_thumbnail=AsyncMock(return_value=None),
            get_multiple_frames_thumbnail=AsyncMock(return_value=None),
            fit_telegram_photo=AsyncMock(side_effect=lambda path: (path, None)),
        ),
        "bot.helper.util.shutil_helper": _stub(
            "bot.helper.util.shutil_helper", rmtree=AsyncMock()
        ),
        "bot.helper.telegram": _pkg(
            "bot.helper.telegram",
            str(root / "bot" / "helper" / "telegram"),
        ),
        "bot.helper.telegram.message_utils": _stub(
            "bot.helper.telegram.message_utils",
            chat_of=lambda message: message.chat,
            delete_message=AsyncMock(),
            rich_input=lambda text: ("rich", text),
        ),
        "bot.helper.upload": _pkg(
            "bot.helper.upload",
            str(root / "bot" / "helper" / "upload"),
        ),
    }
    modules["bot"].__path__ = []
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)

    pkg = "bot.helper.upload"
    target = f"{pkg}.telegram_uploader"
    siblings = (
        f"{pkg}.flood_pacer",
        f"{pkg}.media_group_batcher",
        "bot.helper.telegram.flood",
    )
    for name in (target, *siblings):
        sys.modules.pop(name, None)
    module = importlib.import_module(target)
    yield module
    for name in (target, *siblings):
        sys.modules.pop(name, None)


class FakeMessage:
    _next_id = 200

    def __init__(self, kind=None, caption=None):
        FakeMessage._next_id += 1
        self.id = FakeMessage._next_id
        self.chat = SimpleNamespace(id=-1001, type=SimpleNamespace(name="CHANNEL"))
        self.caption = caption
        self.message_thread_id = None
        self.link = f"https://t.me/c/1001/{self.id}"
        self.photo = (
            SimpleNamespace(file_id=f"photo{self.id}") if kind == "photo" else None
        )
        self.video = (
            SimpleNamespace(file_id=f"video{self.id}") if kind == "video" else None
        )
        self.document = (
            SimpleNamespace(file_id=f"doc{self.id}") if kind == "document" else None
        )
        self.audio = (
            SimpleNamespace(file_id=f"audio{self.id}") if kind == "audio" else None
        )


def _make_uploader(uploader_module):
    """Minimal uploader for exercising the per-file helpers directly."""
    listener = SimpleNamespace(
        thumb="none",
        user_id=1,
        client=SimpleNamespace(),
        is_cancelled=False,
        as_doc=False,
        hybrid_leech=False,
        user_transmission=False,
        thumbnail_layout=None,
        screen_shots=None,
        is_super_chat=True,
        up_dest=None,
        clone_dump_chats={},
        copy_preset="",
        copy_units=[],
        user_dict={},
        mid=1,
        message=None,
    )
    uploader = uploader_module.TelegramUploader(listener, "/tmp/task")
    uploader._thumb = None
    uploader._sent_msg = FakeMessage()
    uploader._batcher.enabled = True
    return uploader


def test_speed_is_the_recent_rate_not_the_cumulative_average(
    uploader_module, monkeypatch
) -> None:
    """A resumed upload starts slow, then speeds up; the display must follow.

    ``_processed_bytes / elapsed`` reported the whole task's average, so a
    restart that ramped from 5 to 40 MB/s kept showing the ramp forever.
    """
    clock = [100.0]
    monkeypatch.setattr(uploader_module, "time", lambda: clock[0])
    uploader = _make_uploader(uploader_module)

    uploader._processed_bytes = 10 * 1024 * 1024
    clock[0] = 101.0
    assert uploader.speed == 10 * 1024 * 1024

    uploader._processed_bytes = 90 * 1024 * 1024
    clock[0] = 103.0
    assert uploader.speed == 40 * 1024 * 1024

    clock[0] = 103.2
    assert uploader.speed == 40 * 1024 * 1024

    clock[0] = 104.0
    uploader._processed_bytes = 90 * 1024 * 1024
    assert uploader.speed == 0


@pytest.mark.asyncio
async def test_thumbnail_prefers_the_yt_dlp_sidecar(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader_module.aiopath.isfile.side_effect = lambda p: (
        p == "/tmp/task/yt-dlp-thumb/a.jpg"
    )
    thumb = await uploader._resolve_thumb("a.mp4", None, True, False, False)
    assert thumb == "/tmp/task/yt-dlp-thumb/a.jpg"


@pytest.mark.asyncio
async def test_thumbnail_looks_next_to_the_media_file(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader_module.aiopath.isfile.side_effect = lambda p: p == "/tmp/task/a.jpg"
    thumb = await uploader._resolve_thumb("a.mp4", None, True, False, False)
    assert thumb == "/tmp/task/a.jpg"


@pytest.mark.asyncio
async def test_existing_thumb_wins_over_any_lookup(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader_module.aiopath.isfile.side_effect = lambda _p: True
    thumb = await uploader._resolve_thumb(
        "a.mp4", "/thumbs/user.jpg", True, False, False
    )
    assert thumb == "/thumbs/user.jpg"


@pytest.mark.asyncio
async def test_thumbnail_skips_search_for_images(uploader_module, monkeypatch):
    uploader = _make_uploader(uploader_module)
    cover = AsyncMock(return_value="/gen/cover.jpg")
    monkeypatch.setattr(uploader_module, "get_audio_thumbnail", cover)

    thumb = await uploader._resolve_thumb("a.jpg", None, False, True, True)
    assert thumb is None
    cover.assert_not_awaited()


@pytest.mark.asyncio
async def test_thumbnail_uses_embedded_cover_for_audio(uploader_module, monkeypatch):
    uploader = _make_uploader(uploader_module)
    monkeypatch.setattr(
        uploader_module, "get_audio_thumbnail", AsyncMock(return_value="/gen/cover.jpg")
    )

    thumb = await uploader._resolve_thumb("a.m4a", None, False, True, False)
    assert thumb == "/gen/cover.jpg"


@pytest.mark.asyncio
async def test_video_sent_as_document_keeps_no_cover_lookup(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    cover = AsyncMock(return_value="/gen/cover.jpg")
    monkeypatch.setattr(uploader_module, "get_audio_thumbnail", cover)

    thumb = await uploader._resolve_thumb("a.mkv", None, True, True, False)
    assert thumb is None
    cover.assert_not_awaited()


@pytest.mark.asyncio
async def test_temp_thumb_removes_only_generated_thumbs(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader_module.aiopath.exists.return_value = True
    attempt = uploader_module._Attempt("/gen/vid.jpg")
    async with uploader._temp_thumb(attempt):
        pass
    uploader_module.remove.assert_awaited_once_with("/gen/vid.jpg")


@pytest.mark.asyncio
async def test_temp_thumb_keeps_user_thumb(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader._thumb = "/thumbs/user.jpg"
    uploader_module.aiopath.exists.return_value = True
    attempt = uploader_module._Attempt("/thumbs/user.jpg")
    async with uploader._temp_thumb(attempt):
        pass
    uploader_module.remove.assert_not_awaited()


@pytest.mark.asyncio
async def test_temp_thumb_cleans_up_when_send_raises(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader_module.aiopath.exists.return_value = True
    attempt = uploader_module._Attempt("/gen/vid.jpg")
    with pytest.raises(RuntimeError):
        async with uploader._temp_thumb(attempt):
            raise RuntimeError("boom")
    uploader_module.remove.assert_awaited_once_with("/gen/vid.jpg")


@pytest.mark.asyncio
async def test_temp_thumb_keeps_thumb_of_aborted_send(uploader_module):
    """A send that cancellation stopped keeps its thumbnail, matching the early
    return the original code took before any cleanup ran."""
    uploader = _make_uploader(uploader_module)
    uploader_module.aiopath.exists.return_value = True
    attempt = uploader_module._Attempt("/gen/vid.jpg")
    attempt.aborted = True
    async with uploader._temp_thumb(attempt):
        pass
    uploader_module.remove.assert_not_awaited()


def _sender_names(uploader_module):
    return sorted(
        uploader_module.TelegramUploader._SENDERS[k].__name__
        for k in ("documents", "videos", "audios", "photos")
    )


@pytest.mark.asyncio
async def test_cancel_task_tells_the_listener_it_was_cancelled(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader._listener.name = "task"
    uploader._listener.on_upload_error = AsyncMock()

    await uploader.cancel_task()

    uploader._listener.on_upload_error.assert_awaited_once_with(
        "your upload has been stopped!", cancelled=True
    )


def test_sender_table_covers_all_four_kinds(uploader_module):
    assert _sender_names(uploader_module) == [
        "_send_as_audio",
        "_send_as_document",
        "_send_as_photo",
        "_send_as_video",
    ]


def test_pick_key_prefers_document_for_force(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader._listener.as_doc = False
    assert uploader._pick_key(True, True, False, False) == "documents"


def test_pick_key_obeys_as_doc_setting(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader._listener.as_doc = True
    assert uploader._pick_key(False, True, False, False) == "documents"


def test_pick_key_buckets_by_media_type(uploader_module):
    uploader = _make_uploader(uploader_module)
    assert uploader._pick_key(False, True, False, False) == "videos"
    assert uploader._pick_key(False, False, True, False) == "audios"
    assert uploader._pick_key(False, False, False, True) == "photos"
    assert uploader._pick_key(False, False, False, False) == "documents"


def test_send_client_follows_the_hybrid_size_switch(uploader_module):
    """Hybrid leech flips client per file, which is why the anchor is addressed
    by id instead of being re-fetched through whichever client needs it next."""
    uploader = _make_uploader(uploader_module)
    tg_client = sys.modules["bot.core.telegram_manager"].TgClient

    uploader._user_session = False
    assert uploader._send_client is uploader._listener.client
    uploader._user_session = True
    assert uploader._send_client is tg_client.user


def test_reply_args_target_the_anchor_chat_and_topic(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader._sent_msg.message_thread_id = 77

    args = uploader._reply_args()

    assert args["chat_id"] == uploader._sent_msg.chat.id
    assert args["message_thread_id"] == 77
    assert args["reply_parameters"].message_id == uploader._sent_msg.id


async def _drive_one_file(uploader_module, monkeypatch, *, cancelled=False):
    """Run ``_upload_one`` over one file that is sent without any network."""
    uploader = _make_uploader(uploader_module)
    uploader._up_path = "/tmp/task/a.mkv"
    uploader._listener.is_cancelled = cancelled
    monkeypatch.setattr(
        sys.modules["aiofiles.os"].path, "exists", AsyncMock(return_value=True)
    )
    sent = []

    async def prepare(file_, dirpath):
        return f"<code>{file_}</code>"

    async def upload_file(cap_mono, file_, f_path):
        sent.append(file_)

    async def pace():
        pass

    monkeypatch.setattr(uploader, "_prepare_file", prepare)
    monkeypatch.setattr(uploader, "_upload_file", upload_file)
    monkeypatch.setattr(uploader, "_pacer", SimpleNamespace(pace=pace))
    await uploader._upload_one("a.mkv", "/tmp/task", "/tmp/task/a.mkv")
    return uploader, sent


async def test_a_file_that_cannot_be_deleted_is_still_uploaded(
    uploader_module, monkeypatch
):
    """Deleting is cleanup: a failed unlink must not turn a sent file corrupt."""
    removed = []

    async def unlinkable(path):
        removed.append(path)
        raise OSError("read-only file system")

    monkeypatch.setattr(uploader_module, "remove", unlinkable)

    uploader, sent = await _drive_one_file(uploader_module, monkeypatch)

    assert sent == ["a.mkv"]
    assert removed == ["/tmp/task/a.mkv"]
    assert uploader._total_files == 1
    assert uploader._corrupted == 0
    assert uploader._error == ""


async def test_a_sent_file_is_deleted(uploader_module, monkeypatch):
    removed = []

    async def unlink(path):
        removed.append(path)

    monkeypatch.setattr(uploader_module, "remove", unlink)

    uploader, _ = await _drive_one_file(uploader_module, monkeypatch)

    assert removed == ["/tmp/task/a.mkv"]
    assert uploader._corrupted == 0


async def test_a_cancelled_task_keeps_what_it_did_not_send(
    uploader_module, monkeypatch
):
    """The cancel lands while the file is being paced, after it has been sent."""
    removed = []

    async def unlink(path):
        removed.append(path)

    async def cancel_now():
        uploader._listener.is_cancelled = True

    uploader = _make_uploader(uploader_module)
    uploader._up_path = "/tmp/task/a.mkv"
    monkeypatch.setattr(uploader_module, "remove", unlink)
    monkeypatch.setattr(
        sys.modules["aiofiles.os"].path, "exists", AsyncMock(return_value=True)
    )

    async def prepare(file_, dirpath):
        return "<code>a.mkv</code>"

    async def upload_file(cap_mono, file_, f_path):
        pass

    monkeypatch.setattr(uploader, "_prepare_file", prepare)
    monkeypatch.setattr(uploader, "_upload_file", upload_file)
    monkeypatch.setattr(uploader, "_pacer", SimpleNamespace(pace=cancel_now))

    await uploader._upload_one("a.mkv", "/tmp/task", "/tmp/task/a.mkv")

    assert removed == []


class _Recorder:
    """The module logger, kept so a test can assert what was *not* written."""

    def __init__(self):
        self.errors = []

    def error(self, message):
        self.errors.append(message)

    def info(self, message):
        pass

    def warning(self, message):
        pass


async def _send_one(uploader_module, monkeypatch, path, *, exists=True, logger=None):
    """Call ``upload_single`` on a file, recording what it decides to send."""
    uploader = _make_uploader(uploader_module)
    sent = []

    async def upload_one(file_, dirpath, f_path):
        sent.append(f_path)

    monkeypatch.setattr(uploader, "_upload_one", upload_one)
    monkeypatch.setattr(
        sys.modules["aiofiles.os"].path, "exists", AsyncMock(return_value=exists)
    )
    if logger is not None:
        monkeypatch.setattr(uploader_module, "LOGGER", logger)
    await uploader.upload_single(path)
    return uploader, sent


@pytest.mark.parametrize("route", ["the setting", "a copy preset"])
async def test_init_stream_switches_the_album_batcher_off(
    uploader_module, monkeypatch, route
):
    """A streamed file stays its own message, whatever the settings ask for.

    Both routes are covered because ``_user_settings`` is the thing that turns
    grouping on, and a copy preset turns it on unconditionally: the switch has
    to come after that call, not before it. Holding a file back would delete the
    message the user is already reading when the album finally goes out, at the
    end of a task whose files are gone by then.
    """
    uploader = _make_uploader(uploader_module)
    if route == "a copy preset":
        uploader._listener.copy_preset = "preset"
    else:
        monkeypatch.setattr(
            sys.modules["bot.core.config_manager"].Config, "MEDIA_GROUP", True
        )

    assert await uploader.init_stream() is True

    assert uploader._batcher.enabled is False


async def test_a_streamed_upload_skips_what_is_not_media(uploader_module, monkeypatch):
    """A thumbnail or a screenshot is not a file to send.

    ``upload`` gets that for free by walking the task directory; a stream is
    handed paths by its downloader, so it has to recognise them by name.
    """
    _, sent = await _send_one(uploader_module, monkeypatch, "/tmp/task/a.mkv")

    assert sent == ["/tmp/task/a.mkv"]

    for dirname in ("yt-dlp-thumb", "movie_mltbss"):
        _, sent = await _send_one(
            uploader_module, monkeypatch, f"/tmp/task/{dirname}/a.jpg"
        )
        assert sent == []


async def test_a_file_that_vanished_during_a_shutdown_is_not_an_error(
    uploader_module, monkeypatch
):
    """``intervals["stopAll"]`` means the bot is going down mid-task.

    The file not being there is the shutdown, not a fault, and logging it would
    put one line per remaining file in ``log.txt``.
    """
    logger = _Recorder()
    stop_all = sys.modules["bot"].intervals

    monkeypatch.setitem(stop_all, "stopAll", True)
    await _send_one(
        uploader_module, monkeypatch, "/tmp/task/a.mkv", exists=False, logger=logger
    )
    assert logger.errors == []

    monkeypatch.setitem(stop_all, "stopAll", False)
    await _send_one(
        uploader_module, monkeypatch, "/tmp/task/a.mkv", exists=False, logger=logger
    )
    assert len(logger.errors) == 1
    assert "not exists" in logger.errors[0]


async def test_the_upload_placeholder_is_sent_as_a_rich_message(uploader_module):
    """The message the uploads reply to is user-visible, so it is rich too."""
    uploader = _make_uploader(uploader_module)
    send = AsyncMock(return_value=FakeMessage())
    uploader._listener.client = SimpleNamespace(send_rich_message=send)
    uploader._listener.up_dest = -1001
    uploader._listener.message = FakeMessage()
    uploader._listener.chat_thread_id = 7

    assert await uploader._msg_to_reply() is True

    send.assert_awaited_once()
    kwargs = send.await_args.kwargs
    assert kwargs["rich_message"] == ("rich", uploader._listener.message.link)
    assert "text" not in kwargs
    assert kwargs["chat_id"] == -1001
    assert kwargs["message_thread_id"] == 7


@pytest.mark.asyncio
async def test_send_as_photo_sends_the_fitted_copy_and_removes_it(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    temp = "/tmp/task/big.jpg.telegram.jpg"
    monkeypatch.setattr(
        uploader_module,
        "fit_telegram_photo",
        AsyncMock(return_value=(temp, temp)),
    )
    send_photo = AsyncMock(return_value=FakeMessage(kind="photo"))
    uploader._listener.client = SimpleNamespace(send_photo=send_photo)
    uploader_module.remove.reset_mock()

    assert await uploader._send_as_photo("cap", uploader_module._Attempt(None)) is True

    assert send_photo.await_args.kwargs["photo"] == temp
    uploader_module.remove.assert_awaited_once_with(temp)


@pytest.mark.asyncio
async def test_send_as_photo_still_removes_the_copy_when_telegram_refuses(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    temp = "/tmp/task/big.jpg.telegram.jpg"
    monkeypatch.setattr(
        uploader_module,
        "fit_telegram_photo",
        AsyncMock(return_value=(temp, temp)),
    )
    send_photo = AsyncMock(
        side_effect=uploader_module.BadRequest("PHOTO_INVALID_DIMENSIONS")
    )
    uploader._listener.client = SimpleNamespace(send_photo=send_photo)
    uploader_module.remove.reset_mock()

    with pytest.raises(uploader_module.BadRequest):
        await uploader._send_as_photo("cap", uploader_module._Attempt(None))

    uploader_module.remove.assert_awaited_once_with(temp)


def _enable_helper(uploader_module, monkeypatch, staging="-100555"):
    tg_client = sys.modules["bot.core.telegram_manager"].TgClient
    config = sys.modules["bot.core.config_manager"].Config
    monkeypatch.setattr(config, "HELPER_STAGING_CHAT", staging)
    monkeypatch.setattr(config, "HELPER_BOT_TOKEN", "1:token")
    helper = SimpleNamespace()
    monkeypatch.setattr(tg_client, "helper", helper)
    return helper


@pytest.mark.asyncio
async def test_helper_upload_goes_to_staging_and_main_bot_copies_to_destination(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    _enable_helper(uploader_module, monkeypatch)
    tg_client = sys.modules["bot.core.telegram_manager"].TgClient
    anchor = uploader._sent_msg
    anchor.message_thread_id = 5
    staging = FakeMessage(kind="document")
    helper_send = AsyncMock(return_value=staging)
    monkeypatch.setattr(tg_client, "helper", SimpleNamespace(send_document=helper_send))
    copied = FakeMessage(kind="document")
    copy_message = AsyncMock(return_value=copied)
    uploader._listener.client = SimpleNamespace(copy_message=copy_message)
    delete = AsyncMock()
    monkeypatch.setattr(uploader_module, "delete_message", delete)
    uploader._up_path = "/tmp/task/a.bin"

    await uploader._upload_file("<code>a.bin</code>", "a.bin", "/tmp/task/a.bin", True)

    helper_kwargs = helper_send.await_args.kwargs
    assert helper_kwargs["chat_id"] == -100555
    assert "reply_parameters" not in helper_kwargs
    assert "message_thread_id" not in helper_kwargs
    copy_kwargs = copy_message.await_args.kwargs
    assert copy_kwargs["chat_id"] == anchor.chat.id
    assert copy_kwargs["reply_parameters"].message_id == anchor.id
    assert copy_kwargs["message_thread_id"] == 5
    assert copy_kwargs["from_chat_id"] == -100555
    assert copy_kwargs["message_id"] == staging.id
    assert copy_kwargs["disable_notification"] is True
    delete.assert_awaited_once_with(staging)
    assert uploader._sent_msg is copied


@pytest.mark.asyncio
async def test_without_helper_main_bot_sends_to_destination_and_does_not_copy(
    uploader_module,
):
    uploader = _make_uploader(uploader_module)
    anchor = uploader._sent_msg
    anchor.message_thread_id = 9
    send_document = AsyncMock(return_value=FakeMessage(kind="document"))
    copy_message = AsyncMock()
    uploader._listener.client = SimpleNamespace(
        send_document=send_document, copy_message=copy_message
    )
    uploader._up_path = "/tmp/task/a.bin"

    await uploader._upload_file("<code>a.bin</code>", "a.bin", "/tmp/task/a.bin", True)

    kwargs = send_document.await_args.kwargs
    assert kwargs["chat_id"] == anchor.chat.id
    assert kwargs["reply_parameters"].message_id == anchor.id
    assert kwargs["message_thread_id"] == 9
    copy_message.assert_not_awaited()


def test_single_files_alternate_between_both_bots(uploader_module, monkeypatch):
    uploader = _make_uploader(uploader_module)
    helper = _enable_helper(uploader_module, monkeypatch)
    main = uploader._listener.client
    first = uploader._route_client(uploader._sent_msg)
    second = uploader._route_client(uploader._sent_msg)
    assert {id(first[0]), id(second[0])} == {id(helper), id(main)}
    assert sorted([first[1], second[1]]) == [False, True]


def test_user_session_overrides_helper(uploader_module, monkeypatch):
    uploader = _make_uploader(uploader_module)
    _enable_helper(uploader_module, monkeypatch)
    tg_client = sys.modules["bot.core.telegram_manager"].TgClient
    uploader._user_session = True

    assert uploader._uses_helper is False
    assert uploader._send_client is tg_client.user


def test_helper_album_anchor_is_reused_by_main_bot(uploader_module, monkeypatch):
    uploader = _make_uploader(uploader_module)
    helper = _enable_helper(uploader_module, monkeypatch)
    uploader._user_session = False
    uploader._listener.hybrid_leech = False

    assert uploader._send_client is helper
    assert uploader._delivery_client is uploader._listener.client
    assert uploader.anchor_for_group() is uploader.anchor


@pytest.mark.asyncio
async def test_cancelled_helper_copy_aborts_the_send(uploader_module, monkeypatch):
    uploader = _make_uploader(uploader_module)
    _enable_helper(uploader_module, monkeypatch)
    tg_client = sys.modules["bot.core.telegram_manager"].TgClient
    staging = FakeMessage(kind="document")
    monkeypatch.setattr(
        tg_client,
        "helper",
        SimpleNamespace(send_document=AsyncMock(return_value=staging)),
    )
    copy_message = AsyncMock()
    uploader._listener.client = SimpleNamespace(copy_message=copy_message)
    delete = AsyncMock()
    monkeypatch.setattr(uploader_module, "delete_message", delete)

    async def _cancel(*_args, **_kwargs):
        uploader._listener.is_cancelled = True
        return None

    uploader._pacer = SimpleNamespace(guard=_cancel, pace=AsyncMock())
    uploader._up_path = "/tmp/task/a.bin"
    attempt = uploader_module._Attempt(None)

    result = await uploader._send_one(
        "<code>a.bin</code>", "a.bin", "/tmp/task/a.bin", True, attempt
    )

    assert result is False
    assert attempt.aborted is True
    copy_message.assert_not_awaited()
    delete.assert_awaited_once_with(staging)


@pytest.mark.asyncio
async def test_helper_copy_retries_when_staging_message_is_not_readable_yet(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    _enable_helper(uploader_module, monkeypatch)
    tg_client = sys.modules["bot.core.telegram_manager"].TgClient
    anchor = uploader._sent_msg
    staging = FakeMessage(kind="document")
    monkeypatch.setattr(
        tg_client,
        "helper",
        SimpleNamespace(send_document=AsyncMock(return_value=staging)),
    )
    copied = FakeMessage(kind="document")
    copy_message = AsyncMock(
        side_effect=[ValueError("Can't copy this message"), copied]
    )
    uploader._listener.client = SimpleNamespace(copy_message=copy_message)
    monkeypatch.setattr(uploader_module, "sleep", AsyncMock())
    delete = AsyncMock()
    monkeypatch.setattr(uploader_module, "delete_message", delete)
    uploader._up_path = "/tmp/task/a.bin"

    await uploader._upload_file("<code>a.bin</code>", "a.bin", "/tmp/task/a.bin", True)

    assert copy_message.await_count == 2
    assert uploader._sent_msg is copied
    delete.assert_awaited_once_with(staging)
    assert copy_message.await_args.kwargs["chat_id"] == anchor.chat.id


@pytest.mark.asyncio
async def test_failed_helper_copy_restores_the_destination_anchor(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    _enable_helper(uploader_module, monkeypatch)
    anchor = uploader._sent_msg
    staging = FakeMessage(kind="document")
    uploader._sent_msg = staging
    copy_message = AsyncMock(side_effect=ValueError("Can't copy this message"))
    uploader._listener.client = SimpleNamespace(copy_message=copy_message)
    monkeypatch.setattr(uploader_module, "sleep", AsyncMock())
    delete = AsyncMock()
    monkeypatch.setattr(uploader_module, "delete_message", delete)

    with pytest.raises(ValueError):
        await uploader._deliver_helper_upload(anchor)

    assert uploader._sent_msg is anchor
    assert uploader._uses_helper is True
    assert copy_message.await_args.kwargs["chat_id"] == anchor.chat.id
    delete.assert_awaited_once_with(staging)


def test_helper_copy_targets_stored_destination_not_the_anchor(uploader_module):
    uploader = _make_uploader(uploader_module)
    uploader._dest_chat = -100777
    staging = FakeMessage(kind="document")

    args = uploader._copy_target_args(staging)

    assert args["chat_id"] == -100777
    assert "reply_parameters" not in args


@pytest.mark.asyncio
async def test_helper_photos_album_goes_out_from_main_bot_copies(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    _enable_helper(uploader_module, monkeypatch)
    tg_client = sys.modules["bot.core.telegram_manager"].TgClient
    staging = [FakeMessage(kind="photo"), FakeMessage(kind="photo")]
    send_photo = AsyncMock(side_effect=staging)
    monkeypatch.setattr(tg_client, "helper", SimpleNamespace(send_photo=send_photo))
    copies = [FakeMessage(kind="photo"), FakeMessage(kind="photo")]
    album = [FakeMessage(kind="photo"), FakeMessage(kind="photo")]
    for msg in copies:
        msg.reply_to_message_id = None
    client = type(
        "Client",
        (),
        {
            "copy_message": AsyncMock(side_effect=copies),
            "send_media_group": AsyncMock(return_value=album),
            "delete_messages": AsyncMock(),
        },
    )()
    for msg in copies:
        msg._client = client
    uploader._listener.client = client
    delete = AsyncMock()
    monkeypatch.setattr(uploader_module, "delete_message", delete)
    uploader._batcher.enabled = True

    for i in (1, 2):
        uploader._up_path = f"/tmp/task/{i}.jpg"
        await uploader._upload_file(
            f"<code>{i}.jpg</code>", f"{i}.jpg", f"/tmp/task/{i}.jpg"
        )
    await uploader._batcher.send_album()

    assert [call.kwargs["chat_id"] for call in send_photo.await_args_list] == [
        -100555,
        -100555,
    ]
    assert [
        call.kwargs["from_chat_id"] for call in client.copy_message.await_args_list
    ] == [-100555, -100555]
    media = client.send_media_group.await_args.kwargs["media"]
    assert [item.media for item in media] == [
        copies[0].photo.file_id,
        copies[1].photo.file_id,
    ]
    assert client.send_media_group.await_args.kwargs["chat_id"] == copies[0].chat.id
    assert client.delete_messages.await_args.kwargs["message_ids"] == [
        copies[0].id,
        copies[1].id,
    ]
    assert [call.args[0] for call in delete.await_args_list] == staging
    assert uploader._sent_msg is album[-1]


@pytest.mark.asyncio
async def test_staging_equal_to_destination_disables_helper(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    anchor = uploader._sent_msg
    _enable_helper(uploader_module, monkeypatch, staging=str(anchor.chat.id))
    send_document = AsyncMock(return_value=FakeMessage(kind="document"))
    copy_message = AsyncMock()
    uploader._listener.client = SimpleNamespace(
        send_document=send_document, copy_message=copy_message
    )
    uploader._up_path = "/tmp/task/a.bin"

    await uploader._upload_file("<code>a.bin</code>", "a.bin", "/tmp/task/a.bin", True)

    assert send_document.await_args.kwargs["chat_id"] == anchor.chat.id
    copy_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_staging_username_equal_to_destination_disables_helper(
    uploader_module, monkeypatch
):
    uploader = _make_uploader(uploader_module)
    anchor = uploader._sent_msg
    anchor.chat.username = "DumpChat"
    _enable_helper(uploader_module, monkeypatch, staging="@dumpchat")
    send_document = AsyncMock(return_value=FakeMessage(kind="document"))
    copy_message = AsyncMock()
    uploader._listener.client = SimpleNamespace(
        send_document=send_document, copy_message=copy_message
    )
    uploader._up_path = "/tmp/task/a.bin"

    await uploader._upload_file("<code>a.bin</code>", "a.bin", "/tmp/task/a.bin", True)

    assert send_document.await_args.kwargs["chat_id"] == anchor.chat.id
    copy_message.assert_not_awaited()
