from asyncio import gather, sleep
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from time import monotonic
from typing import Any

from aiofiles.os import listdir, remove
from aiofiles.os import path as aiopath

from ... import (
    DOWNLOAD_DIR,
    LOGGER,
    intervals,
    non_queued_dl,
    non_queued_up,
    queue_dict_lock,
    queued_dl,
    queued_up,
    same_directory_lock,
    task_dict,
    task_dict_lock,
    upload_chat_of,
)
from ...core.config_manager import Config
from ...core.torrent_manager import TorrentManager
from ..progress.ftp_status import FTPUploadStatus
from ..progress.queue_status import QueueStatus
from ..progress.s3_status import S3UploadStatus
from ..progress.telegram_status import TelegramStatus
from ..storage.db_handler import database
from ..task.config import TaskConfig
from ..telegram.message_utils import (
    chat_of,
    delete_message,
    delete_status,
    rich_file_chunks,
    send_message,
    update_status_message,
)
from ..upload.ftp_uploader import FTPUploader
from ..upload.s3_uploader import S3Uploader
from ..upload.telegram_uploader import TelegramUploader
from ..util.files_utils import (
    clean_download,
    clean_target,
    create_recursive_symlink,
    get_path_size,
    join_files,
    move_and_merge,
    remove_excluded_files,
    remove_non_included_files,
    sweep_unless_stopping,
)
from ..util.status_utils import get_readable_file_size, get_readable_time
from ..util.task_manager import check_running_tasks, start_from_queued
from ..util.update_watch import schedule_restart_if_idle

NO_FILES_ERROR = (
    "No files to upload. In case you have filled EXCLUDED/INCLUDED EXTENSIONS, "
    "then check if all files have those extensions or not."
)

SAME_DIR_WAIT_TIMEOUT = 900
"""Seconds a same-dir task waits for its siblings to register.

Only the legacy ``-i`` chain can make a task wait here: it registers one task
every few seconds, so a task may finish downloading before its siblings exist.
If the chain dies mid-way (a failed ``send_message``, a FloodWait long enough to
be killed) the declared total never arrives, and without this ceiling the task
would wait forever and every sibling behind it would strand its files on disk.
"""


@dataclass(frozen=True)
class _Stage:
    """One post-processing step applied to a finished download.

    The seven steps look alike but each refreshes a different subset of the
    listener state afterwards, so the differences live here as data rather
    than as seven near-identical blocks.
    """

    guard: tuple[str, ...]
    """Listener attributes; the step runs when any of them is truthy."""

    step: str
    """Name of the coroutine on the listener that does the work."""

    pass_gid: bool = True
    set_name: bool = True
    refresh_size: bool = True
    do_clear: bool = True

    stat_before_cancel: bool = False
    """Refresh ``is_file`` before the cancel check instead of after it."""

    log: str = ""
    """Logged with the path before the step runs; empty means no log line."""

    refilter: bool = False
    """Re-apply the extension filter once the step is done."""


_STAGES = (
    _Stage(("extract",), "proceed_extract", refilter=True),
    _Stage(("ffmpeg_cmds",), "proceed_ffmpeg"),
    _Stage(
        ("name_sub",),
        "substitute",
        pass_gid=False,
        refresh_size=False,
        do_clear=False,
        log="Start Name Substitution",
    ),
    _Stage(("screen_shots",), "generate_screenshots", pass_gid=False, do_clear=False),
    _Stage(("convert_audio", "convert_video"), "convert_media"),
    _Stage(("sample_video",), "generate_sample_video"),
    _Stage(
        ("compress",),
        "proceed_compress",
        set_name=False,
        refresh_size=False,
        stat_before_cancel=True,
    ),
)


