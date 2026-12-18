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

    # Kept in a local so the module stub and ``user_session`` below hand out the
    # same object; a test that swaps a client on it swaps it for both.
    tg_client = SimpleNamespace(user=AsyncMock(), bot=AsyncMock())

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
            # the four settings ``_user_settings`` reads, so a test can drive it
            Config=SimpleNamespace(
                DATABASE_URL="",
                MEDIA_GROUP=False,
                LEECH_FILENAME_PREFIX="",
                FILES_LINKS=False,
            ),
        ),
        "bot.core.telegram_manager": _stub(
            "bot.core.telegram_manager",
            TgClient=tg_client,
            # The real one stands for "the user session, which exists on this
            # path"; here it always does.
            user_session=lambda: tg_client.user,
        ),
        "bot.helper": _pkg("bot.helper"),
        # Real path: the uploader delegates its copy fan-out to
        # ``storage.copy_records``, which imports nothing stubbed, so it is
        # loaded for real from disk. The individual ``bot.helper.util.*``
        # stubs below still win, because a sys.modules entry beats the path.
        "bot.helper.util": _pkg("bot.helper.util"),
        "bot.helper.storage": _pkg(
            "bot.helper.storage",
            str(root / "bot" / "helper" / "storage"),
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
        # Real path, not a stub: the uploader reads a flood's wait through
        # ``telegram.flood``, which needs nothing but the stubbed
        # ``pyrogram.errors`` to import. ``message_utils`` still resolves to the
        # stub below, because sys.modules wins over the path.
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
        # Real path: the uploader, flood pacer and media-group batcher all live
        # in this package and load from disk.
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
    # The siblings are popped too: they bind the stubbed FloodWait and
    # InputMedia classes at import time, so a copy left behind would hand the
    # next test file the wrong ones.
    # ``telegram.flood`` is real but imported under the stubbed errors,
    # so it is dropped with them.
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


# --- _resolve_thumb --------------------------------------------------------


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
    # The module binds the helper at import time, so patch it there.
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


# --- _temp_thumb -----------------------------------------------------------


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


# --- sender dispatch -------------------------------------------------------


def _sender_names(uploader_module):
    return sorted(
        uploader_module.TelegramUploader._SENDERS[k].__name__
        for k in ("documents", "videos", "audios", "photos")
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


# --- reply target and client routing ---------------------------------------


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


# --- the delete that follows a successful send -----------------------------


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


# --- what streaming switches off -------------------------------------------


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

    assert sent == ["/tmp/task/a.mkv"]  # a plain file still goes out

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


# --- _msg_to_reply ---------------------------------------------------------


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


# --- _send_as_photo --------------------------------------------------------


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
