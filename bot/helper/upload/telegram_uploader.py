from __future__ import annotations

from asyncio import Task, create_task, gather, sleep
from contextlib import asynccontextmanager
from logging import getLogger
from os import path as ospath
from os import walk
from re import match as re_match
from re import sub as re_sub
from threading import Lock
from time import time
from typing import TYPE_CHECKING, Any

from aiofiles.os import (
    path as aiopath,
)
from aiofiles.os import (
    remove,
    rename,
)
from natsort import natsorted
from PIL import Image
from pyrogram.errors import BadRequest, FloodPremiumWait, FloodWait, RPCError
from pyrogram.types import InputMediaPhoto, ReplyParameters

from ... import intervals
from ...core.config_manager import Config
from ...core.telegram_manager import TgClient, user_session
from ..storage.copy_presets import as_chat_id
from ..storage.copy_records import fan_out, group_unit, record, single_unit, strike
from ..storage.db_handler import database
from ..telegram.flood import flood_seconds
from ..telegram.message_utils import chat_of, delete_message, rich_input
from ..util.bot_utils import sync_to_async
from ..util.files_utils import get_base_name, is_archive
from ..util.media_utils import (
    fit_telegram_photo,
    get_audio_thumbnail,
    get_document_type,
    get_media_info,
    get_multiple_frames_thumbnail,
    get_video_thumbnail,
)
from ..util.shutil_helper import rmtree
from .flood_pacer import FLOOD_SLACK, FloodPacer
from .media_group_batcher import GROUP_SIZE, SPLIT_NAME_RE, MediaGroupBatcher

if TYPE_CHECKING:
    from pyrogram import Client
    from pyrogram.types import (
        InputMediaAudio,
        InputMediaDocument,
        InputMediaVideo,
        Message,
    )

LOGGER = getLogger(__name__)

_HELPER_COPY_ATTEMPTS = 4

_HELPER_COPY_DELAY = 0.5


class _Attempt:
    """Mutable state of one send, shared between the sender and its wrapper.

    ``thumb`` is what the senders actually pass to telegram: they may generate
    one, so the wrapper reads it back to know what to clean up. ``key`` is the
    media bucket, which decides whether a BadRequest is worth retrying as a
    document. ``aborted`` marks a send that cancellation stopped before it
    reached telegram. ``prepared`` says the probe and thumbnail already ran
    ahead of the send, so the sender must not repeat them.
    """

    __slots__ = (
        "thumb",
        "key",
        "is_video",
        "aborted",
        "prepared",
        "duration",
        "artist",
        "title",
    )

    def __init__(self, thumb):
        self.thumb = thumb
        self.key = None
        self.is_video = False
        self.aborted = False
        self.prepared = False
        self.duration = 0
        self.artist = None
        self.title = None


class _Prepared:
    """What probing a file before its turn says: kind, duration and thumbnail.

    Produced ahead of the send so the ffprobe/ffmpeg cost of the next file runs
    while the current one is still moving bytes to telegram.
    """

    __slots__ = (
        "path",
        "size",
        "is_video",
        "is_audio",
        "is_image",
        "thumb",
        "duration",
        "artist",
        "title",
    )

    def __init__(self, path, size):
        self.path = path
        self.size = size
        self.is_video = False
        self.is_audio = False
        self.is_image = False
        self.thumb = None
        self.duration = 0
        self.artist = None
        self.title = None


class _Job:
    """One file's send: where it goes, through which client, and what came out.

    Carrying this on an object instead of on the uploader is what lets two
    files be in flight at once -- one uploaded by the helper bot into staging,
    the next uploaded straight to the destination by the main bot.
    """

    __slots__ = (
        "file_",
        "o_path",
        "up_path",
        "cap_mono",
        "prepared",
        "client",
        "uses_helper",
        "anchor",
        "reply_args",
        "progress",
        "sent",
        "attempt",
    )

    def __init__(self, file_, o_path, up_path, cap_mono):
        self.file_ = file_
        self.o_path = o_path
        self.up_path = up_path
        self.cap_mono = cap_mono
        self.prepared = None
        self.client = None
        self.uses_helper = False
        self.anchor = None
        self.reply_args = {}
        self.progress = None
        self.sent = None
        self.attempt = None