class TaskListener(TaskConfig):
    def __init__(self):
        super().__init__()

    async def clean(self):
        try:
            if st := intervals["status"]:
                for intvl in list(st.values()):
                    intvl.cancel()
            intervals["status"].clear()
            await gather(TorrentManager.aria2.purgeDownloadResult(), delete_status())
        except Exception:
            pass

    def clear(self):
        self.subname = ""
        self.subsize = 0
        self.files_to_proceed = []
        self.proceed_count = 0
        self.progress = True

    async def remove_from_same_dir(self):
        stale = ""
        async with task_dict_lock:
            group = self.same_dir.get(self.folder_name) if self.folder_name else None
            if group and self.mid in group["tasks"]:
                group["tasks"].remove(self.mid)
                group["total"] -= 1
                if group["total"] <= 0 and not group["tasks"]:
                    # nobody left to upload what earlier siblings staged
                    stale = group.get("stage", "")
        if stale:
            await clean_download(stale)

    async def on_download_start(self):
        if (
            self.is_super_chat
            and Config.INCOMPLETE_TASK_NOTIFIER
            and Config.DATABASE_URL
            # bulk children all share the anchor's link, so one row per task
            # would collide on insert and be wiped by the first task to finish
            and not self.bulk_child
        ):
            await database.add_incomplete_task(
                chat_of(self.message).id, self.message.link, self.tag
            )

    async def on_download_complete(self):
        # Before anything else, and before the sleep below rather than after it.
        # This method is not re-entrant -- the split, extract and join below all
        # rewrite files in place -- so the moment it starts, the task has left
        # the stage a restart could put it back into. Recording that first means
        # a bot that dies mid-post-processing reports the task as unfinished
        # instead of running the pipeline over half-processed files.
        await database.set_active_task_state(self.mid, "post")
        await sleep(2)
        if self.is_cancelled:
            # give the slot back, or the last sibling waits for a total that
            # will never arrive
            await self.remove_from_same_dir()
            return

        multi_links = await self._await_same_dir_merge()
        if multi_links is None:
            return

        gid = ""
        async with task_dict_lock:
            bail = self.is_cancelled or self.mid not in task_dict
            if not bail:
                download = task_dict[self.mid]
                self.name = download.name()
                gid = download.gid()
        if bail:
            # already out of the same-dir group by now; close the batch slot so
            # the anchor does not sit at "x/y" forever
            await self.register_batch_failure("Cancelled")
            return
        LOGGER.info(f"Download completed: {self.name}")

        if multi_links:
            await self._finish_merged_task()
            return
        # a task that merged into a sibling, or shares a folder with one,
        # stops seeding — same three outcomes as the old nested branches
        if not (self.is_torrent or self.is_qbit) or self.same_dir:
            self.seed = False

        dl_path = await self._resolve_download_path()
        if dl_path is None:
            return
        up_dir, up_path = await self._prepare_upload_dir(dl_path)

        await self._filter_extensions(self.up_dir or self.dir)
        if not await aiopath.exists(up_path):
            await self.on_upload_error(NO_FILES_ERROR)
            return

        await self._release_download_slot()
        if self.join and not self.is_file:
            await join_files(up_path)

        up_path, cancelled = await self._run_post_processing(up_path, up_dir, gid)
        if cancelled:
            return

        self.subproc = None
        await self._start_upload(up_dir, gid)

    async def _await_same_dir_merge(self):
        """Hand this task's files to its same-dir group, or adopt the whole group.

        Every member moves its folder into one staging directory owned by the
        group -- never into a sibling's download directory. A sibling can fail,
        be cancelled or have ``clean_download`` run over it at any moment, so
        picking one as the merge target is what used to lose files; the staging
        directory belongs to no task and cannot be swept away underneath us.

        Returns True when the files were handed over and this task is done,
        False when it carries on and uploads (its own folder, or the whole
        staging directory when it is the last member), and None when it was
        dropped from the group while waiting -- the caller must then return.
        """
        group = self.same_dir.get(self.folder_name) if self.folder_name else None
        if not group or self.mid not in group["tasks"]:
            return False

        deadline = monotonic() + SAME_DIR_WAIT_TIMEOUT
        while True:
            async with task_dict_lock:
                group = self.same_dir.get(self.folder_name)
                if not group or self.mid not in group["tasks"]:
                    return None
                stage = group.setdefault(
                    "stage", f"{DOWNLOAD_DIR}sd{min(group['tasks'])}"
                )
                # wait only while siblings are still expected to register
                ready = group["total"] <= 1 or len(group["tasks"]) > 1
                if not ready and monotonic() >= deadline:
                    LOGGER.warning(
                        f"Same dir group {self.folder_name} waited "
                        f"{SAME_DIR_WAIT_TIMEOUT}s for {group['total'] - 1} sibling(s) "
                        "that never registered; finishing with what arrived."
                    )
                    group["total"] = len(group["tasks"])
                    ready = True
                if ready:
                    last = group["total"] <= 1
                    group["tasks"].discard(self.mid)
                    group["total"] -= 1
                    break
            # locks released before sleeping so siblings can make progress
            await sleep(1)

        spath = f"{self.dir}{self.folder_name}"
        dpath = f"{stage}{self.folder_name}"
        # the lock serialises the moves; asyncio locks are FIFO and nothing is
        # awaited between the decision above and acquiring it, so merges run in
        # decision order -- the last member therefore queues behind every
        # earlier merge and cannot start uploading a half filled staging dir
        async with same_directory_lock:
            if last:
                if not await aiopath.exists(dpath):
                    # sole member of the group, nothing was staged for us
                    return False
                LOGGER.info(
                    f"Collecting staged files of {self.folder_name} into {self.mid}"
                )
            try:
                await move_and_merge(spath, dpath, self.mid)
            except Exception as e:
                LOGGER.error(f"Same dir merge failed for {self.mid}: {e}")
                # upload what we have rather than leave it stranded on disk
                return False
        if not last:
            LOGGER.info(f"Moved files of {self.mid} to {dpath}")
            return True

        own_dir, self.dir = self.dir, stage
        await clean_download(own_dir)
        return False

    async def _finish_merged_task(self):
        """Report a task that handed its files to its same-dir group, then stop."""
        self.seed = False
        await self.on_upload_error(
            f"{self.name} Downloaded!\n\nWaiting for other tasks to finish...",
            silent=True,
        )
        batch = self._batch()
        if not batch:
            return
        if self.message != batch["anchor"]:
            await delete_message(self.message)
        await self.record_batch_done()

    async def _resolve_download_path(self):
        """Settle ``self.name`` on what actually landed on disk, then stat it.

        Returns the download path, or None if the directory could not be read
        and the caller must return.
        """
        if self.folder_name:
            self.name = self.folder_name.strip("/").split("/", 1)[0]

        if not await aiopath.exists(f"{self.dir}/{self.name}"):
            try:
                files = await listdir(self.dir)
                self.name = files[-1]
                if self.name == "yt-dlp-thumb":
                    self.name = files[0]
            except Exception as e:
                await self.on_upload_error(str(e))
                return None

        dl_path = f"{self.dir}/{self.name}"
        self.size = await get_path_size(dl_path)
        self.is_file = await aiopath.isfile(dl_path)
        return dl_path

    async def _prepare_upload_dir(self, dl_path):
        """Pick the directory the upload reads from.

        A seeding task uploads through a symlink tree so the torrent's own
        files stay where the client left them.
        """
        if not self.seed:
            return self.dir, dl_path
        up_dir = self.up_dir = f"{self.dir}10000"
        up_path = f"{up_dir}/{self.name}"
        await create_recursive_symlink(self.dir, up_dir)
        LOGGER.info(f"Shortcut created: {dl_path} -> {up_path}")
        return up_dir, up_path

    async def _filter_extensions(self, directory):
        """Drop files the user excluded, or everything they did not include."""
        if not self.included_extensions:
            await remove_excluded_files(directory, self.excluded_extensions)
        else:
            await remove_non_included_files(directory, self.included_extensions)

    async def _release_download_slot(self):
        """Give the download slot back to the queue unless QUEUE_ALL holds it."""
        if Config.QUEUE_ALL:
            return
        async with queue_dict_lock:
            if self.mid in non_queued_dl:
                non_queued_dl.remove(self.mid)
        await start_from_queued()

    async def _run_stage(self, stage, up_path, up_dir, gid):
        """Run one post-processing stage.

        Returns ``(up_path, cancelled)``; when cancelled is True the caller
        must return without touching the rest of the pipeline.
        """
        if stage.log:
            LOGGER.info(f"{stage.log} {up_path}")

        step = getattr(self, stage.step)
        up_path = await (step(up_path, gid) if stage.pass_gid else step(up_path))

        if stage.stat_before_cancel:
            self.is_file = await aiopath.isfile(up_path)
        if self.is_cancelled:
            return up_path, True
        if not stage.stat_before_cancel:
            self.is_file = await aiopath.isfile(up_path)

        if stage.set_name:
            self.name = up_path.replace(f"{up_dir}/", "").split("/", 1)[0]
        if stage.refresh_size:
            self.size = await get_path_size(up_dir)
        if stage.do_clear:
            self.clear()
        if stage.refilter:
            await self._filter_extensions(up_dir)
        return up_path, False

    async def _run_post_processing(self, up_path, up_dir, gid):
        """Run every enabled stage, then split what is left.

        Returns ``(up_path, cancelled)`` like :meth:`_run_stage`.
        """
        for stage in _STAGES:
            if not any(getattr(self, attr) for attr in stage.guard):
                continue
            up_path, cancelled = await self._run_stage(stage, up_path, up_dir, gid)
            if cancelled:
                return up_path, True

        self.name = up_path.replace(f"{up_dir}/", "").split("/", 1)[0]
        self.size = await get_path_size(up_dir)

        if not self.compress and _DESTINATIONS[self.destination].splits:
            await self.proceed_split(up_path, gid)
            if self.is_cancelled:
                return up_path, True
            self.clear()
        return up_path, False

    async def _start_upload(self, up_dir, gid):
        """Queue the upload if needed, then hand the files to their destination."""
        # The bytes are final by now: everything the download funnel does is
        # done, so a restart from here must go straight to the upload and must
        # not be sent back through ``on_download_complete``, which would split
        # and extract files that have already been split and extracted.
        await database.set_active_task_up(self.mid, up_dir)
        add_to_queue, event = await check_running_tasks(self, "up")
        await start_from_queued()
        if add_to_queue:
            LOGGER.info(f"Added to Queue/Upload: {self.name}")
            async with task_dict_lock:
                task_dict[self.mid] = QueueStatus(self, gid, "Up")
            await event.wait()
            if self.is_cancelled:
                return
            LOGGER.info(f"Start from Queued/Upload: {self.name}")

        self.size = await get_path_size(up_dir)

        LOGGER.info(f"Leech Name: {self.name}")
        spec = _DESTINATIONS[self.destination]
        uploader = spec.uploader(self, up_dir)
        async with task_dict_lock:
            task_dict[self.mid] = spec.status(self, uploader, gid)
        await gather(
            update_status_message(chat_of(self.message).id),
            uploader.upload(),
        )
        del uploader

    async def _resume_upload(self, up_dir):
        """Pick up a task recovery found mid-upload, and send what is left.

        The download and every post-processing stage are already done -- the
        files sit final in ``up_dir`` -- so this re-enters at ``_start_upload``'s
        tail: settle the name and size, then hand the directory to the uploader,
        whose checkpoint walk skips the files a previous run already sent.
        """
        self.dir = up_dir
        self.name = self.folder_name.strip("/").split("/", 1)[0] if self.folder_name else ""
        if not self.name or not await aiopath.exists(f"{up_dir}/{self.name}"):
            try:
                files = await listdir(up_dir)
                self.name = files[-1]
                if self.name == "yt-dlp-thumb":
                    self.name = files[0]
            except Exception as e:
                await self.on_upload_error(str(e))
                return
        self.size = await get_path_size(up_dir)
        LOGGER.info(f"Resumed upload {self.mid}: {self.name}")
        spec = _DESTINATIONS[self.destination]
        uploader = spec.uploader(self, up_dir)
        async with task_dict_lock:
            task_dict[self.mid] = spec.status(self, uploader, "")
        await gather(
            update_status_message(chat_of(self.message).id),
            uploader.upload(),
        )
        del uploader

    async def on_upload_complete(self, link, files, folders, mime_type):
        # A streamed task never reaches ``_start_upload``, so nothing else gives
        # its download slot back. Every other task has already lost the slot by
        # the time it gets here -- ``_release_download_slot`` on the way in, or
        # ``check_running_tasks`` when ``QUEUE_ALL`` is what holds it -- which
        # makes this a no-op for them. Either way the invariant is the same:
        # once this method has run, the mid holds no download slot.
        released = False
        async with queue_dict_lock:
            if self.mid in non_queued_dl:
                non_queued_dl.discard(self.mid)
                released = True
        if released:
            await start_from_queued()

        if (
            self.is_super_chat
            and Config.INCOMPLETE_TASK_NOTIFIER
            and Config.DATABASE_URL
        ):
            await database.rm_complete_task(self.message.link)

        # The record is what a later /copy replays; without it the only way
        # to put this task's files anywhere else is to download them again.
        # A failed save must not take the summary with it: an 8,609-file task
        # died here when its INSERTs exceeded PostgreSQL's 65,535 bind
        # parameter cap, leaving the task at 100% with no report at all.
        if Config.DATABASE_URL and self.copy_units:
            try:
                # Chat.id is optional only for the partial updates pyrogram builds;
                # a command message the bot is handling came from a real chat.
                await database.save_copy_record(
                    chat_of(self.message).id,  # pyrefly: ignore[bad-argument-type]
                    self.mid,
                    self.user_id,
                    self.name,
                    self.copy_units,
                )
            except Exception as e:
                LOGGER.error(f"Could not save copy record for {self.name}: {e}")

        LOGGER.info(f"Task Done: {self.name}")

        batch = self._batch()
        if batch:
            if self.message != batch["anchor"]:
                await delete_message(self.message)
            await self.record_batch_result(
                {
                    "name": self.name,
                    "size": self.size,
                    "folders": folders,
                    "corrupted": mime_type,
                    "files": files,
                    "link": link,
                    "mime_type": "",
                    # each child of a bulk has a mid of its own, and the
                    # summary is the only place they are all listed
                    "mid": self.mid,
                    # the summary is also where a child says what streaming
                    # cost it, since it has no message of its own
                    "notices": self.stream_notices,
                }
            )
        else:
            msg = f"<b>Name:</b> <code>{escape(self.name)}</code>\n\n<b>Size:</b> {get_readable_file_size(self.size)}"
            msg += f"\n<b>Total Files:</b> {folders}"
            if mime_type != 0:
                msg += f"\n<b>Corrupted Files:</b> {mime_type}"
            duration = get_readable_time(monotonic() - self.start_time) or "0s"
            msg += f"\n<b>Duration:</b> {duration}"
            msg += f"\n<b>Task ID:</b> <code>{self.mid}</code>"
            for notice in self.stream_notices:
                msg += f"\n{notice}"
            msg += f"\n<b>cc:</b> {self.tag}\n\n"
            for index, chunk in enumerate(rich_file_chunks(msg, files)):
                if index:
                    await sleep(1)
                await send_message(self.message, chunk)

        # The completion message is out, which is what a resumed task would have
        # been resuming for. Dropped here rather than at the top of the method
        # so a bot that dies while sending it comes back to a task that is
        # still on the books -- and, with the uploaded-file record, one that
        # knows which files it may not send a second time.
        await database.rm_active_task(self.mid)
        await database.rm_uploaded_files(self.mid)

        if self.seed:
            await sweep_unless_stopping(clean_target, self.up_dir)
            async with queue_dict_lock:
                if self.mid in non_queued_up:
                    non_queued_up.remove(self.mid)
                upload_chat_of.pop(self.mid, None)
            await start_from_queued()
            return
        await sweep_unless_stopping(clean_download, self.dir)
        async with task_dict_lock:
            if self.mid in task_dict:
                del task_dict[self.mid]
            count = len(task_dict)
        if count == 0:
            await self.clean()
        else:
            await update_status_message(chat_of(self.message).id)

        async with queue_dict_lock:
            if self.mid in non_queued_up:
                non_queued_up.remove(self.mid)
            upload_chat_of.pop(self.mid, None)

        await start_from_queued()
        # This task is off the books; if it was the last one and an update is
        # waiting, ``start_from_queued`` had nothing to start and the bot may
        # now restart. The periodic watcher would find out within a minute;
        # this makes it the same moment the user sees the task finish.
        schedule_restart_if_idle()

    async def on_download_error(self, error, button=None):
        async with task_dict_lock:
            if self.mid in task_dict:
                del task_dict[self.mid]
            count = len(task_dict)
        await self.remove_from_same_dir()
        if magnet_id := getattr(self, "_alldebrid_magnet_id", 0) or 0:
            try:
                from ..download.alldebrid_resolver import (
                    delete_magnet,
                )

                await delete_magnet(magnet_id)
            except Exception:
                pass
            self._alldebrid_magnet_id = 0

        torbox_torrent_id = getattr(self, "_torbox_torrent_id", 0) or 0
        torbox_web_id = getattr(self, "_torbox_web_id", 0) or 0

        if torbox_torrent_id or torbox_web_id:
            try:
                from ..download.torbox_resolver import (
                    delete_torrent,
                    delete_web_download,
                )

                if torbox_torrent_id:
                    await delete_torrent(torbox_torrent_id)

                if torbox_web_id:
                    await delete_web_download(torbox_web_id)

            except Exception:
                pass

        self._torbox_torrent_id = 0
        self._torbox_web_id = 0
        if self._batch():
            # a bulk of dead links would answer with one message per link;
            # the anchor carries the failures instead
            await self.register_batch_failure(error)
        else:
            await send_message(
                self.message, f"{self.tag} Download: {escape(str(error))}", button
            )

        await self._teardown_after_error(count)

    async def _teardown_after_error(self, count):
        """Give the task's slots back and wipe what it left on disk.

        Reached from both error paths: a download that never finished and an
        upload that failed have the same debt to settle -- the status message,
        the incomplete-task record, the four queue registries, and the task's
        own directories. *count* is how many tasks were left in ``task_dict``
        after this one was removed, which decides whether the status message is
        torn down or merely refreshed.
        """
        # Nothing here is worth coming back to -- the task failed, and the
        # ``clean_download`` below is about to remove what it left on disk.
        # Dropped first, so a restart cannot adopt a directory this method is in
        # the middle of deleting.
        await database.rm_active_task(self.mid)
        await database.rm_uploaded_files(self.mid)

        if count == 0:
            await self.clean()
        else:
            await update_status_message(chat_of(self.message).id)

        if (
            self.is_super_chat
            and Config.INCOMPLETE_TASK_NOTIFIER
            and Config.DATABASE_URL
        ):
            await database.rm_complete_task(self.message.link)

        async with queue_dict_lock:
            if self.mid in queued_dl:
                queued_dl[self.mid].set()
                del queued_dl[self.mid]
            if self.mid in queued_up:
                queued_up[self.mid].set()
                del queued_up[self.mid]
            if self.mid in non_queued_dl:
                non_queued_dl.remove(self.mid)
            if self.mid in non_queued_up:
                non_queued_up.remove(self.mid)
            upload_chat_of.pop(self.mid, None)

        await start_from_queued()
        await sleep(3)
        await sweep_unless_stopping(clean_download, self.dir)
        if self.up_dir:
            await sweep_unless_stopping(clean_download, self.up_dir)
        if self.thumb and await aiopath.exists(self.thumb):
            await remove(self.thumb)
        # Last, so the teardown above is not cut short by the restart it may
        # trigger when this was the final task.
        schedule_restart_if_idle()

    async def on_upload_error(self, error, silent=False):
        async with task_dict_lock:
            if self.mid in task_dict:
                del task_dict[self.mid]
            count = len(task_dict)

        if not silent:
            if self._batch():
                await self.register_batch_failure(error)
            else:
                await send_message(self.message, f"{self.tag} {escape(str(error))}")

        await self._teardown_after_error(count)


def _telegram_upload_status(listener, obj, gid) -> TelegramStatus:
    """``TelegramStatus`` in its "up" direction.

    The class serves downloads too -- ``telegram_download`` builds it without a
    status word at all -- so the direction cannot live on the class and has to
    be supplied by whoever knows this is an upload.
    """
    return TelegramStatus(listener, obj, gid, "up")


@dataclass(frozen=True)
class _Destination:
    """How the upload destinations differ.

    Three differences in one row: which object does the work, which status line
    reports it, and whether the size ceiling it uploads through makes splitting
    the files necessary at all. Kept as data rather than as branches so that
    another destination becomes a row instead of a flag threaded through the
    pipeline.
    """

    uploader: Callable[..., Any]
    status: Callable[..., Any]
    splits: bool


_DESTINATIONS: dict[str, _Destination] = {
    "tg": _Destination(TelegramUploader, _telegram_upload_status, splits=True),
    "s3": _Destination(S3Uploader, S3UploadStatus, splits=False),
    "ftp": _Destination(FTPUploader, FTPUploadStatus, splits=False),
}
