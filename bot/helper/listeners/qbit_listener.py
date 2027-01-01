from aiofiles.os import remove, path as aiopath
from asyncio import sleep, TimeoutError
from time import time
from typing import Any
from aiohttp.client_exceptions import ClientError
from aioqbt.exc import AQError

from ... import (
    task_dict,
    task_dict_lock,
    intervals,
    qb_torrents,
    qb_listener_lock,
    LOGGER,
)
from ...core.config_manager import Config
from ...core.torrent_manager import TorrentManager
from ..util.bot_utils import new_task
from ..util.files_utils import clean_unwanted
from ..util.status_utils import get_readable_time, get_task_by_gid
from ..util.task_manager import task_size_refusal
from ..progress.qbit_status import QbittorrentStatus
from ..telegram.message_utils import update_status_message


async def _remove_torrent(hash_, tag):
    await TorrentManager.qbittorrent.torrents.delete([hash_], True)
    async with qb_listener_lock:
        if tag in qb_torrents:
            del qb_torrents[tag]
    await TorrentManager.qbittorrent.torrents.delete_tags([tag])


@new_task
async def _on_dead_torrent(tor: Any) -> None:
    task = await get_task_by_gid(tor.hash[:12])
    magnet = getattr(tor, "magnet_uri", "") or ""
    if task is None or not magnet:
        await _on_download_error("Dead Torrent!", tor)
        return
    async with qb_listener_lock:
        qb_torrents.pop(tor.tags[0], None)
    await _remove_torrent(tor.hash, tor.tags[0])
    from ..download.pikpak_download import fallback_dead_torrent

    failure = await fallback_dead_torrent(
        task.listener, magnet, tor.hash[:12]
    )
    if failure is not None:
        await task.listener.on_download_error(
            f"Dead Torrent! PikPak fallback failed: {failure}"
        )


@new_task
async def _on_download_error(err, tor, button=None):
    LOGGER.info(f"Cancelling Download: {tor.name}")
    ext_hash = tor.hash
    if task := await get_task_by_gid(ext_hash[:12]):
        await task.listener.on_download_error(err, button)
    await TorrentManager.qbittorrent.torrents.stop([ext_hash])
    await sleep(0.3)
    await _remove_torrent(ext_hash, tor.tags[0])


@new_task
async def _on_seed_finish(tor):
    ext_hash = tor.hash
    LOGGER.info(f"Cancelling Seed: {tor.name}")
    if task := await get_task_by_gid(ext_hash[:12]):
        msg = f"Seeding stopped with Ratio: {round(tor.ratio, 3)} and Time: {get_readable_time(int(tor.seeding_time.total_seconds() or "0"))}"
        await task.listener.on_upload_error(msg)
    await _remove_torrent(ext_hash, tor.tags[0])


@new_task
@new_task
async def _on_download_complete(tor):
    ext_hash = tor.hash
    tag = tor.tags[0]
    if task := await get_task_by_gid(ext_hash[:12]):
        if not task.listener.seed:
            await TorrentManager.qbittorrent.torrents.stop([ext_hash])
        if task.listener.select:
            await clean_unwanted(task.listener.dir)
            path = tor.content_path.rsplit("/", 1)[0]
            res = await TorrentManager.qbittorrent.torrents.files(ext_hash)
            for f in res:
                if f.priority == 0 and await aiopath.exists(f"{path}/{f.name}"):
                    try:
                        await remove(f"{path}/{f.name}")
                    except Exception:
                        pass
        await task.listener.on_download_complete()
        if intervals["stopAll"]:
            return
        if task.listener.seed and not task.listener.is_cancelled:
            async with task_dict_lock:
                if task.listener.mid in task_dict:
                    removed = False
                    task_dict[task.listener.mid] = QbittorrentStatus(
                        task.listener, True
                    )
                else:
                    removed = True
            if removed:
                await _remove_torrent(ext_hash, tag)
                return
            async with qb_listener_lock:
                if tag in qb_torrents:
                    qb_torrents[tag]["seeding"] = True
                else:
                    return
            await update_status_message(task.listener.message.chat.id)
            LOGGER.info(f"Seeding started: {tor.name} - Hash: {ext_hash}")
        else:
            await _remove_torrent(ext_hash, tag)
    else:
        await _remove_torrent(ext_hash, tag)


