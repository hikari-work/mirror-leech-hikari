from asyncio import gather, Semaphore, sleep, TimeoutError
from aiohttp.client_exceptions import ClientError
from os import path as ospath

from aiofiles import open as aiopen
from aiofiles.os import remove, path as aiopath

from ... import LOGGER
from ...core.torrent_manager import TorrentManager, aria2_name
from ..util.bot_utils import sync_to_async

# How many times one file is re-minted and re-fetched after the CDN answered its
# dlink with Terabox's anti-bot JSON instead of the file.
_GATE_RETRIES = 3
_GATE_MAX_BYTES = 4096


async def _gate_document(path: str) -> bool:
    """Whether a finished download is Terabox's anti-bot JSON, not the file.

    Decided by size first: the gate document is ~114 bytes and no real media is.
    """
    from ..download.direct_link_generators.hosts.terabox import terabox_gate_body

    if await aiopath.getsize(path) > _GATE_MAX_BYTES:
        return False
    async with aiopen(path, "rb") as f:
        return terabox_gate_body(await f.read(_GATE_MAX_BYTES))


async def _gate_left_by_a_finished_download(path: str) -> bool:
    """Whether a finished download is the gate document, and drop it if so.

    Two ways the junk gets here: aria2 answered this fetch with it, or a run
    that was interrupted after the same happened left it on disk. Both want the
    file gone and re-fetched, never returned.
    """
    if not await _gate_document(path):
        return False
    await remove(path)
    return True


