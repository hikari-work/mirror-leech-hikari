"""What a task's uploads leave behind, and how copies reach several chats.

Two jobs share this file because they share a vocabulary. ``fan_out`` is the
loop that sends one message -- or one album -- to every extra destination a
task named; it used to live inside ``TelegramUploader`` where only a running
task could reach it. The unit records are the other job: what a finished task
uploaded, written down so ``/copy`` can replay it without downloading
anything again.

A *unit* is one copy command's worth of messages, in the order the task sent
them: a ``single`` unit is one message -- ``copy_message`` replays it, and the
``send_*`` method matching its ``kind`` is the fallback should the message be
gone -- and a ``group`` unit is one album -- ``copy_media_group`` replays it,
with a ``send_media_group`` of ``InputMedia`` built from the ``file_id`` list
as the fallback. The ``file_id`` fallback is second choice on purpose: the
``file_reference`` inside a ``file_id`` expires within hours to days, so the
coordinates of the original message are the durable half and the ``file_id``
only ever buys the record a little more time. ``copy_unit`` is the replay
itself: the same fan-out, pointed at a record instead of a running task.
"""

from __future__ import annotations

from logging import getLogger
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Annotation only: importing the pacer for real would tie this module to
    # the upload package, whose uploader is the one importing this file.
    from ..upload.flood_pacer import FloodPacer

LOGGER = getLogger(__name__)

MAX_TASK_RECORDS = 200
"""Finished tasks remembered per user. Older ones stop being copyable."""


async def fan_out(
    pacer: FloodPacer,
    targets: dict[tuple[Any, Any], dict[str, Any]],
    copy: Any,
    from_chat_id: int,
    message_id: int,
    *,
    guarded: bool = True,
) -> None:
    """Copy one album, or one message, to every *targets* chat.

    A topic is addressed with ``message_thread_id`` rather than by replying
    into it: the reply only lands in the right topic by inheriting it from
    the message it answers, which is one deletion away from being wrong.

    One unreachable dump chat is not the others' problem, so a failure --
    including a send that never reached telegram -- moves on to the next.

    ``guarded=False`` is for a callable that already paces and guards each of
    its own stages, as ``copy_unit`` does: guarding it here as well would
    restart the whole stage chain -- the duplicate send the pacer exists to
    avoid.
    """
    for (ch, thread_id), ch_data in list(targets.items()):
        try:
            kwargs = {
                "chat_id": ch,
                "from_chat_id": from_chat_id,
                "message_id": message_id,
                "disable_notification": True,
                "message_thread_id": thread_id,
                "reply_to_message_id": ch_data["last_sent_msg"],
            }
            res = await (
                pacer.guard(copy, **kwargs) if guarded else copy(**kwargs)
            )
            if res is None:
                continue
            # An album answers with every message it became, a single copy
            # with the one; the chain hangs off the last of them either way.
            ch_data["last_sent_msg"] = res[-1].id if isinstance(res, list) else res.id
        except Exception as e:
            LOGGER.error(f"Can't copy message to clone dump chat: {ch}. Error: {e}")


def _media_entry(msg: Any) -> dict[str, Any] | None:
    """One sent message as a ``{kind, file_id, caption}`` fallback entry."""
    for kind, media in (
        ("document", msg.document),
        ("video", msg.video),
        ("audio", msg.audio),
        ("photo", msg.photo),
    ):
        if media is not None:
            return {
                "kind": kind,
                "file_id": media.file_id,
                "caption": msg.caption or "",
            }
    return None


def single_unit(msg: Any) -> dict[str, Any] | None:
    """One sent message as a copy unit, or None for one with no media in it."""
    entry = _media_entry(msg)
    if entry is None:
        return None
    return {"mode": "single", "chat": msg.chat.id, "msg": msg.id, "media": [entry]}


def group_unit(sent: list[Any]) -> dict[str, Any]:
    """One sent album as a copy unit, anchored on its last message.

    Any member of the album works for ``copy_media_group``; the last is the
    one the reply chain already hangs under, so it is the one already at
    hand in the caller.
    """
    last = sent[-1]
    media = [entry for msg in sent if (entry := _media_entry(msg)) is not None]
    return {"mode": "group", "chat": last.chat.id, "msg": last.id, "media": media}


def strike(units: list[dict[str, Any]], carried: set[tuple[int, int]]) -> None:
    """Drop the single units whose messages an album took away.

    The album replaces the messages it absorbed, and they are about to be
    deleted -- copying them one at a time later would double everything the
    album already carries.
    """
    units[:] = [
        unit
        for unit in units
        if unit["mode"] != "single" or (unit["chat"], unit["msg"]) not in carried
    ]


