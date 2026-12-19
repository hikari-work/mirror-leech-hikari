from time import time
from typing import Any

from ... import LOGGER
from ...core.torrent_manager import TorrentManager, aria2_name
from ..util.status_utils import (
    MirrorStatus,
    get_readable_time,
    get_readable_file_size,
)


async def get_download(gid, old_info=None) -> dict[str, Any]:
    """What aria2 says about *gid* now, or the last thing it said.

    An empty blob when it has said nothing yet -- the caller below asked for a
    gid it had no previous info for, and every reader of this dict goes through
    ``.get`` with a default, so "nothing known" is a shape they already handle.
    """
    try:
        res = await TorrentManager.aria2_status(gid)
        return res or old_info or {}
    except Exception as e:
        LOGGER.error(f"{e}: Aria2c, Error while getting torrent info")
        return old_info or {}


class Aria2Status:
    def __init__(self, listener, gid, seeding=False, queued=False):
        self._gid = gid
        self._download: dict[str, Any] = {}
        self.listener = listener
        self.queued = queued
        self.start_time = 0
        self.seeding = seeding
        self.tool = "aria2"

    async def update(self):
        self._download = await get_download(self._gid, self._download)
        if self._download.get("followedBy", []):
            self._gid = self._download["followedBy"][0]
            self._download = await get_download(self._gid)

    def progress(self):
        try:
            return f"{round(int(self._download.get('completedLength', '0')) / int(self._download.get('totalLength', '0')) * 100, 2)}%"
        except Exception:
            return "0%"

    def processed_bytes(self):
        return get_readable_file_size(int(self._download.get("completedLength", "0")))

    def speed(self):
        return (
            f"{get_readable_file_size(int(self._download.get('downloadSpeed', '0')))}/s"
        )

    def name(self):
        return aria2_name(self._download)

    def size(self):
        return get_readable_file_size(int(self._download.get("totalLength", "0")))

    def eta(self):
        try:
            return get_readable_time(
                (
                    int(self._download.get("totalLength", "0"))
                    - int(self._download.get("completedLength", "0"))
                )
                / int(self._download.get("downloadSpeed", "0"))
            )
        except Exception:
            return "-"

    async def status(self):
        await self.update()
        return self.cached_status()

    def cached_status(self) -> str:
        """The status of the info ``update()`` last fetched.

        Split from ``status()`` for the same reason ``QbittorrentStatus`` splits
        it: a caller holding a batch of tasks refreshes them once, together, and
        then reads the answers off the objects instead of asking again per task.
        """
        if self._download.get("status", "") == "waiting" or self.queued:
            if self.seeding:
                return MirrorStatus.STATUS_QUEUEUP
            else:
                return MirrorStatus.STATUS_QUEUEDL
        elif self._download.get("status", "") == "paused":
            return MirrorStatus.STATUS_PAUSED
        elif self._download.get("seeder", "") == "true" and self.seeding:
            return MirrorStatus.STATUS_SEED
        else:
            return MirrorStatus.STATUS_DOWNLOAD

    def seeders_num(self):
        return self._download.get("numSeeders", 0)

    def leechers_num(self):
        return self._download.get("connections", 0)

    def uploaded_bytes(self):
        return get_readable_file_size(int(self._download.get("uploadLength", "0")))

    def seed_speed(self):
        return (
            f"{get_readable_file_size(int(self._download.get('uploadSpeed', '0')))}/s"
        )

    def ratio(self):
        try:
            return round(
                int(self._download.get("uploadLength", "0"))
                / int(self._download.get("completedLength", "0")),
                3,
            )
        except Exception:
            return 0

    def seeding_time(self):
        return get_readable_time(time() - self.start_time)

    def task(self):
        return self

    def gid(self):
        return self._gid

    def known_gid(self) -> str | None:
        """Never one: this task's gid is not settled, so it has to be asked for.

        ``update()`` follows a ``followedBy`` to a new gid -- a magnet or a
        metalink hands its download off once the metadata is in -- so the gid this
        task answers to now is only knowable from aria2. Where a qBittorrent task
        can settle a lookup by comparing hashes, this one is what the lookup
        refreshes.
        """
        return None

    async def cancel_task(self):
        self.listener.is_cancelled = True
        await self.update()
        await TorrentManager.aria2_remove(self._download)
        if self._download.get("seeder", "") == "true" and self.seeding:
            LOGGER.info(f"Cancelling Seed: {self.name()}")
            await self.listener.on_upload_error(
                f"Seeding stopped with Ratio: {self.ratio()} and Time: {self.seeding_time()}",
                cancelled=True,
            )
        else:
            if self.queued:
                LOGGER.info(f"Cancelling QueueDl: {self.name()}")
                msg = "task have been removed from queue/download"
            else:
                LOGGER.info(f"Cancelling Download: {self.name()}")
                msg = "Stopped by user!"
            await self.listener.on_download_error(msg, cancelled=True)
