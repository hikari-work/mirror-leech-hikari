"""The disk gate: a full disk refuses new tasks, running ones are untouched.

``DISK_USAGE_LIMIT`` percent of ``DOWNLOAD_DIR`` is where admission stops, and
the refusal is raised in ``before_start`` -- the one point both task-entry
classes pass through, inside a ``try/except -> fail_task`` that turns the raise
into a message to the user. Restart recovery passes ``enforce_limits=False``.

The gate bounds admission only: tasks already running are what frees the disk,
so they are never refused. Inside a bulk every child asks again for itself, so
the batch stops growing while the links already started keep their files.

Every disk read here goes through ``tm.disk_usage``, so the host's real disk
never decides a test.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

import bot.helper.task.settings_resolver as sr
import bot.helper.util.task_manager as tm
from bot.helper.task.settings_resolver import SettingsResolverMixin

USER = 42
LIMIT = tm.DISK_USAGE_LIMIT


@pytest.fixture
def at_percent(monkeypatch):
    """Make the disk read answer a percentage instead of the host's."""
    percent = 0.0

    def _read(_path):
        return SimpleNamespace(percent=percent)

    def _set(value):
        nonlocal percent
        percent = value

    monkeypatch.setattr(tm, "disk_usage", _read)
    return _set


# ── disk_space_refusal ──────────────────────────────────────────────


@pytest.mark.parametrize("percent", [0.0, LIMIT - 1.0])
async def test_a_disk_with_room_refuses_nothing(at_percent, percent):
    at_percent(percent)
    assert tm.disk_space_refusal() is None


@pytest.mark.parametrize("percent", [LIMIT, LIMIT + 1.0, 100.0])
def test_a_full_disk_is_refused_with_its_own_figure(at_percent, percent):
    # exactly at the limit counts as full: the boundary is ">=" not ">"
    at_percent(percent)
    refusal = tm.disk_space_refusal()
    assert refusal is not None
    assert f"{percent:.1f}% full" in refusal


def test_an_unreadable_disk_refuses_nothing_and_says_so(caplog, monkeypatch):
    def _explode(_path):
        raise OSError("no such file or directory")

    monkeypatch.setattr(tm, "disk_usage", _explode)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert tm.disk_space_refusal() is None
    assert "no such file or directory" in caplog.text


# ── before_start gating ─────────────────────────────────────────────


class _Reached(Exception):
    """Raised by the first resolve step, to prove the gate let the task past."""


class _Listener(SettingsResolverMixin):
    """Just enough to reach -- or be stopped before -- the first resolve step."""

    def __init__(self, user_id=USER):
        self.user_id = user_id

    def _resolve_name_substitutions(self):
        raise _Reached


async def test_before_start_refuses_a_full_disk(at_percent):
    at_percent(100.0)
    with pytest.raises(ValueError, match="100.0% full"):
        await _Listener().before_start()


async def test_before_start_lets_a_task_past_when_the_disk_has_room(at_percent):
    at_percent(LIMIT - 1.0)
    with pytest.raises(_Reached):
        await _Listener().before_start()


async def test_a_full_disk_is_refused_before_the_per_user_cap_is_asked(
    at_percent, monkeypatch
):
    # the disk check comes first and has no exemption, so a refusal costs
    # nothing beyond the one statvfs it already paid for
    at_percent(100.0)

    async def _explode(_user_id):
        raise AssertionError("the per-user cap was consulted over a full disk")

    monkeypatch.setattr(sr, "user_limit_refusal", _explode)
    with pytest.raises(ValueError, match="Disk is"):
        await _Listener().before_start()


async def test_recovery_skips_the_disk_gate(at_percent, monkeypatch):
    # enforce_limits=False resumes a task whose files are already on disk;
    # refusing it would strand them
    at_percent(100.0)

    async def _explode(_user_id):
        raise AssertionError("the per-user cap was consulted during recovery")

    monkeypatch.setattr(sr, "user_limit_refusal", _explode)
    with pytest.raises(_Reached):
        await _Listener().before_start(enforce_limits=False)
