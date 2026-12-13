from sys import executable, exit
from importlib import import_module
from logging import (
    FileHandler,
    StreamHandler,
    INFO,
    basicConfig,
    error as log_error,
    info as log_info,
)
from os import path, remove, getenv
from subprocess import run as srun
from typing import Dict, Any

from psycopg import connect as pg_connect
from psycopg.rows import dict_row

# Author of the throwaway commit and of anything `_bot_push` commits later.
GIT_NAME = "Hikari"
GIT_EMAIL = "119143489+hikari-work@users.noreply.github.com"


def _setup_logging() -> None:
    if path.exists("log.txt"):
        with open("log.txt", "r+") as f:
            f.truncate(0)

    if path.exists("rlog.txt"):
        remove("rlog.txt")

    basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[FileHandler("log.txt"), StreamHandler()],
        level=INFO,
    )


def load_config() -> Dict[str, Any]:
    """Load configuration from config module or environment variables."""
    try:

        settings = import_module("config")
        return {
            key: value.strip() if isinstance(value, str) else value
            for key, value in vars(settings).items()
            if not key.startswith("__")
        }
    except ModuleNotFoundError:
        log_info("Config module not found, loading from environment variables...")
        return {
            "BOT_TOKEN": getenv("BOT_TOKEN", ""),
            "DATABASE_URL": getenv("DATABASE_URL", ""),
            "DATABASE_NAME": getenv("DATABASE_NAME", "mltb"),
            "UPSTREAM_REPO": getenv("UPSTREAM_REPO", ""),
            "UPSTREAM_BRANCH": getenv("UPSTREAM_BRANCH", "master"),
        }


def stored_overrides(config_file: Dict[str, Any], bot_token: str) -> None:
    """Let the row for this bot in ``settings_config`` win over the file."""
    bot_id = bot_token.split(":", 1)[0]

    database_name = config_file.get("DATABASE_NAME", "mltb")

    if database_url := config_file.get("DATABASE_URL", "").strip():
        try:
            if database_name:
                conn = pg_connect(database_url, dbname=database_name, autocommit=True)
            else:
                conn = pg_connect(database_url, autocommit=True)
            conn.row_factory = dict_row
            row = conn.execute(
                "SELECT data FROM settings_config WHERE bot_id = %s", (bot_id,)
            ).fetchone()
            stored = row["data"] if row is not None else None
            if stored:
                for key in ("UPSTREAM_REPO", "UPSTREAM_BRANCH"):
                    if key in stored:
                        config_file[key] = stored[key]
            conn.close()
        except Exception as e:
            log_error(f"Database ERROR: {e}")


def update_checkout(repo: str, branch: str) -> None:
    """Replace the checkout with the tip of ``repo``'s ``branch``."""
    if path.exists(".git"):
        srun(["rm", "-rf", ".git"])

    reset = srun(
        [
            # Identity is written locally, never with --global: update.py runs
            # outside the container too, and --global would re-author every
            # repository on the machine.
            f"git init -q \
                     && git config user.name {GIT_NAME} \
                     && git config user.email {GIT_EMAIL} \
                     && git add . \
                     && git commit -sm update -q \
                     && git remote add origin {repo} \
                     && git fetch origin -q \
                     && git reset --hard origin/{branch} -q"
        ],
        shell=True,
    )

    if reset.returncode == 0:
        log_info("Successfully updated with latest commit from UPSTREAM_REPO")
    else:
        log_error(
            "Something went wrong while updating, check UPSTREAM_REPO if valid or not!"
        )


def install_requirements() -> bool:
    """Give the running environment whatever ``requirements.txt`` names.

    Runs on every start rather than only when the file changed: a boot whose pip
    run failed has to repair itself on the next one, and a satisfied run is
    cheap -- measured 1.0s with nothing to install. A failure is logged and the
    start continues, like a failed ``git fetch`` above: the bot that comes up
    with the packages it has may still work, and one that never comes up cannot.
    """
    if not path.exists("requirements.txt"):
        log_error("No requirements.txt to install; starting with what is here")
        return False

    install = srun(
        [
            executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "-r",
            "requirements.txt",
        ]
    )
    if install.returncode == 0:
        log_info("Requirements are up to date")
        return True

    log_error(
        "Could not install requirements.txt; the bot starts with the packages"
        " already in the environment"
    )
    return False


def main() -> None:
    _setup_logging()

    config_file = load_config()

    bot_token = config_file.get("BOT_TOKEN", "")
    if not bot_token:
        log_error("BOT_TOKEN variable is missing! Exiting now")
        exit(1)

    stored_overrides(config_file, bot_token)

    repo = config_file.get("UPSTREAM_REPO", "").strip()
    branch = config_file.get("UPSTREAM_BRANCH", "").strip() or "master"
    if repo:
        update_checkout(repo, branch)

    install_requirements()


if __name__ == "__main__":
    main()
