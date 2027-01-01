from time import monotonic

from ... import DOWNLOAD_DIR, user_data
from ...core.config_manager import Config
from ..telegram.message_utils import chat_of, message_text
from . import (
    BatchTrackerMixin,
    MediaPipelineMixin,
    MultiLinkMixin,
    SettingsResolverMixin,
)


class TaskConfig(
    SettingsResolverMixin,
    BatchTrackerMixin,
    MediaPipelineMixin,
    MultiLinkMixin,
):
    """Per-task state + behavior, composed from four responsibility mixins.

    Subclasses (via ``TaskListener``) must set ``self.message`` and
    ``self.client`` *before* calling ``super().__init__()``.
    """

    def __init__(self):
        self.mid = getattr(self, "_forced_mid", 0) or self.message.id
        self.bulk_child = bool(getattr(self, "_forced_mid", 0))
        self.cmd_msg_id = self.message.id
        self.cmd_text = getattr(self, "_cmd_text", "") or message_text(self.message)
        self.user = self.message.from_user or self.message.sender_chat  # pyrefly: ignore[bad-assignment]
        self.user_id = self.user.id  # pyrefly: ignore[bad-assignment]
        self.user_dict = user_data.get(self.user_id, {})
        self.clone_dump_chats = {}
        self.copy_preset = ""
        self.copy_units = []
        self.stream_notices = []
        self.start_time = monotonic()
        self.dir = f"{DOWNLOAD_DIR}{self.mid}"
        self.up_dir = ""
        self.link = ""
        self.up_dest = ""
        self.tag = ""
        self.name = ""
        self.subname = ""
        self.name_sub = ""
        self.thumbnail_layout = ""
        self.folder_name = ""
        self.split_size = 0
        self.max_split_size = 0
        self.multi = 0
        self.size = 0
        self.subsize = 0
        self.proceed_count = 0
        self._alldebrid_magnet_id = 0
        self._torbox_torrent_id = 0
        self._torbox_web_id = 0
        self.configured_destination = (
            str(Config.UPLOAD_DESTINATION or "tg").strip().lower()
        )
        self.destination = self.configured_destination
        self.is_qbit = False
        self.is_ytdlp = False
        self.is_alldebrid = False
        self.is_torbox = False
        self.stream_upload = False
        self.equal_splits = False
        self.user_transmission = False
        self.hybrid_leech = False
        self.extract = False
        self.compress = False
        self.select = False
        self.select_pending = False
        self.seed = False
        self.join = False
        self.sample_video = False
        self.convert_audio = False
        self.convert_video = False
        self.screen_shots = False
        self.is_cancelled = False
        self.recovered = False
        self.force_run = False
        self.force_download = False
        self.force_upload = False
        self.is_torrent = False
        self.as_med = False
        self.as_doc = False
        self.is_file = False
        self.bot_trans = False
        self.user_trans = False
        self.is_rss = getattr(self.message, "_rss_trigger", False)
        self.progress = True
        self.ffmpeg_cmds = None
        self.chat_thread_id = None
        self.subproc = None
        self.thumb = ""
        self.excluded_extensions = []
        self.included_extensions = []
        self.files_to_proceed = []
        chat_type = chat_of(self.message).type
        self.is_super_chat = chat_type is not None and chat_type.name in [
            "SUPERGROUP",
            "CHANNEL",
            "FORUM",
        ]
