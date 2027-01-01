"""What a mixin in this package may assume about the object it lives in.

The four mixins here are pieces of one object, not four independent ones:
``TaskConfig`` composes them, and each reads state that a sibling -- or
``TaskListener`` above them -- owns. That works at runtime because the composed
instance really does carry every attribute by the time a mixin runs. Read one
mixin on its own, though, and those reads have no visible source: 36 attributes
and 3 methods arriving from nowhere, their types knowable only by grepping the
other three files and the two classes above them.

``TaskConfigHost`` writes that contract down. It is deliberately inert -- no
values, no method bodies, no ``__init__`` -- so composing it changes nothing at
runtime; every attribute is still assigned exactly where it was before. What it
buys is that the assumption each mixin makes about its host is now stated in one
place, and a checker (or a reader) can tell whether a given ``self.x`` is part of
the shared surface or a typo.

A ``Protocol`` would be the usual reach here, but it describes objects seen from
*outside*. The problem is the opposite one: code *inside* a mixin needs to know
what ``self`` has, and only a real base class gives ``self`` that type. Nothing
is checked structurally against this, so a plain class is the honest choice.

Owner of each attribute is noted below, because "where is this set?" is the
question this file exists to answer.
"""

from asyncio.subprocess import Process
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from pyrogram import Client
from pyrogram.types import Chat, Message, User


class SameDirGroup(TypedDict):
    """One ``-m`` folder and the tasks that will merge their files into it.

    Three files share this record -- the dispatcher creates it, ``MultiLinkMixin``
    keeps its count, ``TaskListener`` drains it -- and none of them said what it
    holds. ``stage`` is absent until the first sibling to get there names the
    directory, which is why it is ``NotRequired`` rather than ``str``.
    """

    total: int
    """Siblings still expected to contribute; the last one out does the upload."""
    tasks: set[int]
    """The mids that have registered so far."""
    stage: NotRequired[str]
    """The shared directory the siblings move their files into."""


class TaskConfigHost:
    """The shared attribute surface of a composed ``TaskConfig``.

    Annotation-only: subclasses assign these, this class never does.
    """

    client: Client
    message: Message
    multi_tag: str | None
    bulk: list[str]
    same_dir: dict[str, SameDirGroup]

    mid: int
    bulk_child: bool
    user: User | Chat
    user_id: int
    user_dict: dict[str, Any]
    tag: str

    dir: str
    up_dir: str
    link: str
    name: str
    folder_name: str
    copy_preset: str
    copy_units: list[dict[str, Any]]
    thumb: str
    up_dest: str | int
    chat_thread_id: int | str | None
    name_sub: str | list[list[str]]

    size: int
    split_size: str | int
    max_split_size: int
    multi: int

    is_qbit: bool
    is_ytdlp: bool
    is_super_chat: bool
    destination: str
    configured_destination: str

    subproc: Process | None
    is_cancelled: bool
    recovered: bool
    select_pending: bool

    equal_splits: bool

    extract: str | bool
    compress: str | bool
    screen_shots: str | bool
    sample_video: str | bool

    convert_audio: str | bool
    convert_video: str | bool

    ffmpeg_cmds: set[Any] | list[Any] | None

    as_doc: bool
    as_med: bool
    bot_trans: bool
    user_trans: bool

    if TYPE_CHECKING:

        def _batch(self) -> dict[str, Any] | None: ...

        async def _record(
            self,
            *,
            done: int = 0,
            error: Any = None,
            result: Any = None,
        ) -> None: ...

        async def remove_from_same_dir(self) -> None: ...
