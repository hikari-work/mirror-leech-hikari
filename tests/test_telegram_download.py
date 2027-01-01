"""Tests for the Telegram downloader.

A replied file is one file, downloaded by pyrogram and then uploaded -- the
queued way at the end of the task, or, with ``-su``, sent the moment it lands
instead of waiting for an upload slot. A successful download holds the file's
``file_unique_id`` for the life of the process, so the same content re-posted
at another message id is not fetched and sent a second time; only an error or
cancel releases it, so a failed file can still be retried.

The module is loaded under a stubbed bot package -- it reaches into the client
manager at import time, and none of that is needed to drive a download -- with
pyrogram itself real, since the flood-wait retry is part of what is under test.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent


class _Logger:
    @staticmethod
    def info(msg):
        pass

    error = warning = debug = info


class _Lock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Listener:
    """The slice of TaskListener the downloader touches."""

    def __init__(self, stream_upload=False):
        self.name = ""
        self.size = 0
        self.mid = "mid1"
        self.multi = 0
        self.user_id = 7
        self.is_cancelled = False
        self.user_transmission = False
        self.is_super_chat = False
        self.message = object()
        self.started = False
        self.completed = False
        self.error = ""
        self.client = _Client()
        self.stream_upload = stream_upload
        self.stream_notices = []
        self.same_dir = {}
        self.folder_name = ""

    async def on_download_start(self):
        self.started = True

    async def on_download_complete(self):
        self.completed = True

    async def on_download_error(self, error, cancelled=False):
        self.error = str(error)


class _Client:
    def stop_transmission(self):
        pass


class _RecordingUploader:
    """Stands in for ``TelegramUploader``, which the stream component builds."""

    built: list = []

    def __init__(self, listener, path):
        self.listener = listener
        self.path = path
        self.sent = []
        self.finalized = 0
        self.copied = []
        _RecordingUploader.built.append(self)

    async def copy_from_message(self, client, from_chat_id, message_id):
        self.copied.append((client, from_chat_id, message_id))

    async def init_stream(self):
        return True

    async def upload_single(self, file_path):
        self.sent.append(file_path)

    async def finalize_stream(self):
        self.finalized += 1


class _Media:
    file_unique_id = "uid1"
    file_size = 1024
    file_name = "movie.mkv"


class _Message:
    """A replied message whose ``download`` writes the file and reports it."""

    document = _Media()

    def __init__(self, dest, failures=0, on_download=None):
        self._dest = dest
        self.chat = SimpleNamespace(id=-1005)
        self.id = 17318
        self._failures = failures
        self._on_download = on_download
        self.attempts = 0

    async def download(self, file_name=None, progress=None):
        self.attempts += 1
        if self._failures >= self.attempts:
            raise _Flood()
        if progress is not None:
            await progress(512, 1024)
        if self._on_download is not None:
            self._on_download()
        Path(self._dest).write_bytes(b"x" * 1024)
        return self._dest


class _Flood(Exception):
    """Stands in for ``FloodWait``, which the module is loaded with."""


async def _check_running_tasks(listener):
    return False, None


async def _send_status_message(message):
    return None


def _message_media(message):
    """Stands in for the shared chain; the fixture's message has a document."""
    return message.document


def _module(name, package=False, **attrs):
    mod = ModuleType(name)
    if package:
        mod.__path__ = []
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _stub_modules():
    """The slice of the bot package ``telegram_download`` imports."""
    modules = {
        "bot": _module(
            "bot", package=True, LOGGER=_Logger(), task_dict={}, task_dict_lock=_Lock()
        ),
        "bot.core": _module("bot.core", package=True),
        "bot.core.telegram_manager": _module(
            "bot.core.telegram_manager",
            TgClient=SimpleNamespace(bot=None),
            get_user_client=lambda *args: None,
            user_session=lambda: None,
        ),
        "bot.helper.util.task_manager": _module(
            "bot.helper.util.task_manager",
            check_running_tasks=_check_running_tasks,
            task_size_refusal=lambda listener, size=None: None,
        ),
        "bot.helper.telegram.message_utils": _module(
            "bot.helper.telegram.message_utils",
            send_status_message=_send_status_message,
            message_media=_message_media,
        ),
        "bot.helper.telegram.flood": _module(
            "bot.helper.telegram.flood", flood_seconds=lambda f: 0
        ),
        "bot.helper.progress.queue_status": _module(
            "bot.helper.progress.queue_status",
            QueueStatus=lambda *args, **kwargs: object(),
        ),
        "bot.helper.progress.telegram_status": _module(
            "bot.helper.progress.telegram_status",
            TelegramStatus=lambda *args, **kwargs: object(),
        ),
        "bot.helper.upload": _module("bot.helper.upload", package=True),
        "bot.helper.upload.telegram_uploader": _module(
            "bot.helper.upload.telegram_uploader",
            TelegramUploader=_RecordingUploader,
        ),
    }
    for name in (
        "bot.helper",
        "bot.helper.util",
        "bot.helper.telegram",
        "bot.helper.progress",
        "bot.helper.download",
    ):
        modules[name] = _module(name, package=True)
    return modules


