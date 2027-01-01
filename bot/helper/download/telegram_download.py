from asyncio import Lock, sleep
from os import path as ospath
from time import time
from typing import TYPE_CHECKING, Any

from pyrogram.errors import FloodWait, FloodPremiumWait

from ... import (
    LOGGER,
    task_dict,
    task_dict_lock,
)
from ...core.telegram_manager import TgClient, get_user_client, user_session
from ..util.task_manager import check_running_tasks, task_size_refusal
from ..progress.queue_status import QueueStatus
from ..progress.telegram_status import TelegramStatus
from ..telegram.flood import flood_seconds
from ..telegram.message_utils import message_media, send_status_message

if TYPE_CHECKING:
    from pyrogram import Client

global_lock = Lock()
GLOBAL_GID = set()


class TelegramDownloadHelper:
    def __init__(self, listener):
        self._processed_bytes = 0
        self._start_time: float = 1
        self._listener = listener
        self._id = ""
        self._client: Client | None = None
        self.session = ""

    @property
    def speed(self):
        return self._processed_bytes / (time() - self._start_time)

    @property
    def processed_bytes(self):
        return self._processed_bytes

    async def _on_download_start(self, file_id, from_queue):
        async with global_lock:
            GLOBAL_GID.add(file_id)
        self._id = file_id
        async with task_dict_lock:
            task_dict[self._listener.mid] = TelegramStatus(
                self._listener, self, file_id[:12], "dl"
            )
        if not from_queue:
            await self._listener.on_download_start()
            if self._listener.multi <= 1:
                await send_status_message(self._listener.message)
            LOGGER.info(f"Download from Telegram: {self._listener.name}")
        else:
            LOGGER.info(f"Start Queued Download from Telegram: {self._listener.name}")

    async def _on_download_progress(self, current, _):
        if self._listener.is_cancelled:
            if self._client is not None:
                self._client.stop_transmission()
            elif self.session == "user":
                user_session().stop_transmission()
            else:
                TgClient.bot.stop_transmission()
        self._processed_bytes = current

    async def _forget_gid(self):
        """Release the file's id after a *failed* download so it can be retried.

        A successful download keeps its id held for the life of the process:
        the same content re-posted at another message id shares the same
        ``file_unique_id``, and dropping the id here is what let the bot fetch
        and send such duplicates. The id is only let go on error or cancel,
        where the bytes are not on disk and a later task should retry.
        """
        async with global_lock:
            if self._id in GLOBAL_GID:
                GLOBAL_GID.remove(self._id)

    async def _on_download_error(
        self, error: Any, *, cancelled: bool = False
    ) -> None:
        await self._forget_gid()
        await self._listener.on_download_error(error, cancelled=cancelled)

    async def _on_download_complete(self):
        await self._listener.on_download_complete()

    async def _stream_download(self, file_path):
        """Send the file now instead of queueing it for upload behind others.

        A replied file is one file, so this buys latency rather than disk space:
        the task ends with the send instead of waiting for an upload slot. The
        uploader is built here rather than before the download because
        ``_download`` calls itself again after a flood wait, and an uploader
        built up front would announce the task a second time -- and leave the
        first one holding a file nobody would ever send.
        """
        from ..upload.stream_uploader import StreamUploader

        stream = StreamUploader(self._listener, ospath.dirname(file_path))
        if not await stream.start():
            return
        await stream.submit(file_path)
        await stream.finalize()

    async def _download(self, message, path):
        try:
            download = await message.download(
                file_name=path, progress=self._on_download_progress
            )
            if self._listener.is_cancelled:
                return
        except (FloodWait, FloodPremiumWait) as f:
            LOGGER.warning(str(f))
            await sleep(flood_seconds(f))
            await self._download(message, path)
            return
        except Exception as e:
            LOGGER.error(str(e))
            await self._on_download_error(str(e))
            return
        if download is not None:
            if self._listener.stream_upload:
                await self._stream_download(download)
                return
            await self._on_download_complete()
        elif not self._listener.is_cancelled:
            await self._on_download_error("Internal error occurred")

    async def _resend_duplicate(self, message: Any, path: str, media: Any) -> None:
        """Deliver a duplicate by copying its message instead of fetching it again."""
        from ..upload.telegram_uploader import TelegramUploader

        if not self._listener.name:
            file_name = getattr(media, "file_name", None) or ""
            self._listener.name = (
                file_name.rsplit("/", 1)[-1] if file_name else "None"
            )
        self._listener.size = media.file_size
        uploader = TelegramUploader(self._listener, path)
        try:
            await uploader.copy_from_message(
                self._client, message.chat.id, message.id
            )
        except Exception as e:
            LOGGER.error(str(e))
            await self._on_download_error(str(e))

    async def add_download(self, message, path, session):
        self.session = session
        if not self.session:
            if self._listener.user_transmission and self._listener.is_super_chat:
                self.session = "user"
                client = user_session()
                message = await client.get_messages(
                    chat_id=message.chat.id, message_ids=message.id
                )
            else:
                self.session = "bot"
                client = self._listener.client
        elif self.session == "user":
            client = await get_user_client(self._listener.user_id) or TgClient.user
            if client is None:
                await self._on_download_error("User session is not available anymore!")
                return
        else:
            client = self._listener.client
        self._client = client
        media = message_media(message)

        if media is not None:
            async with global_lock:
                download = media.file_unique_id not in GLOBAL_GID

            if download:
                if not self._listener.name:
                    if hasattr(media, "file_name") and media.file_name:
                        if "/" in media.file_name:
                            self._listener.name = media.file_name.rsplit("/", 1)[-1]
                            path = path + self._listener.name
                        else:
                            self._listener.name = media.file_name
                    else:
                        self._listener.name = "None"
                else:
                    path = path + self._listener.name
                self._listener.size = media.file_size
                if refusal := task_size_refusal(self._listener):
                    await self._listener.on_download_error(refusal)
                    return
                gid = media.file_unique_id

                add_to_queue, event = await check_running_tasks(self._listener)
                if add_to_queue:
                    LOGGER.info(f"Added to Queue/Download: {self._listener.name}")
                    async with task_dict_lock:
                        task_dict[self._listener.mid] = QueueStatus(
                            self._listener, gid, "dl"
                        )
                    await self._listener.on_download_start()
                    if self._listener.multi <= 1:
                        await send_status_message(self._listener.message)
                    await event.wait()
                    message = await client.get_messages(
                        chat_id=message.chat.id, message_ids=message.id
                    )
                    if self._listener.is_cancelled:
                        async with global_lock:
                            if self._id in GLOBAL_GID:
                                GLOBAL_GID.remove(self._id)
                        return
                self._start_time = time()
                await self._on_download_start(gid, add_to_queue)
                await self._download(message, path)
            else:
                await self._resend_duplicate(message, path, media)
        else:
            await self._on_download_error(
                "No document in the replied message! Use SuperGroup incase you are trying to download with User session!"
            )

    async def cancel_task(self):
        self._listener.is_cancelled = True
        LOGGER.info(
            f"Cancelling download on user request: name: {self._listener.name} id: {self._id}"
        )
        await self._on_download_error("Stopped by user!", cancelled=True)