class DirectListener:
    def __init__(self, path, listener, a2c_opt, lazy=""):
        self.listener = listener
        self._path = path
        self._a2c_opt = a2c_opt
        self._proc_bytes = 0
        self._failed = 0
        self.download_task = None
        # gid -> last tellStatus result of each download currently running, so
        # the progress aggregate and cancellation cover the whole parallel batch
        # rather than whichever download was polled last.
        self._active: dict[str, dict] = {}
        self.name = self.listener.name
        # Which host's resolver turns each entry's page URL into a signed CDN
        # link, or "" when the entries already carry final links. Named rather
        # than boolean because several hosts list lazily now, and each mints
        # its links its own way -- see ``_resolve_entry``.
        self._lazy = lazy
        # Path -> gid for every download aria2 is still running, filled only in
        # resume mode -- see ``adopt_running``.
        self._live: dict[str, str] = {}
        # Relative paths a previous run of this task already delivered, filled
        # only in resume mode -- see ``adopt_running``.
        self._delivered: set[str] = set()
        # Whether this run is picking a previous one back up. It widens what
        # ``_download_one`` is allowed to skip: a complete file on disk is
        # something to leave alone when resuming, and something to fetch when
        # the same album is asked for a second time.
        self._resume = False

    @property
    def processed_bytes(self):
        return self._proc_bytes + sum(
            int(task.get("completedLength", "0")) for task in self._active.values()
        )

    @property
    def speed(self):
        return sum(int(task.get("downloadSpeed", "0")) for task in self._active.values())

    async def adopt_running(self) -> None:
        """Pick up the aria2 downloads a restart left behind.

        The engine is a daemon and never stopped, so the files this task was
        pulling are still coming down; what died with the bot was only the
        process that knew which task they belonged to. Matching on the path each
        download is writing is what reconnects the two -- the gid is not a
        handle that survives, and aria2 has no tag to hang a task id on.

        One ``tellActive``/``tellWaiting`` pair covers the whole album, which is
        what makes this affordable for a task of several hundred files.
        """
        from ..storage.db_handler import database

        self._resume = True
        for download in await TorrentManager.unfinished():
            gid = download.get("gid", "")
            for entry in download.get("files", []):
                if path := entry.get("path", ""):
                    self._live[path] = gid
        # And what the previous run had already *sent*. A streamed file is
        # deleted the moment it goes out, so it is missing from disk for a
        # reason that has nothing to do with a failed download, and fetching it
        # again would send the user a second copy of something they have. The
        # checkpoints are keyed by the path the file was fetched to, which is
        # the coordinate this loop works in.
        self._delivered = {
            row["relpath"]
            for row in await database.get_uploaded_files(self.listener.mid)
        }

    async def _download_one(self, content):
        """Download a single content entry. Returns file path on success, None on failure."""
        # A per-entry options copy: the shared template must stay untouched
        # because several entries download at once and would otherwise stomp on
        # each other's dir/out.
        a2c_opt = dict(self._a2c_opt)
        if content["path"]:
            a2c_opt["dir"] = f"{self._path}/{content['path']}"
        else:
            a2c_opt["dir"] = self._path
        filename = content["filename"]
        a2c_opt["out"] = filename
        if entry_headers := content.get("headers"):
            existing = a2c_opt.get("header", [])
            a2c_opt["header"] = [*existing, *entry_headers]
        target = ospath.join(a2c_opt["dir"], filename)
        if gid := self._live.pop(target, ""):
            # Already coming down: poll the download that is already running
            # rather than adding a second one for the same file.
            LOGGER.info(f"Resuming aria2 download {filename} on gid {gid}")
            return await self._await_download(gid, target)
        if self._resume and ospath.relpath(target, self._path) in self._delivered:
            # Sent by the run this one continues, and deleted straight after --
            # which is what a stream does with every file it delivers, and is
            # why the path is missing rather than merely incomplete. Its message
            # is already in the report, read back from the same checkpoints.
            LOGGER.info(f"Already sent, skipping: {target}")
            return target
        if self._resume and await self._is_complete(target):
            # Finished by the run this one is resuming, and still on disk
            # because nothing swept it. Adding it again would only make aria2
            # rename the good copy out of the way -- ``--allow-overwrite`` and
            # ``--auto-file-renaming`` between them. Unless what it finished on
            # was the anti-bot document: that is junk from a run that died before
            # it could be looked at, and it falls through to a fetch.
            if not await _gate_left_by_a_finished_download(target):
                LOGGER.info(f"Already downloaded, skipping: {target}")
                return target
        for attempt in range(_GATE_RETRIES + 1):
            try:
                gid = await TorrentManager.aria2.addUri(
                    uris=[content["url"]], options=a2c_opt, position=0
                )
            except (TimeoutError, ClientError, Exception) as e:
                self._failed += 1
                LOGGER.error(f"Unable to download {filename} due to: {e}")
                return None
            file_path = await self._await_download(gid, target)
            if file_path is None:
                return None
            # A 200 carrying Terabox's anti-bot JSON: aria2 called it complete and
            # the junk would be uploaded as the video. Drop it, re-mint and fetch
            # again.
            if not await _gate_left_by_a_finished_download(file_path):
                return file_path
            refreshed = None
            if source := content.get("source"):
                if attempt < _GATE_RETRIES:
                    from ..download.direct_link_generators.hosts.terabox import (
                        terabox_refresh,
                    )

                    refreshed = await sync_to_async(terabox_refresh, source, filename)
            if not refreshed:
                self._failed += 1
                LOGGER.error(f"Unable to download {filename}: terabox need verify")
                return None
            # Logged only once a re-mint happened, so the count never reads past
            # its own total on the last attempt.
            LOGGER.warning(
                f"Terabox: {filename} came back as the anti-bot gate; "
                f"re-minted [{attempt + 1}/{_GATE_RETRIES}]"
            )
            content["url"], header = refreshed
            a2c_opt["header"] = [*header, *(content.get("headers") or [])]

    @staticmethod
    async def _is_complete(target: str) -> bool:
        """Whether *target* is a finished file rather than one still arriving.

        aria2 leaves a ``.aria2`` control file beside anything it has not
        finished, and with ``--continue=true`` it picks the bytes up from there.
        A file without one is what the last run left behind complete.
        """
        return await aiopath.exists(target) and not await aiopath.exists(
            f"{target}.aria2"
        )

    async def _await_download(self, gid, target):
        """Wait out one aria2 download and answer the path it produced."""
        download_task = await TorrentManager.aria2.tellStatus(gid)
        self._active[gid] = download_task
        self.download_task = download_task
        while True:
            if self.listener.is_cancelled:
                await TorrentManager.aria2_remove(download_task)
                self._active.pop(gid, None)
                return None
            download_task = await TorrentManager.aria2.tellStatus(gid)
            self._active[gid] = download_task
            self.download_task = download_task
            if error_message := download_task.get("errorMessage"):
                self._failed += 1
                LOGGER.error(
                    f"Unable to download {aria2_name(download_task)} due to: {error_message}"
                )
                await TorrentManager.aria2_remove(download_task)
                self._active.pop(gid, None)
                return None
            elif download_task.get("status", "") == "complete":
                self._proc_bytes += int(download_task.get("totalLength", "0"))
                await TorrentManager.aria2_remove(download_task)
                self._active.pop(gid, None)
                return target
            await sleep(1)

    async def download(self, contents):
        self.is_downloading = True
        if self.listener.stream_upload:
            await self._download_stream(contents)
        else:
            await self._download_batch(contents)

    async def _download_batch(self, contents):
        """Download the batch a few files at a time, then on_download_complete.

        A Terabox dlink is throttled per file, not per session, so pulling one
        file at a time tops out at the CDN's single-stream cap. Four at once
        multiplies the throughput without tripping the account's rate limit.
        """
        total = len(contents)
        # An album is hundreds of files and its links live long enough to be
        # worth resolving together, a few at a time. The other lazy hosts mint
        # expiring links, so theirs are resolved per file in the loop below.
        resolve_all = self._lazy == "bunkr"
        if resolve_all:
            contents = await self._resolve_all_bunkr(contents)
            if not contents:
                await self.listener.on_download_error(
                    "All Bunkr files failed to resolve!"
                )
                return

        sem = Semaphore(4)

        async def run(content):
            async with sem:
                if self.listener.is_cancelled:
                    return
                if self._lazy and not resolve_all:
                    content = await self._resolve_entry(content)
                    if content is None:
                        return
                await self._download_one(content)

        await gather(*(run(content) for content in contents))
        if self.listener.is_cancelled:
            return
        # Counted against the album, not against what survived resolving: the
        # files dropped there are failures too, and comparing with the shrunken
        # list reported a whole album of failures as a completed download.
        if self._failed == total:
            await self.listener.on_download_error("All files are failed to download!")
            return
        await self.listener.on_download_complete()

    async def _download_stream(self, contents):
        """Stream mode: each file is uploaded while the next one downloads.

        Disk usage stays at the file being sent plus the one being fetched.
        Lazy host URLs are resolved (one at a time) to avoid stale signed CDN
        links. The uploader itself lives in ``StreamUploader``, which also
        clears the flags streaming cannot honour and reports them in the task's
        message -- and which is why this task never calls
        ``on_download_complete``: that is the switch back into the queued,
        upload-at-the-end pipeline.
        """
        from ..upload.stream_uploader import StreamUploader

        stream = StreamUploader(self.listener, self._path)
        if not await stream.start():
            return

        total = len(contents)
        try:
            for content in contents:
                if self.listener.is_cancelled:
                    break

                if self._lazy:
                    content = await self._resolve_entry(content)
                    if content is None:
                        continue

                file_path = await self._download_one(content)
                if file_path is None:
                    continue
                await stream.submit(file_path)
        finally:
            self.download_task = None
            # in a finally so a cancellation, or the SystemExit a progress hook
            # can raise, still hands the uploader back what it was sent
            await stream.drain()

        if self.listener.is_cancelled:
            return
        if self._failed == total:
            await self.listener.on_download_error("All files are failed to download!")
            return
        await stream.finalize()

    async def _resolve_entry(self, content):
        """Turn one entry's page URL into the signed CDN link to fetch.

        Each host mints its links its own way, so the resolver is picked by the
        name the handler left on the task. A resolve that comes back empty is
        counted as a failure and the entry is skipped: one dead video must not
        cost the rest of the listing.
        """
        if self._lazy == "bunkr":
            return await self._resolve_one_bunkr(content)

        from ..download.direct_link_generators import LAZY_RESOLVERS

        resolver = LAZY_RESOLVERS.get(self._lazy)
        url = await resolver(content["url"]) if resolver else ""
        if url:
            content["url"] = url
            return content
        self._failed += 1
        LOGGER.error(f"{self._lazy}: failed to resolve {content['filename']}")
        return None

    async def _resolve_one_bunkr(self, content):
        """Lazily resolve a single bunkr file URL just before download."""
        from ..download.direct_link_generators.hosts.bunkr import (
            bunkr_resolve_download,
        )

        dl_url, filename, file_size = await bunkr_resolve_download(content["url"])
        if dl_url:
            content["url"] = dl_url
            if filename:
                content["filename"] = filename
            return content
        self._failed += 1
        LOGGER.error(f"Bunkr: failed to resolve {content['filename']}")
        return None

    async def _resolve_all_bunkr(self, contents):
        """Resolve all bunkr file URLs, return the ones that resolved.

        The resolves share one connection pool and run a few at a time: an
        album is hundreds of files, and asking for all of them at once is what
        made the gateway answer a large album with errors on every file.
        """
        from ..download.direct_link_generators.hosts.bunkr import (
            bunkr_resolve_many,
        )

        results = await bunkr_resolve_many([c["url"] for c in contents])

        resolved = []
        for content, (dl_url, filename, _size) in zip(contents, results):
            if not dl_url:
                self._failed += 1
                LOGGER.error(f"Bunkr: failed to resolve {content['filename']}")
                continue
            content["url"] = dl_url
            if filename:
                content["filename"] = filename
            resolved.append(content)

        failed = len(contents) - len(resolved)
        if failed:
            LOGGER.warning(f"Bunkr: {failed}/{len(contents)} files failed to resolve")
        return resolved

    async def cancel_task(self):
        self.listener.is_cancelled = True
        LOGGER.info(f"Cancelling Download: {self.listener.name}")
        await self.listener.on_download_error("Download Cancelled by User!")
        for download in list(self._active.values()):
            await TorrentManager.aria2_remove(download)
        self._active.clear()
