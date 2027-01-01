from html import escape
from re import sub as re_sub
from time import monotonic

from aiofiles import open as aiopen
from aiofiles.os import path as aiopath
from aiofiles.os import remove

from ..helper.download.bypass_dispatcher import (
    bypass_scrape,
    is_scrape_target,
)
from ..helper.download.url_shortener_bypass import bypass_shortener_targets
from ..helper.telegram.conversation import wait_for_reply
from ..helper.telegram.message_utils import (
    delete_message,
    edit_message,
    send_file,
    send_message,
)
from ..helper.util.bot_utils import new_task, sync_to_async
from ..helper.util.exceptions import DirectDownloadLinkException

_PAGE_TIMEOUT = 120
_MAX_BYPASS_HOPS = 10


def _bypassed_text(source: str, targets: list[str], seconds: float) -> str:
    """The chat body answering a shortlink: where it came from, where it went,
    and how long the walk took."""
    return (
        f"<b>Source:</b>\n{escape(source)}\n\n"
        "<b>Destination:</b>\n"
        + "\n".join(escape(t) for t in targets)
        + f"\n\n<b>Duration:</b> {seconds:.0f}s"
    )


def _slug(title):
    s = re_sub(r"[^a-zA-Z0-9_-]+", "", title.replace(" ", "_"))[:60]
    return s or "bypass"


def _format_page_list(text, total_pages):
    """Convert user input into a pageList string for the backend.

    Accepts: '0' (all), '3' (single), '1-5' (range),
    '1,3,7' (comma-separated), or combos like '1-3,7,9-10'.
    Returns the spec string as-is for the backend, except '0' which
    expands to '1-<total_pages>'.
    """
    text = text.strip()
    if text == "0":
        return f"1-{total_pages}"
    return text


async def _ask_reply(client, message, user_id):
    """Wait for user's next text message in the same chat. Returns text or None."""
    return await wait_for_reply(client, message, user_id, _PAGE_TIMEOUT)


async def _resolve_shortlink(status, link) -> tuple[list[str], bool]:
    """Walk nested shortlinks until the gateway stops recognising them.

    A chain such as linkvertise -> ouo -> linkvertise -> mega is followed to the
    end. The bot keeps no list of shortlink domains: the gateway's unified
    endpoint answers None for a link it has no resolver for, and that is the end
    of the chain. When a later hop fails, the last URL the gateway did resolve
    is answered instead of the error, so a partially walked chain still gives
    the user something. A cycle or an over-long chain stops the same way. A
    first-hop None answers the link itself. A paste response carrying several
    URLs ends the chain and returns all of them.

    Returns (links, done). ``done`` means the user has already been answered and
    there is nothing left to scrape: either the chain ended at a plain URL, it
    failed on the first hop, or the input is not a shortlink the gateway
    recognises. ``done`` is False only when the chain ended at a thread the
    caller must keep working with.
    """
    started = monotonic()
    if is_scrape_target(link):
        return [link], False

    current = link
    seen = {link}
    while True:
        try:
            targets = await sync_to_async(bypass_shortener_targets, current)
        except DirectDownloadLinkException as e:
            if current == link:
                await edit_message(status, str(e))
                return [link], True
            await edit_message(
                status, _bypassed_text(link, [current], monotonic() - started)
            )
            return [current], True

        if targets is None:
            destination = link if current == link else current
            await edit_message(
                status, _bypassed_text(link, [destination], monotonic() - started)
            )
            return [destination], True
        if len(targets) > 1:
            await edit_message(
                status, _bypassed_text(link, targets, monotonic() - started)
            )
            return targets, True
        target = targets[0]
        if is_scrape_target(target):
            return [target], False
        if target in seen or len(seen) >= _MAX_BYPASS_HOPS:
            await edit_message(
                status, _bypassed_text(link, [target], monotonic() - started)
            )
            return [target], True

        seen.add(target)
        current = target


async def _deliver_links(message, status, title, all_links, page_list, keyword):
    """Send the scraped links as a .txt and drop the status message."""
    path = f"{_slug(title)}_links.txt"
    async with aiopen(path, "w") as f:
        await f.write("\n".join(all_links))

    caption = (
        f"<b>{title}</b>\n<b>Pages:</b> {page_list}"
        f" | <b>Links:</b> {len(all_links)}"
    )
    if keyword:
        caption += f" | <b>Filter:</b> <code>{keyword}</code>"
    await send_file(message, path, caption=caption)
    await delete_message(status)
    if await aiopath.exists(path):
        await remove(path)


@new_task
async def bypass_scrape_cmd(client, message):
    args = message.text.split(maxsplit=2)
    link = args[1] if len(args) > 1 else ""
    keyword = args[2].strip() if len(args) > 2 else ""
    if not link and (reply_to := message.reply_to_message):
        link = reply_to.text.split(maxsplit=1)[0].strip()

    if not link:
        await send_message(
            message,
            "Send a shortlink or thread URL with the command, or reply to a message "
            "with the URL.\n"
            "<code>/bypass &lt;url&gt; [filter]</code>\n\n"
            "A shortlink is answered with its target URL; a thread URL asks which "
            "pages to scrape. <code>filter</code> only applies to threads.",
        )
        return

    user_id = message.from_user.id if message.from_user else 0

    status = await send_message(message, "Bypassing link...")

    links, done = await _resolve_shortlink(status, link)
    if done:
        return
    link = links[0]

    probe_page = "1"
    await edit_message(status, "Fetching thread info...")
    try:
        title, _, total_pages = await bypass_scrape(link, probe_page, keyword)
    except DirectDownloadLinkException as e:
        await edit_message(status, str(e))
        return

    await edit_message(
        status,
        f"<b>{title}</b>\n"
        f"<b>Total pages:</b> {total_pages}\n\n"
        "Kirim halaman yang ingin di-scrape:\n"
        "<code>0</code> = semua, <code>1-10</code> = range, "
        "<code>1,5,7</code> = pilihan",
    )

    page_text = await _ask_reply(client, message, user_id)
    if page_text is None:
        await edit_message(status, "Timeout. Tidak ada halaman yang dipilih.")
        return

    page_list = _format_page_list(page_text, total_pages)
    if not page_list:
        await edit_message(status, "Halaman tidak valid.")
        return

    await edit_message(status, f"Scraping pages {page_list}...")
    try:
        title, all_links, _ = await bypass_scrape(link, page_list, keyword)
    except DirectDownloadLinkException as e:
        await edit_message(status, f"Error: {e}")
        return

    if not all_links:
        await edit_message(status, "Tidak ada link ditemukan.")
        return

    await _deliver_links(message, status, title, all_links, page_list, keyword)
