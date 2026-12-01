from importlib import import_module
from ast import literal_eval
from os import getenv
from typing import Any

from bot import LOGGER


class Config:
    ALLDEBRID_API_KEY = ""
    TORBOX_API_KEY = ""
    AS_DOCUMENT = False
    AUTHORIZED_CHATS = ""
    BASE_URL = ""
    BASE_URL_PORT = 80
    BOT_TOKEN = ""
    CMD_SUFFIX = ""
    CLONE_DUMP_CHATS = ""
    DATABASE_URL = ""
    DATABASE_NAME = "mltb"
    EQUAL_SPLITS = False
    EXCLUDED_EXTENSIONS = ""
    INCLUDED_EXTENSIONS = ""
    FFMPEG_CMDS = {}
    FILELION_API = ""
    FILES_LINKS = False
    INCOMPLETE_TASK_NOTIFIER = False
    LEECH_DUMP_CHAT = ""
    LEECH_FILENAME_PREFIX = ""
    LEECH_SPLIT_SIZE = 2097152000
    MEDIA_GROUP = False
    # Mega encrypts every file client-side, so the bot decrypts the stream as it
    # downloads. Mega also meters anonymous downloads per IP, so the traffic
    # goes through WARP's SOCKS5 proxy and the tunnel is restarted for a fresh
    # IP whenever Mega reports the quota spent.
    WARP_ENABLED = True
    WARP_PROXY_PORT = 40000
    # Gateway configuration for scrapers and resolvers
    GATEWAY_URL = "https://api.piyann.my.id"
    GATEWAY_TOKEN = ""
    # Egress proxy for PikPak CDN traffic, e.g. http://user:pass@host:port.
    # PikPak throttles this bot's region to ~0.4 MB/s; a proxy in the account's
    # region is ~10x. Empty keeps the direct path.
    PIKPAK_PROXY = ""
    # Terabox ndus session cookie value, without the "ndus=" prefix. Passed to
    # the gateway as the ``ndus`` query param so dlinks are minted against this
    # session and the bot fetches them straight from the CDN (no relay). Empty
    # means the gateway's own cookie pool is used and the bot still relies on the
    # ``download.cookie`` it returns.
    TERABOX_NDUS = ""
    # An explicit proxy for Mega traffic, overriding WARP's own listener.
    MEGA_PROXY_URL = ""
    # Ranged connections per file. Mega tolerates a handful; too many is what
    # walks into a rate limit.
    MEGA_CONNECTIONS = 4
    # How many times one file may rotate the egress IP before giving up.
    MEGA_MAX_RESTARTS = 3
    HYBRID_LEECH = False
    NAME_SUBSTITUTE = r""
    OWNER_ID = 0
    QUEUE_ALL = 0
    QUEUE_DOWNLOAD = 0
    QUEUE_UPLOAD = 0
    # Most tasks (downloading, uploading or queued) one non-owner user may hold
    # at once. A user may keep adding up to this many; the next task over it is
    # rejected with a message, not queued. 0 disables the cap; the owner is
    # never capped.
    USER_QUEUE_MAX = 0
    # What those tasks may add up to, written the way a person would say it:
    # "100GB", "1TB", "500MB". A plain number counts as bytes. The two values
    # bound the same queue from both sides: a user may hold up to
    # USER_QUEUE_MAX tasks *and* up to this many bytes between them, and the
    # next task is refused once either bound is met -- so a user whose tasks
    # are large runs out of bytes before they run out of slots. Empty drops the
    # size side of the check, leaving USER_QUEUE_MAX on its own, and a value
    # the bot cannot read does the same after saying so in the log; the owner
    # is never capped either.
    USER_QUEUE_SIZE_MAX = ""
    # Links resolved (scraped / metadata-fetched) at the same time. The queue
    # limits above only bound transfers, and they are checked *after* a link is
    # resolved, so this is what keeps a bulk of a hundred links from hitting the
    # gateway a hundred times at once. 0 disables the gate.
    RESOLVE_CONCURRENCY = 4
    RSS_CHAT = ""
    RSS_DELAY = 600
    RSS_SIZE_LIMIT = 0
    # The object store a task with ``-s3`` uploads to. Cloudflare R2 is what the
    # endpoint below looks like in practice, but nothing here is R2-specific: any
    # S3-compatible service answers to the same four values.
    S3_ENDPOINT_URL = ""
    S3_ACCESS_KEY_ID = ""
    S3_SECRET_ACCESS_KEY = ""
    S3_BUCKET = ""
    # The SDK insists on a region and the service ignores it, which is why the
    # default is the placeholder R2 expects rather than a real region.
    S3_REGION = "auto"
    # Optional folder the task-id folders are nested under: "mirror" turns
    # 10032/… into mirror/10032/….
    S3_KEY_PREFIX = ""
    # Base URL of the bucket browser the completion message links to, e.g.
    # "https://mirror.example.com". The bot appends ?bucket=…&prefix=… to it,
    # which is the shape the operator's own app answers to.
    S3_BROWSER_URL = ""
    # Parts of one multipart upload in flight at the same time.
    S3_MULTIPART_CONCURRENCY = 4
    # The FTP server a /mirror task uploads to. One folder per task is created
    # under FTP_PATH, named after the task id, exactly like the bucket keys.
    # FTP_HOST is a hostname only -- the port has a value of its own -- and
    # FTP_TLS switches to explicit TLS (FTP_TLS + PROT P).
    FTP_HOST = ""
    FTP_PORT = 21
    FTP_USERNAME = ""
    # Shown in the settings menu like every other Config value, including this
    # one. Rotate it if that matters more than the convenience.
    FTP_PASSWORD = ""
    FTP_PATH = ""
    FTP_TLS = False
    # A private seedbox behind HTTP basic auth, whose nginx directory listings
    # the bot will walk. Any host named here (comma or space separated) is
    # scraped with the credentials below, and every file the listing shows is
    # downloaded with them; a link to a single file on the same host takes the
    # same credentials. Empty means the feature is off, and the links are left
    # to whatever else claims them.
    #
    # One string rather than a list because the settings menu asks for a Python
    # literal when editing a list attribute, and typing a hostname is the whole
    # point of it being editable there.
    SEEDBOX_HOSTS = ""
    SEEDBOX_USERNAME = ""
    # Shown in the settings menu like every other Config value, including this
    # one. Rotate it if that matters more than the convenience.
    SEEDBOX_PASSWORD = ""
    STATUS_LIMIT = 4
    STATUS_UPDATE_INTERVAL = 15
    STREAMWISH_API = ""
    SUDO_USERS = ""
    TELEGRAM_API = 0
    TELEGRAM_HASH = ""
    # A second api_id/api_hash pair, for every client that signs in as a *user
    # account*: the /login flow, the session strings it hands out, the
    # USER_SESSION_STRING client, and the per-user clients built from those
    # strings. Telegram scores a login by the api_id it arrives on, so running
    # user logins through the bot's pair spends the bot's reputation on them --
    # and the bot's pair is the one every deployment shares with its users.
    # Empty means "use the pair above", which is what every user session was
    # created with before these existed.
    USER_TELEGRAM_API = 0
    USER_TELEGRAM_HASH = ""
    TG_PROXY: Any = {}
    THUMBNAIL_LAYOUT = ""
    TORRENT_TIMEOUT = 0
    # Where a finished download goes: "tg" (telegram messages, the behaviour this
    # bot has always had), "s3" (objects in a bucket) or "ftp" (files on an FTP
    # server), the last two reported as one link to the task's folder. A single
    # task overrides it with ``-s3`` / ``-tg``, and /mirror always uses FTP.
    UPLOAD_DESTINATION = "tg"
    UPSTREAM_REPO = ""
    UPSTREAM_BRANCH = "master"
    USER_SESSION_STRING = ""
    USER_TRANSMISSION = False
    WEB_PINCODE = False
    YT_DLP_OPTIONS = {}

    @classmethod
    def _convert(cls, key: str, value):
        if not hasattr(cls, key):
            raise KeyError(f"{key} is not a valid configuration key.")

        expected_type = type(getattr(cls, key))

        if value is None:
            return None

        if isinstance(value, expected_type):
            return value

        if expected_type is bool:
            return str(value).strip().lower() in {"true", "1", "yes"}

        if expected_type in [list, dict]:
            if not isinstance(value, str):
                raise TypeError(
                    f"{key} should be {expected_type.__name__}, got {type(value).__name__}"
                )

            if not value:
                return expected_type()

            try:
                evaluated = literal_eval(value)
                if not isinstance(evaluated, expected_type):
                    raise TypeError(
                        f"Expected {expected_type.__name__}, got {type(evaluated).__name__}"
                    )
                return evaluated
            except (ValueError, SyntaxError, TypeError) as e:
                raise TypeError(
                    f"{key} should be {expected_type.__name__}, got invalid string: {value}"
                ) from e

        try:
            return expected_type(value)
        except (ValueError, TypeError) as exc:
            raise TypeError(
                f"Invalid type for {key}: expected {expected_type}, got {type(value)}"
            ) from exc

    @classmethod
    def get(cls, key: str):
        return getattr(cls, key, None)

    @classmethod
    def set(cls, key: str, value) -> None:
        if not hasattr(cls, key):
            raise KeyError(f"{key} is not a valid configuration key.")

        converted_value = cls._convert(key, value)
        setattr(cls, key, converted_value)

    @classmethod
    def user_credentials(cls) -> tuple[int, str]:
        """The api_id/api_hash pair the user-account clients sign in with.

        The pair is taken as a whole. An operator who set only one of the two
        almost certainly meant to set both, and pairing their api_id with the
        bot's hash would fail at send_code with an error naming neither -- so a
        half-set pair falls back to the bot's, with a warning to say so.
        """
        if cls.USER_TELEGRAM_API and cls.USER_TELEGRAM_HASH:
            return cls.USER_TELEGRAM_API, cls.USER_TELEGRAM_HASH

        if cls.USER_TELEGRAM_API or cls.USER_TELEGRAM_HASH:
            LOGGER.warning(
                "USER_TELEGRAM_API and USER_TELEGRAM_HASH must be set together. "
                "Falling back to TELEGRAM_API/TELEGRAM_HASH."
            )

        return cls.TELEGRAM_API, cls.TELEGRAM_HASH

    @classmethod
    def get_all(cls):
        return {
            key: getattr(cls, key)
            for key in cls.__dict__.keys()
            if not key.startswith("__") and not callable(getattr(cls, key))
        }

    @classmethod
    def _is_valid_config_attr(cls, attr: str) -> bool:
        if attr.startswith("__") or callable(getattr(cls, attr, None)):
            return False
        return hasattr(cls, attr)

    @classmethod
    def _process_config_value(cls, attr: str, value):
        if not value:
            return None

        converted_value = cls._convert(attr, value)

        if isinstance(converted_value, str):
            converted_value = converted_value.strip()

        if attr in {
            "BASE_URL",
            "MEGA_PROXY_URL",
            "S3_ENDPOINT_URL",
            "S3_BROWSER_URL",
            "S3_KEY_PREFIX",
        }:
            return converted_value.strip("/") if converted_value else ""

        return converted_value

    @classmethod
    def _load_from_module(cls) -> bool:
        try:
            settings = import_module("config")
        except ModuleNotFoundError:
            return False

        for attr in dir(settings):
            if not cls._is_valid_config_attr(attr):
                continue

            raw_value = getattr(settings, attr)
            processed_value = cls._process_config_value(attr, raw_value)

            if processed_value is not None:
                setattr(cls, attr, processed_value)

        return True

    @classmethod
    def _load_from_env(cls) -> None:
        for attr in dir(cls):
            if not cls._is_valid_config_attr(attr):
                continue

            env_value = getenv(attr)
            if env_value is None:
                continue

            processed_value = cls._process_config_value(attr, env_value)
            if processed_value is not None:
                setattr(cls, attr, processed_value)

    @classmethod
    def _validate_required_config(cls) -> None:
        required_keys = ["BOT_TOKEN", "OWNER_ID", "TELEGRAM_API", "TELEGRAM_HASH"]

        for key in required_keys:
            value = getattr(cls, key)
            if isinstance(value, str):
                value = value.strip()
            if not value:
                raise ValueError(f"{key} variable is missing!")

    @classmethod
    def load(cls) -> None:
        if not cls._load_from_module():
            LOGGER.info(
                "Config module not found, loading from environment variables..."
            )
            cls._load_from_env()

        cls._validate_required_config()

    @classmethod
    def load_dict(cls, config_dict) -> None:
        for key, value in config_dict.items():
            if not hasattr(cls, key):
                continue

            processed_value = cls._process_config_value(key, value)

            if processed_value is not None:
                setattr(cls, key, processed_value)

        cls._validate_required_config()