class TelegramUploader:
    def __init__(self, listener, path):
        self._last_uploaded = 0
        self._processed_bytes = 0
        self._listener = listener
        self._path = path
        self._start_time = time()
        self._speed = 0.0
        self._speed_time = self._start_time
        self._speed_bytes = 0
        self._total_files = 0
        self._thumb = self._listener.thumb or f"thumbnails/{listener.user_id}.jpg"
        self._msgs_dict = {}
        self._corrupted = 0
        self._up_path = ""
        self._lprefix = ""
        self._is_private = False
        self._sent_msg: Message | None = None
        self._dest_chat: int | str | None = None
        self._user_session = self._listener.user_transmission
        self._error = ""
        self._base_msg = None
        self._files_links = False
        self._pacer = FloodPacer(lambda: self._listener.is_cancelled)
        self._batcher = MediaGroupBatcher(self)
        self._uncopied = []
        self._record_units = False
        self._sent_paths = set()
        self._seq = 0
        self._prefetched: dict[str, Task] = {}
        self._prep_ready: dict[str, Any] = {}
        self._progress_lock = Lock()
        self._main_turn = False
        self._routed = None

    async def _upload_progress(self, current, _):
        if self._listener.is_cancelled:
            self._send_client.stop_transmission()
        chunk_size = current - self._last_uploaded
        self._last_uploaded = current
        with self._progress_lock:
            self._processed_bytes += chunk_size

    def _bound_progress(self, client: Client):
        """A progress callback for one send, so parallel files count apart."""
        state = [0]

        def progress(current, _):
            if self._listener.is_cancelled:
                client.stop_transmission()
            delta = current - state[0]
            state[0] = current
            with self._progress_lock:
                self._processed_bytes += delta

        return progress

    @property
    def _send_client(self) -> Client:
        """The client that carries this file's bytes.

        A plain task stays on one client the whole way; hybrid leech flips per
        file on size, so this is read at every send rather than cached. With a
        helper bot configured the bytes go through it into the staging chat and
        the main bot copies the result into the destination.
        """
        if self._user_session:
            return user_session()
        helper = TgClient.helper
        if self._uses_helper and helper is not None:
            return helper
        return self._listener.client

    @property
    def _uses_helper(self) -> bool:
        return self._uses_helper_for(self._sent_msg)

    def _uses_helper_for(self, anchor: Message | None) -> bool:
        if (
            TgClient.helper is None
            or self._user_session
            or not Config.HELPER_STAGING_CHAT
        ):
            return False
        if anchor is None:
            return True
        chat = chat_of(anchor)
        staging = self._staging_chat
        if isinstance(staging, str) and staging.startswith("@"):
            username = getattr(chat, "username", None)
            return username is None or staging[1:].lower() != username.lower()
        return staging != chat.id

    def _route_client(self, anchor: Message | None) -> tuple[Client, bool]:
        """Pick who uploads this single file, alternating the two bots.

        With a helper both bots can carry bytes; alternating keeps the main bot
        uploading too when no pair is running side by side. Without a helper, or
        under a user session, the single client is the only choice.
        """
        if self._user_session:
            return user_session(), False
        self._main_turn = not self._main_turn
        helper = TgClient.helper
        if (
            helper is not None
            and not self._main_turn
            and self._uses_helper_for(anchor)
        ):
            return helper, True
        return self._listener.client, False

    def _path_for(self, job: _Job | None) -> str:
        return job.up_path if job is not None else self._up_path

    def _client_for(self, job: _Job | None) -> Client:
        if job is not None and job.client is not None:
            return job.client
        return self._send_client

    def _args_for(self, job: _Job | None) -> dict[str, Any]:
        return job.reply_args if job is not None else self._upload_reply_args()

    def _progress_for(self, job: _Job | None):
        return job.progress if job is not None else self._upload_progress

    def _record_sent(self, job: _Job | None, msg: Message | None) -> None:
        if job is None:
            self._sent_msg = msg
        else:
            job.sent = msg

    @property
    def _staging_chat(self) -> int | str:
        return as_chat_id(Config.HELPER_STAGING_CHAT)

    @property
    def _delivery_client(self) -> Client:
        if self._uses_helper:
            return self._listener.client
        return self._send_client

    def _upload_reply_args(self) -> dict[str, Any]:
        if self._uses_helper:
            return {"chat_id": self._staging_chat}
        return self._reply_args()

    def _reply_args(self, anchor: Message | None = None) -> dict[str, Any]:
        """Where the next message goes: same chat and topic, under the anchor.

        This is what ``Message.reply_*`` used to fill in from the message it was
        bound to. Spelling it out means any client can send the reply, so the
        anchor no longer has to be re-fetched through the client that happens to
        need it next.

        Typed loosely because it is spread into pyrogram's ``send_*``, and those
        declare parameters like ``message_thread_id: int`` while defaulting them
        to None. A chat without topics has no thread id, so a precise type here
        would put the checker on pyrogram's side of a disagreement we are not
        part of.
        """
        anchor = self.anchor if anchor is None else anchor
        return {
            "chat_id": chat_of(anchor).id,
            "reply_parameters": ReplyParameters(message_id=anchor.id),
            "message_thread_id": anchor.message_thread_id,
        }

    async def _user_settings(self):
        self._batcher.enabled = self._listener.user_dict.get("MEDIA_GROUP", False) or (
            Config.MEDIA_GROUP
            if "MEDIA_GROUP" not in self._listener.user_dict
            else False
        )
        if self._listener.copy_preset:
            self._batcher.enabled = True
        self._lprefix = self._listener.user_dict.get("LEECH_FILENAME_PREFIX") or (
            Config.LEECH_FILENAME_PREFIX
            if "LEECH_FILENAME_PREFIX" not in self._listener.user_dict
            else ""
        )
        if self._thumb != "none" and not await aiopath.exists(self._thumb):
            self._thumb = None
        self._files_links = self._listener.user_dict.get("FILES_LINKS", False) or (
            Config.FILES_LINKS
            if "FILES_LINKS" not in self._listener.user_dict
            else False
        )
        self._record_units = bool(Config.DATABASE_URL)

    async def _msg_to_reply(self):
        if self._listener.up_dest:
            msg = (
                self._listener.message.link
                if self._listener.is_super_chat
                else self._listener.cmd_text.lstrip("/")
            )
            try:
                if self._user_session:
                    self._sent_msg = await self._pacer.guard(
                        user_session().send_rich_message,
                        chat_id=self._listener.up_dest,
                        rich_message=rich_input(msg),
                        message_thread_id=self._listener.chat_thread_id,
                        disable_notification=True,
                    )
                else:
                    self._sent_msg = await self._pacer.guard(
                        self._listener.client.send_rich_message,
                        chat_id=self._listener.up_dest,
                        rich_message=rich_input(msg),
                        message_thread_id=self._listener.chat_thread_id,
                        disable_notification=True,
                    )
                    if self._sent_msg is not None:
                        self._is_private = self._sent_msg.chat.type.name == "PRIVATE"
                if self._sent_msg is None:
                    return False
            except Exception as e:
                await self._listener.on_upload_error(str(e))
                return False
            finally:
                self._base_msg = self._sent_msg
        elif self._user_session:
            self._sent_msg = await self._pacer.guard(
                user_session().get_messages,
                chat_id=self._listener.message.chat.id,
                message_ids=self._listener.cmd_msg_id,
            )
            if self._sent_msg is None:
                if self._listener.is_cancelled:
                    return False
                self._sent_msg = await self._pacer.guard(
                    user_session().send_rich_message,
                    chat_id=self._listener.message.chat.id,
                    rich_message=rich_input(
                        "Deleted Cmd Message! Don't delete the cmd message again!"
                    ),
                    disable_notification=True,
                )
                if self._sent_msg is None:
                    return False
        else:
            self._sent_msg = self._listener.message
        self._remember_destination()
        return True

    def _remember_destination(self) -> None:
        if self._sent_msg is not None:
            self._dest_chat = chat_of(self._sent_msg).id

    async def _prepare_file(self, file_, dirpath):
        if self._lprefix:
            cap_mono = f"{self._lprefix} <code>{file_}</code>"
            self._lprefix = re_sub("<.*?>", "", self._lprefix)
            new_path = ospath.join(dirpath, f"{self._lprefix} {file_}")
            await rename(self._up_path, new_path)
            self._up_path = new_path
        else:
            cap_mono = f"<code>{file_}</code>"
        if len(file_) > 60:
            if is_archive(file_):
                name = get_base_name(file_)
                ext = file_.split(name, 1)[1]
            elif match := re_match(r".+(?=\..+\.0*\d+$)|.+(?=\.part\d+\..+$)", file_):
                name = match.group(0)
                ext = file_.split(name, 1)[1]
            elif len(fsplit := ospath.splitext(file_)) > 1:
                name = fsplit[0]
                ext = fsplit[1]
            else:
                name = file_
                ext = ""
            extn = len(ext)
            remain = 60 - extn
            name = name[:remain]
            new_path = ospath.join(dirpath, f"{name}{ext}")
            await rename(self._up_path, new_path)
            self._up_path = new_path
        return cap_mono

    async def _send_screenshots(self, dirpath, outputs):
        inputs = [
            InputMediaPhoto(ospath.join(dirpath, p), p.rsplit("/", 1)[-1])
            for p in outputs
        ]
        for i in range(0, len(inputs), 10):
            batch = inputs[i : i + 10]
            sent = await self._pacer.guard(
                self._group_client.send_media_group,
                **self._reply_args(),
                media=batch,
                disable_notification=True,
            )
            if sent is None:
                return
            self._sent_msg = sent[-1]

    @property
    def _group_client(self) -> Client:
        if self._listener.hybrid_leech or not self._user_session:
            return self._listener.client
        return user_session()


    @property
    def anchor(self) -> Message:
        """The message the next send replies under.

        ``_msg_to_reply`` leaves it behind and stops the upload when it cannot,
        and every send -- the batcher's included -- happens after that, so the
        None it starts out as is not reachable from here.
        """
        return self._sent_msg  # pyrefly: ignore[bad-return]

    @property
    def is_cancelled(self):
        return self._listener.is_cancelled

    def anchor_for_group(self) -> Message | None:
        """The anchor, when the client that will send the album can use it.

        A ``file_id`` belongs to the client it was issued to, and an album goes
        out through ``_group_client`` while the destination messages are
        delivered by ``_delivery_client``. Those are the same client unless a
        user session is carrying the upload, and when they differ the message
        has to be read back through the client that will send the album -- which
        is what None says, and what ``resolve_message`` is for.
        """
        if self._delivery_client is not self._group_client:
            return None
        return self.anchor

    async def resolve_message(self, chat_id, message_id):
        """Fetch a sent message back, for the file_id an album has to reuse."""
        return await self._pacer.guard(
            self._group_client.get_messages,
            chat_id=chat_id,
            message_ids=message_id,
        )

    async def send_group(self, chat_id, media, reply_to_message_id):
        """Send one album, waiting out floods and connection drops.

        None means it never reached telegram. Floods are waited out here as
        everywhere else; the connection drops get the bounded retry below,
        because failing a group on one would strand every message it was about
        to absorb.
        """
        return await self._pacer.guard(
            self._send_media_group,
            chat_id=chat_id,
            media=media,
            reply_to_message_id=reply_to_message_id,
        )

    async def _send_media_group(
        self,
        chat_id: int | str,
        media: list[
            InputMediaAudio | InputMediaDocument | InputMediaPhoto | InputMediaVideo
        ],
        reply_to_message_id: int,
    ) -> list[Message] | None:
        """Send one album as a single request, judged by its answer.

        A media group goes out as one ``send_media_group`` call. There used to
        be a retry here for connection drops, but a drop after telegram had
        already received the album meant the account got it twice -- the same
        duplicate the file-send retry was removed for. One attempt, then None
        when it never reached telegram, which leaves the messages it would have
        absorbed right where they already are, one by one.
        """
        try:
            reply_parameters = ReplyParameters(message_id=reply_to_message_id)
            return await self._group_client.send_media_group(
                chat_id=chat_id,
                media=media,
                reply_parameters=reply_parameters,
                disable_notification=True,
            )
        except (OSError, TimeoutError) as e:
            LOGGER.warning(f"Media group did not reach telegram: {e}")
            return None

    async def retire_group(self, originals, sent):
        """Book an album that went out and dispose of what it replaced.

        The album becomes the anchor: the messages it absorbed are deleted, so
        anything still replying to one of them would have nothing to reply to.
        """
        carried = {(msg.chat.id, msg.id) for msg in originals}
        self._uncopied = [msg for msg in self._uncopied if msg not in carried]
        unit = group_unit(sent)
        if self._record_units:
            strike(self._listener.copy_units, carried)
            record(self._listener.copy_units, unit)
        await self._checkpoint_album(originals, sent, unit)
        for msg in originals:
            if msg.link in self._msgs_dict:
                del self._msgs_dict[msg.link]
        await self._delete_originals(originals)
        if self._files_links and (
            self._listener.is_super_chat or self._listener.up_dest
        ):
            for msg in sent:
                self._msgs_dict[msg.link] = msg.caption
        await self._copy_to_clone_dumps(
            TgClient.bot.copy_media_group, sent[-1].chat.id, sent[-1].id
        )
        self._sent_msg = sent[-1]
        if self._base_msg:
            await delete_message(self._base_msg)
            self._base_msg = None

    @staticmethod
    async def _delete_originals(originals):
        """Delete what an album absorbed, one call per client and chat.

        ``Message.delete`` is a round trip per message, and a ten-file album was
        ten of them. It sends through the client the message is bound to
        (``msg._client``), so the batch is keyed by that client as well as by
        the chat: under hybrid leech an album can carry files sent through the
        user session next to files sent through the bot, and deleting one
        through the other's client is not the same request. A chat can also
        differ between two originals, and ``delete_messages`` takes one chat.

        A batch that fails is logged and the rest carry on, the way a single
        message's failure was: ``retire_group`` has already booked the album by
        this point, and a refused delete must not undo that.
        """
        batches: dict[tuple[Client, int], list[int]] = {}
        for msg in originals:
            batches.setdefault((msg._client, msg.chat.id), []).append(msg.id)
        for (client, chat_id), message_ids in batches.items():
            try:
                await client.delete_messages(chat_id=chat_id, message_ids=message_ids)
            except Exception as e:
                LOGGER.error(str(e))

    async def _copy_to_clone_dumps(self, copy, from_chat_id, message_id):
        """Copy one album, or one message, to every clone dump chat."""
        await fan_out(
            self._pacer,
            self._listener.clone_dump_chats,
            copy,
            from_chat_id,
            message_id,
        )

    async def _copy_uncopied_to_clone_dumps(self):
        """Copy whatever no album carried, one message at a time.

        Only albums are copied while the task runs, so a file that never joined
        one would otherwise not reach the dump chats at all -- a task with a
        single file, the lone part a split group of one leaves behind, an album
        telegram refused. By now there is nothing left to group it with, so it
        goes on its own.
        """
        uncopied, self._uncopied = self._uncopied, []
        for from_chat_id, message_id in uncopied:
            await self._copy_to_clone_dumps(
                TgClient.bot.copy_message, from_chat_id, message_id
            )

    async def _upload_one(self, file_, dirpath, f_path):
        """Upload the file at ``self._up_path`` and delete it once it is sent.

        Cancellation is reported through ``self._listener.is_cancelled`` instead
        of a return value: every caller has to consult it anyway to decide
        whether to abandon the rest of the batch. A file that is skipped -- zero
        size, canceled, or canceled after an error -- is left on disk, which is
        what both callers did before this was one method.
        """
        try:
            f_size = await aiopath.getsize(self._up_path)
            self._total_files += 1
            if f_size == 0:
                LOGGER.error(
                    f"{self._up_path} size is zero, "
                    "telegram don't upload zero size files"
                )
                self._corrupted += 1
                return
            if self._listener.is_cancelled:
                return
            cap_mono = await self._prepare_file(file_, dirpath)
            await self._batcher.release_unless_continued(f_path)
            if self._listener.hybrid_leech and self._listener.user_transmission:
                self._user_session = f_size > 2097152000
            self._last_uploaded = 0
            self._routed = self._route_client(self._sent_msg)
            try:
                await self._upload_file(cap_mono, file_, f_path)
            finally:
                self._routed = None
            if self._listener.is_cancelled:
                return
            if (
                self._files_links
                and (self._listener.is_super_chat or self._listener.up_dest)
                and not self._is_private
            ):
                self._msgs_dict[self.anchor.link] = file_
            await self._pacer.pace()
        except Exception as err:
            LOGGER.error(f"{err}. Path: {self._up_path}")
            self._error = str(err)
            self._corrupted += 1
            if self._listener.is_cancelled:
                return
        await self._delete_uploaded()

    async def _delete_uploaded(self):
        """Remove the file that has just been sent, if it is still there.

        Deleting is cleanup, not part of the upload: a file that cannot be
        removed has been sent all the same, and a task that reports it as
        corrupt because of a missing permission bit is lying to the user. The
        file stays on disk instead, where ``clean_download`` sweeps it with the
        rest of the task's directory. An error escaping from here used to cost
        the caller every remaining file of the batch.
        """
        if self._listener.is_cancelled:
            return
        await self._delete_file(self._up_path)

    async def _delete_file(self, up_path: str) -> None:
        if self._listener.is_cancelled:
            return
        try:
            if await aiopath.exists(up_path):
                await remove(up_path)
        except Exception as e:
            LOGGER.error(f"Could not delete {up_path}. Error: {e}")

    async def _finish(self, stream=False):
        """Flush what is still buffered and report the outcome of the task."""
        where = "stream task" if stream else "task"
        try:
            await self._batcher.send_album()
        except Exception as e:
            LOGGER.info(f"While sending album at the end of {where}. Error: {e}")
        await self._batcher.flush(where)
        if self._base_msg:
            await delete_message(self._base_msg)
            self._base_msg = None
        if self._listener.is_cancelled:
            return
        await self._copy_uncopied_to_clone_dumps()
        if self._total_files == 0:
            await self._listener.on_upload_error(
                "No files to upload. In case you have filled "
                "EXCLUDED/INCLUDED EXTENSIONS, then check if all files "
                "have those extensions or not."
            )
            return
        if self._total_files <= self._corrupted:
            await self._listener.on_upload_error(
                f"Files Corrupted or unable to upload. {self._error or 'Check logs!'}"
            )
            return
        done = "Stream Leech Completed" if stream else "Leech Completed"
        LOGGER.info(f"{done}: {self._listener.name}")
        await self._listener.on_upload_complete(
            None, self._msgs_dict, self._total_files, self._corrupted
        )

    async def _seed_from_checkpoint(self):
        """Take back what an earlier run of this task had already delivered.

        Called after ``_msg_to_reply``, which is what settles ``_is_private``
        and so the one thing the report below branches on.

        Restores the two counters the rest of the uploader runs on. The file
        total is not book-keeping: a resumed task whose every file was already
        sent arrives at ``_finish`` with nothing to send, and a total of zero
        there means "No files to upload" -- a failure message for a task that
        succeeded. The message map is what the completion report is built from,
        and telegram is the only other place those messages exist.
        """
        rows = await database.get_uploaded_files(self._listener.mid)
        if not rows:
            return
        self._seq = rows[-1]["seq"]
        self._sent_paths = {row["relpath"] for row in rows}
        self._total_files = len(rows)
        links = (
            self._files_links
            and (self._listener.is_super_chat or self._listener.up_dest)
            and not self._is_private
        )
        for row in rows:
            if links and row["link"]:
                self._msgs_dict[row["link"]] = row["label"]
            if self._record_units:
                record(self._listener.copy_units, row["unit"])
        LOGGER.info(
            f"Resumed upload with {len(rows)} of this task's files already sent:"
            f" {self._listener.name}"
        )

    async def upload(self):
        await self._user_settings()
        res = await self._msg_to_reply()
        if not res:
            return
        await self._seed_from_checkpoint()
        walk_result = await sync_to_async(lambda: list(walk(self._path)))
        events = self._upload_events(walk_result)
        try:
            await self._run_events(events)
        finally:
            await self._discard_prefetch()
        if self._listener.is_cancelled or intervals["stopAll"]:
            return
        await self._finish()

    @staticmethod
    def _upload_events(walk_result) -> list[tuple]:
        events: list[tuple] = []
        for dirpath, _, files in natsorted(walk_result):
            stripped = dirpath.strip()
            if stripped.endswith("/yt-dlp-thumb"):
                continue
            if stripped.endswith("_mltbss"):
                events.append(("screens", dirpath, files))
                continue
            for file_ in natsorted(files):
                events.append(("file", file_, dirpath, ospath.join(dirpath, file_)))
        return events

    async def _entry_action(self, f_path: str) -> str:
        """Whether this file is skipped, stops the walk, or goes ahead."""
        if ospath.relpath(f_path, self._path) in self._sent_paths:
            LOGGER.info(f"Already uploaded, skipping: {f_path}")
            return "skip"
        if not await aiopath.exists(f_path):
            if intervals["stopAll"]:
                return "stop"
            LOGGER.error(f"{f_path} not exists! Continue uploading!")
            return "skip"
        return "go"

    async def _try_wave(
        self,
        events: list[tuple],
        index: int,
        file_: str,
        dirpath: str,
        f_path: str,
        prep,
    ) -> bool:
        if index + 1 >= len(events) or events[index + 1][0] != "file":
            return False
        _, nfile, ndirpath, npath = events[index + 1]
        if ospath.relpath(npath, self._path) in self._sent_paths:
            return False
        nprep = await self._peek_prep(nfile, npath)
        if not self._wave_ok(prep, f_path, nprep, npath):
            return False
        self._prefetched.pop(npath, None)
        self._prime(events, index + 2)
        await self._upload_wave(
            [
                (file_, dirpath, f_path, prep),
                (nfile, ndirpath, npath, nprep),
            ]
        )
        return True

    async def _run_events(self, events: list[tuple]) -> None:
        self._prime(events, 0)
        i = 0
        while i < len(events):
            event = events[i]
            if event[0] == "screens":
                await self._batcher.send_album()
                await self._send_screenshots(event[1], event[2])
                await rmtree(event[1], ignore_errors=True)
                i += 1
                continue
            _, file_, dirpath, f_path = event
            self._error = ""
            self._up_path = f_path
            action = await self._entry_action(f_path)
            if action == "stop":
                return
            if action == "skip":
                i += 1
                continue
            prep = await self._take_prep(file_, f_path)
            if await self._try_wave(events, i, file_, dirpath, f_path, prep):
                i += 2
                if self._listener.is_cancelled:
                    return
                continue
            self._prime(events, i + 1)
            if prep is not None:
                self._prep_ready[f_path] = prep
            await self._upload_one(file_, dirpath, f_path)
            if self._listener.is_cancelled:
                return
            i += 1

    def _prime(self, events: list[tuple], start: int) -> None:
        launched = 0
        for event in events[start:]:
            if event[0] != "file":
                continue
            _, file_, _, f_path = event
            if ospath.relpath(f_path, self._path) in self._sent_paths:
                continue
            if f_path not in self._prefetched and f_path not in self._prep_ready:
                self._prefetched[f_path] = create_task(self._prep_media(file_, f_path))
            launched += 1
            if launched >= 2:
                return

    async def _take_prep(self, file_: str, f_path: str):
        task = self._prefetched.pop(f_path, None)
        if task is None:
            return self._prep_ready.pop(f_path, None)
        try:
            return await task
        except BaseException:
            return None

    async def _peek_prep(self, file_: str, f_path: str):
        if f_path in self._prep_ready:
            return self._prep_ready[f_path]
        task = self._prefetched.get(f_path)
        if task is None:
            task = create_task(self._prep_media(file_, f_path))
            self._prefetched[f_path] = task
        try:
            return await task
        except BaseException:
            return None

    async def _discard_prefetch(self) -> None:
        tasks = list(self._prefetched.values())
        self._prefetched.clear()
        ready, self._prep_ready = list(self._prep_ready.values()), {}
        for task in tasks:
            if not task.done():
                task.cancel()
        results = await gather(*tasks, return_exceptions=True)
        for result in [*results, *ready]:
            if isinstance(result, _Prepared):
                await self._cleanup_prep(result)

    async def _cleanup_prep(self, prep: _Prepared | None) -> None:
        if prep is None or self._thumb is not None:
            return
        thumb = prep.thumb
        if thumb in (None, "none"):
            return
        try:
            if await aiopath.exists(thumb):
                await remove(thumb)
        except Exception:
            pass

    async def _prep_media(self, file_: str, f_path: str):
        try:
            size = await aiopath.getsize(f_path)
        except Exception:
            return None
        prep = _Prepared(f_path, size)
        if size == 0:
            return prep
        try:
            is_video, is_audio, is_image = await get_document_type(f_path)
            prep.is_video, prep.is_audio, prep.is_image = (
                is_video,
                is_audio,
                is_image,
            )
            thumb = self._thumb
            if thumb not in (None, "none") and not await aiopath.exists(thumb):
                thumb = None
            thumb = await self._resolve_thumb(
                file_, thumb, is_video, is_audio, is_image, f_path
            )
            key = self._pick_key(False, is_video, is_audio, is_image)
            prep.thumb = await self._prep_thumb(prep, thumb, key, f_path)
        except Exception:
            return None
        return prep

    async def _prep_thumb(self, prep: _Prepared, thumb, key: str, f_path: str):
        if key == "videos":
            duration = (await get_media_info(f_path))[0]
            prep.duration = duration
            if thumb is None and self._listener.thumbnail_layout:
                thumb = await get_multiple_frames_thumbnail(
                    f_path,
                    self._listener.thumbnail_layout,
                    self._listener.screen_shots,
                )
            if thumb is None:
                thumb = await get_video_thumbnail(f_path, duration)
        elif key == "audios":
            duration, artist, title = await get_media_info(f_path)
            prep.duration, prep.artist, prep.title = duration, artist, title
        elif key == "documents" and prep.is_video and thumb is None:
            thumb = await get_video_thumbnail(f_path, None)
        return thumb

    def _wave_ok(
        self,
        first: _Prepared | None,
        first_path: str,
        second: _Prepared | None,
        second_path: str,
    ) -> bool:
        """Whether two consecutive files can upload at once through the two bots.

        Both have to be photos or videos that will share the running album:
        then the album replaces both messages and keeps the order the files were
        committed in, whatever order the two uploads finished. Anything that
        leaves a standalone message is kept sequential so the chat keeps the
        walk order.
        """
        if first is None or second is None:
            return False
        if self._user_session or Config.HELPER_STAGING_CHAT == "":
            return False
        if self._listener.hybrid_leech or self._listener.user_transmission:
            return False
        if self._listener.as_doc or not self._batcher.enabled:
            return False
        if not self._uses_helper_for(self._sent_msg):
            return False
        if self._batcher.album_count + 2 > GROUP_SIZE:
            return False
        for prep, path in ((first, first_path), (second, second_path)):
            if prep.size == 0 or re_match(SPLIT_NAME_RE, path):
                return False
            key = self._pick_key(False, prep.is_video, prep.is_audio, prep.is_image)
            if key not in ("videos", "photos"):
                return False
        return True

    def _make_job(
        self,
        file_: str,
        o_path: str,
        up_path: str,
        cap_mono: str,
        prepared: _Prepared | None,
        client: Client,
        uses_helper: bool,
        anchor: Message | None,
    ) -> _Job:
        job = _Job(file_, o_path, up_path, cap_mono)
        job.client = client
        job.uses_helper = uses_helper
        job.anchor = anchor
        job.prepared = prepared
        job.reply_args = (
            {"chat_id": self._staging_chat}
            if uses_helper
            else self._reply_args(anchor)
        )
        job.progress = self._bound_progress(client)
        return job

    def _legacy_job(self, cap_mono: str, file_: str, o_path: str) -> _Job:
        up_path = self._up_path
        if self._routed is not None:
            client, uses_helper = self._routed
            self._routed = None
        else:
            client, uses_helper = self._send_client, self._uses_helper
        anchor = self._sent_msg
        job = self._make_job(
            file_, o_path, up_path, cap_mono, None, client, uses_helper, anchor
        )
        job.prepared = self._prep_ready.pop(o_path, None)
        if job.prepared is None:
            job.progress = self._upload_progress
        return job

    async def _prepare_wave_jobs(self, entries: list[tuple]) -> list[_Job]:
        jobs: list[_Job] = []
        for file_, dirpath, f_path, prep in entries:
            up_path = f_path
            try:
                f_size = prep.size
                self._total_files += 1
                if f_size == 0:
                    LOGGER.error(
                        f"{f_path} size is zero, "
                        "telegram don't upload zero size files"
                    )
                    self._corrupted += 1
                    continue
                if self._listener.is_cancelled:
                    return jobs
                self._up_path = f_path
                cap_mono = await self._prepare_file(file_, dirpath)
                up_path = self._up_path
                await self._batcher.release_unless_continued(f_path)
                job = _Job(file_, f_path, up_path, cap_mono)
                job.prepared = prep
                jobs.append(job)
            except Exception as err:
                LOGGER.error(f"{err}. Path: {up_path}")
                self._error = str(err)
                self._corrupted += 1
                await self._delete_file(up_path)
        return jobs

    def _assign_job(self, job: _Job, anchor: Message | None) -> None:
        client, uses_helper = self._route_client(anchor)
        job.client = client
        job.uses_helper = uses_helper
        job.anchor = anchor
        job.reply_args = (
            {"chat_id": self._staging_chat}
            if uses_helper
            else self._reply_args(anchor)
        )
        job.progress = self._bound_progress(client)

    async def _settle_wave_jobs(self, jobs: list[_Job], outcomes: list) -> None:
        for job, outcome in zip(jobs, outcomes):
            if isinstance(outcome, BaseException):
                LOGGER.error(f"{outcome}. Path: {job.up_path}")
                self._error = str(outcome)
                self._corrupted += 1
                if not self._listener.is_cancelled:
                    await self._delete_file(job.up_path)
                continue
            if outcome is not None:
                await self._commit_job(job, job.attempt)
                if self._listener.is_cancelled:
                    continue
                if (
                    self._files_links
                    and (self._listener.is_super_chat or self._listener.up_dest)
                    and not self._is_private
                ):
                    self._msgs_dict[self.anchor.link] = job.file_
            await self._pacer.pace()
            await self._delete_file(job.up_path)

    async def _upload_wave(self, entries: list[tuple]) -> None:
        jobs = await self._prepare_wave_jobs(entries)
        helper = TgClient.helper
        if helper is None or len(jobs) < 2:
            for job in jobs:
                self._assign_job(job, self._sent_msg)
                await self._run_single_job(job)
            return
        anchor = self._sent_msg
        anchored = jobs[:2]
        anchored[0].client = helper
        anchored[0].uses_helper = True
        anchored[0].anchor = anchor
        anchored[0].reply_args = {"chat_id": self._staging_chat}
        anchored[0].progress = self._bound_progress(anchored[0].client)
        main = self._listener.client
        anchored[1].client = main
        anchored[1].uses_helper = False
        anchored[1].anchor = anchor
        anchored[1].reply_args = self._reply_args(anchor)
        anchored[1].progress = self._bound_progress(main)
        outcomes = await gather(
            *(self._run_send(job) for job in anchored),
            return_exceptions=True,
        )
        await self._settle_wave_jobs(anchored, list(outcomes))

    async def _run_single_job(self, job: _Job) -> None:
        try:
            sent = await self._run_job(job)
            if sent is not None and not self._listener.is_cancelled:
                if (
                    self._files_links
                    and (self._listener.is_super_chat or self._listener.up_dest)
                    and not self._is_private
                ):
                    self._msgs_dict[self.anchor.link] = job.file_
            await self._pacer.pace()
        except Exception as err:
            LOGGER.error(f"{err}. Path: {job.up_path}")
            self._error = str(err)
            self._corrupted += 1
        if not self._listener.is_cancelled:
            await self._delete_file(job.up_path)

    async def copy_from_message(
        self, client: Any, from_chat_id: int, message_id: int
    ) -> None:
        """Deliver a duplicate by copying its source message to the destination."""
        await self._user_settings()
        if not await self._msg_to_reply():
            return
        sent = await self._pacer.guard(
            client.copy_message,
            from_chat_id=from_chat_id,
            message_id=message_id,
            disable_notification=True,
            **self._reply_args(),
        )
        if sent is None or self._listener.is_cancelled:
            return
        self._sent_msg = sent
        self._total_files = 1
        if self._listener.copy_preset:
            self._uncopied.append((chat_of(sent).id, sent.id))
        if self._record_units:
            record(self._listener.copy_units, single_unit(sent))
        if (
            self._files_links
            and (self._listener.is_super_chat or self._listener.up_dest)
            and not self._is_private
        ):
            self._msgs_dict[sent.link] = self._listener.name
        await self._finish()

    async def _resolve_thumb(
        self, file, thumb, is_video, is_audio, is_image, path=None
    ):
        """Pick the thumbnail for this file, or None to let the sender make one.

        yt-dlp drops a thumbnail next to the media it downloaded, so prefer
        that over anything we could generate. Audio has no frame to grab, so it
        falls back to the cover art embedded in the file.
        """
        if is_image or thumb is not None:
            return thumb
        file_name = ospath.splitext(file)[0]
        thumb_path = f"{self._path}/yt-dlp-thumb/{file_name}.jpg"
        if await aiopath.isfile(thumb_path):
            return thumb_path
        beside_media = thumb_path.replace("/yt-dlp-thumb", "")
        if await aiopath.isfile(beside_media):
            return beside_media
        if is_audio and not is_video:
            return await get_audio_thumbnail(
                self._up_path if path is None else path
            )
        return thumb

    @asynccontextmanager
    async def _temp_thumb(self, attempt):
        """Drop a thumbnail we generated ourselves once the send is over.

        A user thumbnail (``self._thumb``) is kept for the whole task, so only
        clean up when there is none and the sender produced one. A send that
        cancellation aborted keeps its thumbnail: the old code returned early
        on that path, before reaching any cleanup.
        """
        try:
            yield
        finally:
            if (
                not attempt.aborted
                and self._thumb is None
                and attempt.thumb is not None
                and await aiopath.exists(attempt.thumb)
            ):
                await remove(attempt.thumb)

    async def _send_as_document(self, cap_mono, attempt, job=None):
        path = self._path_for(job)
        if attempt.is_video and attempt.thumb is None:
            attempt.thumb = await get_video_thumbnail(path, None)
        if self._listener.is_cancelled:
            return False
        if attempt.thumb == "none":
            attempt.thumb = None
        await self._batcher.send_album()
        msg = await self._client_for(job).send_document(
            **self._args_for(job),
            document=path,
            thumb=attempt.thumb,
            caption=cap_mono,
            force_document=True,
            disable_notification=True,
            progress=self._progress_for(job),
        )
        self._record_sent(job, msg)
        return True

    async def _send_as_video(self, cap_mono, attempt, job=None):
        path = self._path_for(job)
        if attempt.prepared:
            duration = attempt.duration
        else:
            duration = (await get_media_info(path))[0]
            if attempt.thumb is None and self._listener.thumbnail_layout:
                attempt.thumb = await get_multiple_frames_thumbnail(
                    path,
                    self._listener.thumbnail_layout,
                    self._listener.screen_shots,
                )
            if attempt.thumb is None:
                attempt.thumb = await get_video_thumbnail(path, duration)
        if attempt.thumb is not None and attempt.thumb != "none":
            with Image.open(attempt.thumb) as img:
                width, height = img.size
        else:
            width = 480
            height = 320
        if self._listener.is_cancelled:
            return False
        if attempt.thumb == "none":
            attempt.thumb = None
        msg = await self._client_for(job).send_video(
            **self._args_for(job),
            video=path,
            caption=cap_mono,
            duration=duration,
            width=width,
            height=height,
            thumb=attempt.thumb,
            supports_streaming=True,
            disable_notification=True,
            progress=self._progress_for(job),
        )
        self._record_sent(job, msg)
        return True

    async def _send_as_audio(self, cap_mono, attempt, job=None):
        path = self._path_for(job)
        if attempt.prepared:
            duration, artist, title = attempt.duration, attempt.artist, attempt.title
        else:
            duration, artist, title = await get_media_info(path)
        if self._listener.is_cancelled:
            return False
        if attempt.thumb == "none":
            attempt.thumb = None
        await self._batcher.send_album()
        msg = await self._client_for(job).send_audio(
            **self._args_for(job),
            audio=path,
            caption=cap_mono,
            duration=duration,
            performer=artist,
            title=title,
            thumb=attempt.thumb,
            disable_notification=True,
            progress=self._progress_for(job),
        )
        self._record_sent(job, msg)
        return True

    async def _send_as_photo(self, cap_mono, attempt, job=None):
        if self._listener.is_cancelled:
            return False
        path = self._path_for(job)
        photo, temp = await fit_telegram_photo(path)
        try:
            msg = await self._client_for(job).send_photo(
                **self._args_for(job),
                photo=photo,
                caption=cap_mono,
                disable_notification=True,
                progress=self._progress_for(job),
            )
            self._record_sent(job, msg)
        finally:
            if temp is not None:
                await remove(temp)
        return True

    _SENDERS = {
        "documents": _send_as_document,
        "videos": _send_as_video,
        "audios": _send_as_audio,
        "photos": _send_as_photo,
    }

    def _pick_key(self, force_document, is_video, is_audio, is_image):
        """Pick the media bucket telegram should receive this file as."""
        if (
            self._listener.as_doc
            or force_document
            or (not is_video and not is_audio and not is_image)
        ):
            return "documents"
        if is_video:
            return "videos"
        if is_audio:
            return "audios"
        return "photos"

    def _copy_target_args(self, anchor: Message | None) -> dict[str, Any]:
        """Where the helper copy lands, never derived from a staging message."""
        if self._dest_chat is None or (
            anchor is not None and chat_of(anchor).id == self._dest_chat
        ):
            return self._reply_args(anchor)
        return {
            "chat_id": self._dest_chat,
            "message_thread_id": getattr(self._listener, "chat_thread_id", None),
        }

    async def _deliver_helper_upload(
        self, anchor: Message | None, uploaded: Message | None = None
    ) -> Message | None:
        """Copy a staging upload into the destination with the main bot.

        The staging message is posted by the helper bot, and the main bot can
        briefly read it back as empty right after it lands. Retry the copy a
        few times rather than fail the file. Restore ``_sent_msg`` to the
        destination anchor before copying: a failed copy must not leave it
        pointing at the staging message, because ``_uses_helper`` compares
        that chat to the staging chat.
        """
        uploaded = self.anchor if uploaded is None else uploaded
        had_uploaded = self._sent_msg is uploaded
        if had_uploaded:
            self._sent_msg = anchor
        try:
            copied = await self._copy_helper_message(anchor, uploaded)
        finally:
            await delete_message(uploaded)
        if copied is None:
            return None
        if had_uploaded:
            self._sent_msg = copied
        return copied

    async def _copy_helper_message(
        self, anchor: Message | None, uploaded: Message
    ) -> Message | None:
        args = self._copy_target_args(anchor)
        error: ValueError | None = None
        for attempt in range(_HELPER_COPY_ATTEMPTS):
            if attempt:
                await sleep(_HELPER_COPY_DELAY * attempt)
            try:
                copied = await self._pacer.guard(
                    self._listener.client.copy_message,
                    **args,
                    from_chat_id=self._staging_chat,
                    message_id=uploaded.id,
                    disable_notification=True,
                )
            except ValueError as e:
                error = e
                copied = None
            if copied is not None:
                return copied
            if self._listener.is_cancelled:
                return None
        raise error or RuntimeError("helper upload could not be copied to destination")

    async def _send_one(self, cap_mono, file, o_path, force_document, attempt):
        """Send one file. Returns False if cancellation cut the send short."""
        job = self._legacy_job(cap_mono, file, o_path)
        job.attempt = attempt
        sent = await self._send_job(job, force_document, attempt)
        if sent is None:
            return False
        await self._commit_job(job, attempt)
        return True

    async def _send_job(self, job, force_document, attempt):
        path = job.up_path
        prepared = job.prepared
        if prepared is not None:
            is_video, is_audio, is_image = (
                prepared.is_video,
                prepared.is_audio,
                prepared.is_image,
            )
            attempt.is_video = is_video
            attempt.duration = prepared.duration
            attempt.artist = prepared.artist
            attempt.title = prepared.title
        else:
            is_video, is_audio, is_image = await get_document_type(path)
            attempt.is_video = is_video
            attempt.thumb = await self._resolve_thumb(
                job.file_, attempt.thumb, is_video, is_audio, is_image, path
            )
        attempt.key = self._pick_key(force_document, is_video, is_audio, is_image)
        if not await self._SENDERS[attempt.key](self, job.cap_mono, attempt, job):
            attempt.aborted = True
            return None
        if job.uses_helper:
            copied = await self._deliver_helper_upload(job.anchor, job.sent)
            if copied is None:
                attempt.aborted = True
                return None
            job.sent = copied
        return job.sent

    async def _commit_job(self, job, attempt):
        self._sent_msg = job.sent
        attempt.key = self._batcher.classify(job.o_path) or attempt.key
        if self._listener.copy_preset:
            sent = self.anchor
            self._uncopied.append((chat_of(sent).id, sent.id))
        unit = single_unit(self.anchor)
        if self._record_units:
            record(self._listener.copy_units, unit)
        await self._checkpoint_sent(job.o_path, job.file_, unit)
        await self._batcher.track(job.o_path)
        if self._base_msg and not self._batcher.pending:
            await delete_message(self._base_msg)
            self._base_msg = None

    async def _checkpoint_sent(self, o_path, label, unit):
        """Note that ``o_path`` is delivered, and where it landed.

        Written next to the send rather than in any of the callers above it: a
        task can be restarted between two files of the same album, and a
        checkpoint taken at the end of the batch would have nothing to say about
        the ones already gone. The file is deleted right after this, so the row
        is also the only surviving evidence it was ever uploaded.

        Never raises. A checkpoint that cannot be written costs the task its
        resumability, which is worth far less than the upload it is part of.
        """
        self._seq += 1
        try:
            await database.add_uploaded_file(
                self._listener.mid,
                ospath.relpath(o_path, self._path),
                self._seq,
                chat_of(self.anchor).id,
                self.anchor.id,
                self.anchor.link or "",
                label,
                unit,
            )
        except Exception as e:
            LOGGER.error(f"Unable to record uploaded file {o_path}: {e}")

    async def _checkpoint_album(self, originals, sent, unit):
        """Re-point the files an album absorbed at their own album messages.

        The album is what survives -- the messages it carried are deleted in
        ``retire_group`` -- so the coordinates each of them was recorded with
        name a message telegram no longer has. Each row takes the coordinates
        and caption of its own album message, and the group unit rides on the
        last row only, so the report keeps one entry per file.
        """
        try:
            pairs = list(zip(originals, sent))
            replacements = [
                (
                    original.chat.id,
                    original.id,
                    album.chat.id,
                    album.id,
                    album.link or "",
                    album.caption or original.caption or "",
                    unit if index == len(pairs) - 1 else None,
                )
                for index, (original, album) in enumerate(pairs)
            ]
            await database.rewrite_uploaded_album(self._listener.mid, replacements)
        except Exception as e:
            LOGGER.error(f"Unable to record album for {self._listener.mid}: {e}")

    async def _run_send(self, job, force_document=False):
        prepared = job.prepared
        if (
            prepared is None
            and self._thumb is not None
            and self._thumb != "none"
            and not await aiopath.exists(self._thumb)
        ):
            self._thumb = None
        thumb = prepared.thumb if prepared is not None else self._thumb
        if thumb not in (None, "none") and not await aiopath.exists(thumb):
            thumb = None
        attempt = _Attempt(thumb)
        if prepared is not None:
            attempt.prepared = True
            attempt.is_video = prepared.is_video
            attempt.duration = prepared.duration
            attempt.artist = prepared.artist
            attempt.title = prepared.title
        job.attempt = attempt
        try:
            async with self._temp_thumb(attempt):
                try:
                    sent = await self._send_job(job, force_document, attempt)
                except (FloodWait, FloodPremiumWait) as f:
                    LOGGER.warning(str(f))
                    self._pacer.note_flood()
                    await sleep(flood_seconds(f) * FLOOD_SLACK)
                    raise
        except (FloodWait, FloodPremiumWait):
            return await self._run_send(job, force_document)
        except Exception as err:
            err_type = "RPCError: " if isinstance(err, RPCError) else ""
            LOGGER.error(f"{err_type}{err}. Path: {job.up_path}")
            retryable = attempt.key is not None and attempt.key != "documents"
            if isinstance(err, BadRequest) and retryable:
                LOGGER.error(f"Retrying As Document. Path: {job.up_path}")
                return await self._run_send(job, True)
            raise err
        return sent

    async def _run_job(self, job, force_document=False):
        sent = await self._run_send(job, force_document)
        if sent is not None:
            await self._commit_job(job, job.attempt)
        return sent

    async def _upload_file(self, cap_mono, file, o_path, force_document=False):
        job = self._legacy_job(cap_mono, file, o_path)
        await self._run_job(job, force_document)

    @property
    def speed(self):
        now = time()
        if (elapsed := now - self._speed_time) > 0.5:
            self._speed = (self._processed_bytes - self._speed_bytes) / elapsed
            self._speed_time = now
            self._speed_bytes = self._processed_bytes
        return self._speed

    @property
    def processed_bytes(self):
        return self._processed_bytes

    async def cancel_task(self):
        self._listener.is_cancelled = True
        LOGGER.info(f"Cancelling Upload: {self._listener.name}")
        await self._listener.on_upload_error(
            "your upload has been stopped!", cancelled=True
        )

    async def init_stream(self):
        """Initialize uploader for stream mode (one file at a time).

        The album batcher is switched off, and after ``_user_settings`` because
        that is the one thing that can switch it on. A streamed file is sent the
        moment it finishes downloading, so holding it back would delete the
        message the user is already reading when the album finally goes out at
        the end of the task -- and the file it was sent from is long gone by
        then. Grouping has to be off before the first file, not after.
        """
        await self._user_settings()
        self._batcher.enabled = False
        return await self._msg_to_reply()

    async def upload_single(self, file_path):
        """Upload a single file. Call init_stream() once before first use."""
        if self._listener.is_cancelled:
            return
        dirpath = ospath.dirname(file_path)
        stripped = dirpath.strip()
        if stripped.endswith("/yt-dlp-thumb") or stripped.endswith("_mltbss"):
            return
        file_ = ospath.basename(file_path)
        self._error = ""
        self._up_path = f_path = file_path
        if not await aiopath.exists(self._up_path):
            if intervals["stopAll"]:
                return
            LOGGER.error(f"{self._up_path} not exists! Skipping.")
            return
        await self._upload_one(file_, dirpath, f_path)

    async def finalize_stream(self):
        """Flush pending albums and report completion after stream uploads."""
        await self._finish(stream=True)
