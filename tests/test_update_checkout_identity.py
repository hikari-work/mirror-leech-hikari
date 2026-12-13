"""``update_checkout`` writes the git identity locally, never with ``--global``.

It used to write both keys into the *global* config, on every boot. Two things
followed: every repository on the machine was re-authored with that identity,
and the same identity was the only thing ``_bot_push`` had to commit with, so
the write could not simply be dropped.
"""

from __future__ import annotations

import subprocess

from update import GIT_EMAIL, GIT_NAME, update_checkout


def _git(*args: str, cwd) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def _remote(tmp_path):
    """A bare repository with one commit on ``master``."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "master", cwd=seed)
    _git("config", "user.name", "seed", cwd=seed)
    _git("config", "user.email", "seed@example.com", cwd=seed)
    (seed / "file.txt").write_text("from the remote\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-qm", "seed", cwd=seed)
    bare = tmp_path / "remote.git"
    _git("clone", "-q", "--bare", str(seed), str(bare), cwd=tmp_path)
    return bare


def test_identity_is_local_and_survives_for_later_commits(tmp_path, monkeypatch):
    assert (GIT_NAME, GIT_EMAIL) == (
        "Hikari",
        "119143489+hikari-work@users.noreply.github.com",
    )
    remote = _remote(tmp_path)
    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "config.py").write_text("BOT_TOKEN = '1:a'\n")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)

    update_checkout(str(remote), "master")

    assert (repo / "file.txt").read_text() == "from the remote\n"

    # `_bot_push` commits in this same checkout without naming an identity.
    commit = _git("commit", "--allow-empty", "-qm", "botsettings", cwd=repo)
    assert commit.returncode == 0, commit.stderr
    author = _git("log", "-1", "--pretty=%an|%ae", cwd=repo)
    assert author.stdout.strip() == (
        "Hikari|119143489+hikari-work@users.noreply.github.com"
    )

    leaked = _git("config", "--global", "user.email", cwd=repo)
    assert leaked.returncode != 0, f"global identity was written: {leaked.stdout}"
