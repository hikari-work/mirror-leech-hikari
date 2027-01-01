"""A failed copy-record save must not kill the completion summary.

The record is what a later /copy replays, and with 8,000+ files its INSERT can
die: PostgreSQL caps one statement at 65,535 bind parameters, and an 8,609-file
task carried 68,872. Before the guard that exception travelled out of
``on_upload_complete`` -- no summary, no ``rm_active_task`` /
``rm_uploaded_files`` cleanup, and the task sat at 100% until cancelled.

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


class _Logger:
    def __init__(self):
        self.errors = []

    def error(self, msg):
        self.errors.append(msg)

    def info(self, msg):
        pass

    warning = info
    debug = info


@pytest.fixture
def task_listener(monkeypatch):
    """Load ``listeners/task_listener.py`` with the ``bot`` package stubbed."""
    for name in (
        "bot",
        "bot.core",
        "bot.core.config_manager",
        "bot.core.torrent_manager",
        "bot.helper",
        "bot.helper.listeners",
        "bot.helper.progress",
        "bot.helper.storage",
        "bot.helper.task",
        "bot.helper.telegram",
        "bot.helper.upload",
        "bot.helper.util",
    ):
        package = types.ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)

    logger = _Logger()
    bot = sys.modules["bot"]
    bot.LOGGER = logger
    bot.DOWNLOAD_DIR = "/tmp/"
    bot.intervals = {"status": {}}
    bot.non_queued_dl = []
    bot.non_queued_up = []
    bot.queue_dict_lock = asyncio.Lock()
    bot.queued_dl = {}
    bot.queued_up = {}
    bot.same_directory_lock = asyncio.Lock()
    bot.task_dict = {}
    bot.task_dict_lock = asyncio.Lock()
    bot.upload_chat_of = {}

    def stub(dotted, **attrs):
        module = types.ModuleType(dotted)
        for key, value in attrs.items():
            setattr(module, key, value)
        monkeypatch.setitem(sys.modules, dotted, module)
        return module

    class _Database:
        def __init__(self):
            self.rm_active_task_calls = 0
            self.rm_uploaded_files_calls = 0
            self.uploaded_files = []

        async def save_copy_record(self, *args):
            pass

        async def get_uploaded_files(self, mid):
            return self.uploaded_files

        async def rm_active_task(self, mid):
            self.rm_active_task_calls += 1

        async def rm_uploaded_files(self, mid):
            self.rm_uploaded_files_calls += 1

    async def _noop(*args, **kwargs):
        pass

    stub(
        "bot.core.config_manager",
        Config=types.SimpleNamespace(
            DATABASE_URL="postgresql://test", INCOMPLETE_TASK_NOTIFIER=False
        ),
    )
    stub("bot.core.torrent_manager", TorrentManager=types.SimpleNamespace(aria2=None))
    stub("bot.helper.progress.ftp_status", FTPUploadStatus=None)
    stub("bot.helper.progress.queue_status", QueueStatus=None)
    stub("bot.helper.progress.s3_status", S3UploadStatus=None)
    stub("bot.helper.progress.telegram_status", TelegramStatus=None)
    database = _Database()
    stub("bot.helper.storage.db_handler", database=database)
    stub("bot.helper.task.config", TaskConfig=type("TaskConfig", (), {}))
    stub(
        "bot.helper.telegram.message_utils",
        chat_of=lambda message: types.SimpleNamespace(id=1),
        delete_message=_noop,
        delete_status=_noop,
        file_list_chunks=lambda head, entries: [
            head
            + "".join(
                f"{i}. {name} {link}\n" for i, (link, name) in enumerate(entries, 1)
            )
        ],
        rich_file_chunks=lambda head, files: [head],
        send_message=_noop,
        update_status_message=_noop,
    )
    stub("bot.helper.upload.ftp_uploader", FTPUploader=None)
    stub("bot.helper.upload.s3_uploader", S3Uploader=None)
    stub("bot.helper.upload.telegram_uploader", TelegramUploader=None)
    stub(
        "bot.helper.util.files_utils",
        clean_download=_noop,
        clean_target=_noop,
        create_recursive_symlink=_noop,
        get_path_size=_noop,
        join_files=_noop,
        move_and_merge=_noop,
        remove_excluded_files=_noop,
        remove_non_included_files=_noop,
        sweep_unless_stopping=_noop,
    )
    stub(
        "bot.helper.util.status_utils",
        get_readable_file_size=lambda size: "1 B",
        get_readable_time=lambda seconds: "1m5s",
    )
    stub(
        "bot.helper.util.task_manager",
        check_running_tasks=_noop,
        start_from_queued=_noop,
        task_size_refusal=lambda listener, size=None: None,
    )
    stub("bot.helper.util.update_watch", schedule_restart_if_idle=lambda: None)

    spec = importlib.util.spec_from_file_location(
        "bot.helper.listeners.task_listener",
        _ROOT / "bot" / "helper" / "listeners" / "task_listener.py",
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "bot.helper.listeners.task_listener", module)
    spec.loader.exec_module(module)
    return module


async def test_failed_copy_record_save_still_delivers_summary(
    task_listener, monkeypatch
):
    sent = []

    async def fake_send(message, chunk):
        sent.append(chunk)

    monkeypatch.setattr(task_listener, "send_message", fake_send)

    async def boom(*args, **kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(task_listener.database, "save_copy_record", boom)

    class _Listener(task_listener.TaskListener):
        def _batch(self):
            return None

    listener = _Listener()
    listener.message = types.SimpleNamespace(id=42, link="https://t.me/c/1/2")
    listener.is_super_chat = False
    listener.copy_units = [{"mode": "single"}]
    listener.user_id = 1
    listener.name = "big task"
    listener.size = 0
    listener.stream_notices = []
    listener.tag = ""
    listener.mid = 42
    listener.start_time = 0
    listener.seed = False
    listener.dir = ""
    listener.up_dir = ""
    task_listener.task_dict[42] = object()

    await listener.on_upload_complete(None, {}, 8000, 0)

    assert len(sent) == 1
    assert "big task" in sent[0]
    assert "<b>Duration:</b> 1m5s" in sent[0]
    assert task_listener.database.rm_active_task_calls == 1
    assert task_listener.database.rm_uploaded_files_calls == 1
    assert any("save copy record" in msg for msg in task_listener.LOGGER.errors)


def _error_listener(task_listener, monkeypatch, sent):
    async def fake_send(message, chunk):
        sent.append(chunk)

    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(task_listener, "send_message", fake_send)
    monkeypatch.setattr(task_listener, "sleep", noop)

    class _Listener(task_listener.TaskListener):
        def _batch(self):
            return None

        async def clean(self):
            pass

    listener = _Listener()
    listener.message = types.SimpleNamespace(id=42, link="https://t.me/c/1/2")
    listener.is_super_chat = False
    listener.user_id = 1
    listener.tag = ""
    listener.mid = 42
    listener.dir = ""
    listener.up_dir = ""
    listener.thumb = ""
    listener.stream_notices = []
    listener.name = "task"
    listener.size = 0
    return listener


async def test_a_cancelled_upload_lists_what_already_reached_telegram(
    task_listener, monkeypatch
):
    sent = []
    listener = _error_listener(task_listener, monkeypatch, sent)
    task_listener.database.uploaded_files = [
        {"relpath": "t/a.mkv", "link": "https://t.me/c/1/2", "label": "a.mkv"},
        {"relpath": "t/b.mkv", "link": "", "label": "b.mkv"},
    ]

    await listener.on_upload_error("your upload has been stopped!", cancelled=True)

    assert len(sent) == 2
    assert "your upload has been stopped!" in sent[0]
    assert "Already uploaded to Telegram" in sent[1]
    assert "a.mkv" in sent[1]
    assert "b.mkv" in sent[1]
    assert "https://t.me/c/1/2" in sent[1]
    assert task_listener.database.rm_uploaded_files_calls == 1


async def test_an_ordinary_upload_error_sends_no_uploaded_list(
    task_listener, monkeypatch
):
    sent = []
    listener = _error_listener(task_listener, monkeypatch, sent)
    task_listener.database.uploaded_files = [
        {"relpath": "t/a.mkv", "link": "https://t.me/c/1/2", "label": "a.mkv"},
    ]

    await listener.on_upload_error("upload failed")

    assert len(sent) == 1
    assert "Already uploaded to Telegram" not in sent[0]
    assert task_listener.database.rm_uploaded_files_calls == 1


async def test_a_listing_failure_does_not_block_cancelled_teardown(
    task_listener, monkeypatch
):
    sent = []
    listener = _error_listener(task_listener, monkeypatch, sent)

    async def boom(mid):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(task_listener.database, "get_uploaded_files", boom)

    await listener.on_upload_error("your upload has been stopped!", cancelled=True)

    assert len(sent) == 1
    assert task_listener.database.rm_uploaded_files_calls == 1
    assert any(
        "Unable to list uploaded files" in msg
        for msg in task_listener.LOGGER.errors
    )