def _load(monkeypatch, name, where="download"):
    """Load one real module under the stubbed package tree."""
    path = _ROOT / "bot" / "helper" / where / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"bot.helper.{where}.{name}", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def telegram_dl(monkeypatch, tmp_path):
    """Load ``telegram_download.py`` with the bot package stubbed to what it uses."""
    _RecordingUploader.built = []

    for name, mod in _stub_modules().items():
        monkeypatch.setitem(sys.modules, name, mod)

    _load(monkeypatch, "stream_uploader", where="upload")
    module = _load(monkeypatch, "telegram_download")
    monkeypatch.setattr(module, "FloodWait", _Flood)
    monkeypatch.setattr(module, "FloodPremiumWait", _Flood)

    async def run(listener, message):
        await module.TelegramDownloadHelper(listener).add_download(
            message, f"{tmp_path}/", "bot"
        )

    return SimpleNamespace(
        module=module,
        path=str(tmp_path),
        run=run,
        uploads=_RecordingUploader,
        message=lambda **kwargs: _Message(f"{tmp_path}/movie.mkv", **kwargs),
    )


async def test_a_streamed_download_is_sent_as_it_lands(telegram_dl):
    listener = _Listener(stream_upload=True)

    await telegram_dl.run(listener, telegram_dl.message())

    uploader = telegram_dl.uploads.built[-1]
    assert uploader.sent == [f"{telegram_dl.path}/movie.mkv"]
    assert uploader.path == telegram_dl.path
    assert uploader.finalized == 1
    assert listener.completed is False
    assert not listener.error


async def test_a_download_without_the_flag_uploads_at_the_end(telegram_dl):
    listener = _Listener(stream_upload=False)

    await telegram_dl.run(listener, telegram_dl.message())

    assert telegram_dl.uploads.built == []
    assert listener.completed is True
    assert not listener.error


async def test_a_flood_wait_retry_builds_one_uploader(telegram_dl):
    """The retry runs the download again, and it must not announce the task twice."""
    listener = _Listener(stream_upload=True)
    message = telegram_dl.message(failures=1)

    await telegram_dl.run(listener, message)

    assert message.attempts == 2
    assert len(telegram_dl.uploads.built) == 1
    uploader = telegram_dl.uploads.built[-1]
    assert uploader.sent == [f"{telegram_dl.path}/movie.mkv"]
    assert uploader.finalized == 1


async def test_a_streamed_file_stays_deduped(telegram_dl):
    """A successful download holds its id so the same content is not re-sent.

    Dropping the id after a streamed download is what let a duplicate -- the
    same file re-posted at another message id -- be fetched and sent again.
    """
    listener = _Listener(stream_upload=True)

    await telegram_dl.run(listener, telegram_dl.message())

    assert telegram_dl.module.GLOBAL_GID == {"uid1"}


async def test_a_duplicate_is_resent_with_copy_message(telegram_dl):
    await telegram_dl.run(_Listener(stream_upload=True), telegram_dl.message())
    listener = _Listener(stream_upload=False)
    await telegram_dl.run(listener, telegram_dl.message())
    assert telegram_dl.uploads.built[-1].copied == [
        (listener.client, -1005, 17318)
    ]
    assert listener.error == ""
    assert listener.completed is False


async def test_a_cancelled_download_is_not_sent(telegram_dl):
    listener = _Listener(stream_upload=True)
    message = telegram_dl.message(
        on_download=lambda: setattr(listener, "is_cancelled", True)
    )

    await telegram_dl.run(listener, message)

    assert telegram_dl.uploads.built == []
    assert listener.completed is False
    assert not listener.error


async def test_an_oversized_file_is_refused_before_download(telegram_dl, monkeypatch):
    refusal = "Task is 125.00GB, over the per-task limit of 125.00GB."
    listener = _Listener(stream_upload=False)
    message = telegram_dl.message()
    monkeypatch.setattr(
        telegram_dl.module,
        "task_size_refusal",
        lambda target, size=None: refusal,
    )

    await telegram_dl.run(listener, message)

    assert listener.error == refusal
    assert message.attempts == 0
    assert listener.completed is False