def record(units: list[dict[str, Any]], unit: dict[str, Any] | None) -> None:
    """Append one unit, if there is one.

    A task has no cap of its own: the old thousand-unit limit silently left
    the tail of a large batch unrecorded, and /copy then replayed a fifth of
    it. What still bounds the store is ``MAX_TASK_RECORDS``, the number of
    finished tasks kept per user.
    """
    if unit is None:
        return
    units.append(unit)


async def copy_unit(
    pacer: FloodPacer,
    targets: dict[tuple[Any, Any], dict[str, Any]],
    unit: dict[str, Any],
    client: Any,
) -> dict[tuple[Any, Any], str]:
    """Send one recorded *unit* to every *targets* chat.

    Returns one error string per chat the unit did not reach, keyed like
    *targets*; a chat missing from the answer got the unit. ``fan_out`` chains
    the replies and keeps one chat's failure from stopping the others; the
    callable handed to it does the pacing and adds the two things /copy needs
    on top -- the ``file_id`` fallback for a message telegram no longer has,
    and a note of which chat ended up with nothing.

    *client* is a parameter for the same reason ``copy`` is one for
    ``fan_out``: keeping this module free of bot imports is what lets the
    stub-based tests load it from the real path.

    Each stage -- the coordinates, then the ``file_id`` fallback -- is paced
    and guarded on its own, once per target. A flood on the fallback therefore
    retries only the fallback, and never re-sends what the primary already
    delivered.
    """
    errors: dict[tuple[Any, Any], str] = {}

    async def copy(**kwargs: Any) -> Any:
        # A FloodWait is "slow down", not "the message is gone" -- handing it
        # to the fallback would send duplicates once the wait clears, so it
        # travels on to the pacer instead.
        from pyrogram.errors import FloodPremiumWait, FloodWait

        chat_id = kwargs["chat_id"]
        key = (chat_id, kwargs["message_thread_id"])
        try:
            await pacer.pace()
            return await pacer.guard(_from_coordinates, client, unit, kwargs)
        except (FloodWait, FloodPremiumWait):
            raise
        except (TimeoutError, OSError) as e:
            # The send may have reached telegram before the connection did
            # not answer: retrying or falling back would duplicate it.
            errors[key] = str(e)
            return None
        except Exception as e:
            try:
                await pacer.pace()
                return await pacer.guard(_from_file_ids, client, unit, kwargs)
            except (FloodWait, FloodPremiumWait):
                raise
            except Exception as fallback:
                errors[key] = f"{e} / {fallback}"
                return None

    await fan_out(
        pacer, targets, copy, unit["chat"], unit["msg"], guarded=False
    )
    return errors


async def _from_coordinates(client: Any, unit: dict[str, Any], kwargs: Any) -> Any:
    """Copy the unit from the message it still is -- the primary path."""
    if unit["mode"] == "group":
        return await client.copy_media_group(**kwargs)
    return await client.copy_message(**kwargs)


async def _from_file_ids(client: Any, unit: dict[str, Any], kwargs: Any) -> Any:
    """Send the unit from its recorded ``file_id`` list -- the fallback.

    The ids age out within hours to days, which is why this is the second
    choice and not the first; an expired one raises, and the caller reports
    both errors rather than sending nothing silently.
    """
    # The senders take where-to-send arguments, not the where-it-came-from
    # ones the coordinate path needed, so the kwargs are rebuilt here.
    where = {
        key: value
        for key, value in kwargs.items()
        if key
        in (
            "chat_id",
            "disable_notification",
            "message_thread_id",
            "reply_to_message_id",
        )
    }
    if unit["mode"] == "group":
        return await client.send_media_group(
            media=[_input_media(entry) for entry in unit["media"]], **where
        )
    entry = unit["media"][0]
    send = getattr(client, f"send_{entry['kind']}")
    return await send(
        **{entry["kind"]: entry["file_id"], "caption": entry["caption"], **where}
    )


def _input_media(entry: dict[str, Any]) -> Any:
    """One fallback entry as the ``InputMedia`` a media-group send wants."""
    # Imported here rather than at the top for the same reason as everywhere
    # else in this module: the stub-based tests replace pyrogram wholesale.
    from pyrogram.types import (
        InputMediaAudio,
        InputMediaDocument,
        InputMediaPhoto,
        InputMediaVideo,
    )

    kinds = {
        "document": InputMediaDocument,
        "video": InputMediaVideo,
        "audio": InputMediaAudio,
        "photo": InputMediaPhoto,
    }
    return kinds[entry["kind"]](media=entry["file_id"], caption=entry["caption"])