@new_task
async def _qb_listener():
    while True:
        async with qb_listener_lock:
            try:
                torrents = await TorrentManager.qbittorrent.torrents.info()
                if len(torrents) == 0:
                    intervals["qb"] = ""
                    break
                for tor_info in torrents:
                    tag = tor_info.tags[0]
                    if tag not in qb_torrents:
                        continue
                    async with task_dict_lock:
                        status = task_dict.get(int(tag)) if tag.isdigit() else None
                    if (
                        status is not None
                        and not status.listener.select_pending
                        and (
                            refusal := task_size_refusal(
                                status.listener, tor_info.size or 0
                            )
                        )
                    ):
                        LOGGER.info(f"Cancelling oversized torrent: {tor_info.name}")
                        await _on_download_error(refusal, tor_info)
                        continue
                    state = tor_info.state
                    if state == "metaDL":
                        qb_torrents[tag]["stalled_time"] = time()
                        if (
                            Config.TORRENT_TIMEOUT
                            and time() - qb_torrents[tag]["start_time"]
                            >= Config.TORRENT_TIMEOUT
                        ):
                            await _on_dead_torrent(tor_info)
                        else:
                            await TorrentManager.qbittorrent.torrents.reannounce(
                                [tor_info.hash]
                            )
                    elif state == "downloading":
                        qb_torrents[tag]["stalled_time"] = time()
                    elif state == "stalledDL":
                        if (
                            not qb_torrents[tag]["rechecked"]
                            and 0.99989999999999999 < tor_info.progress < 1
                        ):
                            msg = f"Force recheck - Name: {tor_info.name} Hash: "
                            msg += f"{tor_info.hash} Downloaded Bytes: {tor_info.downloaded} "
                            msg += f"Size: {tor_info.size} Total Size: {tor_info.total_size}"
                            LOGGER.warning(msg)
                            await TorrentManager.qbittorrent.torrents.recheck(
                                [tor_info.hash]
                            )
                            qb_torrents[tag]["rechecked"] = True
                        elif (
                            Config.TORRENT_TIMEOUT
                            and time() - qb_torrents[tag]["stalled_time"]
                            >= Config.TORRENT_TIMEOUT
                        ):
                            await _on_dead_torrent(tor_info)
                        else:
                            await TorrentManager.qbittorrent.torrents.reannounce(
                                [tor_info.hash]
                            )
                    elif state == "missingFiles":
                        await TorrentManager.qbittorrent.torrents.recheck(
                            [tor_info.hash]
                        )
                    elif state == "error":
                        await _on_download_error(
                            "No enough space for this torrent on device", tor_info
                        )
                    elif (
                        int(tor_info.completion_on.timestamp()) != -1
                        and not qb_torrents[tag]["uploaded"]
                    ):
                        qb_torrents[tag]["uploaded"] = True
                        await _on_download_complete(tor_info)
                    elif (
                        state in ["stoppedUP", "stoppedDL"]
                        and qb_torrents[tag]["seeding"]
                    ):
                        qb_torrents[tag]["seeding"] = False
                        await _on_seed_finish(tor_info)
                        await sleep(0.5)
            except (ClientError, TimeoutError, Exception, AQError) as e:
                LOGGER.error(str(e))
        await sleep(3)


async def on_download_start(tag):
    async with qb_listener_lock:
        qb_torrents[tag] = {
            "start_time": time(),
            "stalled_time": time(),
            "rechecked": False,
            "uploaded": False,
            "seeding": False,
        }
        if not intervals["qb"]:
            intervals["qb"] = await _qb_listener()
