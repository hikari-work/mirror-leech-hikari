"""``update.py`` installs requirements.txt after it resets the checkout.

A deployment installs its requirements once, at image build. Anything a later
commit adds to ``requirements.txt`` therefore never reached the environment the
new code runs in, which is the gap this closes.
"""

from __future__ import annotations

import sys

import update


class _Done:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode


def _record(monkeypatch, calls, returncode=0):
    def fake(command, **kwargs):
        calls.append(command)
        return _Done(returncode)

    monkeypatch.setattr(update, "srun", fake)


def test_install_requirements_runs_pip_for_this_interpreter(tmp_path, monkeypatch):
    calls = []
    _record(monkeypatch, calls)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text("six\n")

    assert update.install_requirements() is True
    assert calls == [
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "-r",
            "requirements.txt",
        ]
    ]


def test_install_requirements_does_nothing_without_the_file(tmp_path, monkeypatch):
    calls = []
    _record(monkeypatch, calls)
    monkeypatch.chdir(tmp_path)

    assert update.install_requirements() is False
    assert calls == []


def test_a_failed_pip_run_does_not_stop_the_start(tmp_path, monkeypatch):
    calls = []
    _record(monkeypatch, calls, returncode=1)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text("six\n")

    assert update.install_requirements() is False


def test_main_installs_requirements_without_an_upstream_repo(tmp_path, monkeypatch):
    installed = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(update, "load_config", lambda: {"BOT_TOKEN": "1:a"})
    monkeypatch.setattr(update, "srun", lambda command, **kwargs: _Done())
    monkeypatch.setattr(update, "install_requirements", lambda: installed.append(1))

    update.main()

    assert installed == [1]
