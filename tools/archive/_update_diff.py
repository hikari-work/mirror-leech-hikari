"""Differential harness: `update.py` before vs after it became functions.

`update.py` was 111 lines of module-level program: importing it ran the whole
start-up, exit included. The refactor splits that program into `_setup_logging`,
`stored_overrides`, `update_checkout` and `main`, and adds one function that did
not exist before, `install_requirements`. The promise is that nothing else
moved, so this loads the pre-refactor source out of git next to the working-tree
source, drives both through the same eight scenarios and compares:

1. **Subprocess calls** -- the `git init && ... && git reset --hard` shell string
   byte for byte, in order, and the new pip call against its exact argv.
   The identity lines are normalised out: which author a commit carries is a
   separate change, pinned by `tests/test_update_checkout_identity.py`.
2. **Log lines** -- `(level, message)` pairs, the only trace a failed `git fetch`
   or a failed pip leaves.
3. **Database calls** -- the `psycopg.connect` arguments and the `execute` SQL
   with its parameters, which is everything `stored_overrides` does with the
   row. Without them a stray `dbname=` or a different SELECT is invisible: the
   calls still happen, and in the same order.
4. **Outcome** -- `None`, or the exception each side ended with. The
   `BOT_TOKEN` guard's `SystemExit(1)` and a raised pip failure land here.

Both sides are exec'd into a cage: `subprocess.run`, `psycopg.connect` and
`importlib.import_module` are replaced on their modules *before* the exec,
because the module binds its collaborators at import time. The old side runs at
exec time (its program is module level); the new side runs `main()`.

Run from the repo root: `python tools/archive/_update_diff.py`. The old side comes
from `OLD_REV`, so this keeps working after the refactor is committed.
"""

from __future__ import annotations

import importlib
import logging
import re
import subprocess
import sys
import tempfile
from os import chdir
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[2]
TARGET = "update.py"
# The commit `update.py` was refactored out of -- the last one carrying the
# module-level program, which the refactor replaced. Pinned rather than read
# from `HEAD`: once the refactor is committed, `HEAD:update.py` is the new file
# and the old side of this comparison would do nothing at all -- which reads as
# "identical" for every scenario and as "caught" for every mutation. This one
# is a merge commit that no rewrite of the fork's own commits touches, so
# re-authoring them cannot orphan the pin.
OLD_REV = "7176605064d4a1a97f3b3c692cb69819c9fbca81"

PIP_ARGV = [
    sys.executable,
    "-m",
    "pip",
    "install",
    "--no-cache-dir",
    "--disable-pip-version-check",
    "-r",
    "requirements.txt",
]

# The messages only the new side can log, one per pip outcome. They are
# accounted for separately, like the pip call itself, because the old side has
# no pip step to report on.
PIP_OK = "Requirements are up to date"
PIP_FAILED = (
    "Could not install requirements.txt; the bot starts with the packages"
    " already in the environment"
)
PIP_NO_FILE = "No requirements.txt to install; starting with what is here"
PIP_LOGS = (PIP_OK, PIP_FAILED, PIP_NO_FILE)

STORED_REPO = "https://stored.invalid/y.git"
STORED_BRANCH = "stored-branch"
CONFIG_REPO = "https://config.invalid/x.git"

# The cage reads the scenario from here rather than from a closure, so the
# fakes keep their own complexity flat.
_STATE: dict[str, Any] = {}
_CALLS: list[Any] = []
_RECORDS: list[tuple[str, str]] = []
_CONNECTS: list[Any] = []
_QUERIES: list[Any] = []


class _Conn:
    def __init__(self, row: Any) -> None:
        self.row_factory = None
        self._row = row

    def execute(self, *args: Any, **kwargs: Any) -> _Conn:
        _QUERIES.append((args, kwargs))
        return self

    def fetchone(self) -> Any:
        return self._row

    def close(self) -> None:
        pass


def _is_pip(call: Any) -> bool:
    return isinstance(call, list) and call[1:4] == ["-m", "pip", "install"]


_IDENTITY = re.compile(r"git config (?:--global )?user\.(?:name|email) [^\s\\]+")


def _without_identity(call: Any) -> Any:
    """A git call with its `git config user.*` lines blanked out."""
    if not isinstance(call, list):
        return call
    return [
        _IDENTITY.sub("git config identity", part) if isinstance(part, str) else part
        for part in call
    ]


def _fake_run(command: Any, **_kwargs: Any) -> SimpleNamespace:
    _CALLS.append(command)
    if _is_pip(command):
        return SimpleNamespace(returncode=_STATE.get("pip_rc", 0))
    return SimpleNamespace(returncode=_STATE["git_rc"])


def _fake_connect(*args: Any, **kwargs: Any) -> _Conn:
    _CONNECTS.append((args, kwargs))
    if _STATE["db"] == "raise":
        raise RuntimeError("boom")
    stored = {"UPSTREAM_REPO": STORED_REPO, "UPSTREAM_BRANCH": STORED_BRANCH}
    return _Conn({"data": stored} if _STATE["db"] == "row" else None)


def _fake_import_module(modname: str) -> ModuleType:
    mod = ModuleType(modname)
    mod.__dict__.update(_STATE["config"])
    return mod


class _Capture(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        _RECORDS.append((record.levelname, record.getMessage()))


def _drive(source: str, name: str, drive: str) -> Any:
    module = ModuleType(name)
    module.__dict__["__name__"] = name
    try:
        exec(compile(source, f"{name}.py", "exec"), module.__dict__)
        if drive == "main":
            module.main()
    except SystemExit as exc:
        return ("SystemExit", exc.code)
    except Exception as exc:  # noqa: BLE001 -- the outcome is what is compared
        return (type(exc).__name__, str(exc))
    return None


def run(source: str, name: str, scenario: dict[str, Any], drive: str):
    """Exec *source* in the cage; `(calls, logs, connects, queries, outcome)`."""
    _STATE.clear()
    _STATE.update(scenario)
    _CALLS.clear()
    _RECORDS.clear()
    _CONNECTS.clear()
    _QUERIES.clear()

    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    real = subprocess.run, psycopg.connect, importlib.import_module
    subprocess.run, psycopg.connect, importlib.import_module = (
        _fake_run,
        _fake_connect,
        _fake_import_module,
    )
    root.handlers, root.level = [_Capture()], logging.INFO

    workdir = Path(tempfile.mkdtemp(prefix="update-diff-"))
    here = Path.cwd()
    chdir(workdir)
    if scenario["requirements"]:
        (workdir / "requirements.txt").write_text("six\n")
    try:
        outcome = _drive(source, name, drive)
    finally:
        chdir(here)
        subprocess.run, psycopg.connect, importlib.import_module = real
        root.handlers, root.level = saved_handlers, saved_level

    return _CALLS[:], _RECORDS[:], _CONNECTS[:], _QUERIES[:], outcome


def _scenarios() -> list[tuple[str, dict[str, Any]]]:
    """`(name, scenario)` pairs. Every key here is read by `run`."""
    base = {"BOT_TOKEN": "1:a", "DATABASE_NAME": "mltb"}
    plain = {"db": "no-url", "requirements": True, "git_rc": 0}
    return [
        (
            "no BOT_TOKEN",
            {
                **plain,
                "config": {"BOT_TOKEN": ""},
                "pip_expected": False,
                "pip_logs": [],
            },
        ),
        (
            "token, no DATABASE_URL, no UPSTREAM_REPO",
            {**plain, "config": dict(base), "pip_expected": True, "pip_logs": [PIP_OK]},
        ),
        (
            "UPSTREAM_REPO set, reset succeeds",
            {
                **plain,
                "config": dict(base, UPSTREAM_REPO=CONFIG_REPO),
                "pip_expected": True,
                "pip_logs": [PIP_OK],
            },
        ),
        (
            "UPSTREAM_REPO set, reset fails",
            {
                **plain,
                "config": dict(base, UPSTREAM_REPO=CONFIG_REPO),
                "git_rc": 1,
                "pip_expected": True,
                "pip_logs": [PIP_OK],
            },
        ),
        (
            "stored row overrides repo and branch",
            {
                **plain,
                "config": dict(base, DATABASE_URL="postgresql://localhost:5432/"),
                "db": "row",
                "pip_expected": True,
                "pip_logs": [PIP_OK],
            },
        ),
        (
            "database raises",
            {
                **plain,
                "config": dict(
                    base,
                    DATABASE_URL="postgresql://localhost:5432/",
                    UPSTREAM_REPO=CONFIG_REPO,
                ),
                "db": "raise",
                "pip_expected": True,
                "pip_logs": [PIP_OK],
            },
        ),
        (
            "pip fails",
            {
                **plain,
                "config": dict(base),
                "pip_rc": 1,
                "pip_expected": True,
                "pip_logs": [PIP_FAILED],
            },
        ),
        (
            "no requirements.txt",
            {
                **plain,
                "config": dict(base),
                "requirements": False,
                "pip_expected": False,
                "pip_logs": [PIP_NO_FILE],
            },
        ),
    ]


def _problems(scenario: dict[str, Any], old: tuple, new: tuple) -> list[tuple]:
    """Every difference between the two sides for one scenario."""
    old_calls, old_logs, old_connects, old_queries, old_outcome = old
    new_calls, new_logs, new_connects, new_queries, new_outcome = new
    problems: list[tuple] = []

    # The identity lines are normalised away: rewriting the author is the point
    # of one change here, and it is pinned by tests/test_update_checkout_identity.py.
    git_old = [_without_identity(call) for call in old_calls]
    git_new = [_without_identity(call) for call in new_calls if not _is_pip(call)]
    if git_old != git_new:
        problems.append(("git calls", git_old, git_new))

    # The old side is the contract for the git side of the order -- a stored row
    # can add a `git` call the scenario's own config says nothing about.
    expected = ["git"] * len(git_old) + (["pip"] if scenario["pip_expected"] else [])
    actual = ["pip" if _is_pip(call) else "git" for call in new_calls]
    if expected != actual:
        problems.append(("call order", expected, actual))

    for call in new_calls:
        if _is_pip(call) and call != PIP_ARGV:
            problems.append(("pip argv", PIP_ARGV, call))

    if old_connects != new_connects:
        problems.append(("database connects", old_connects, new_connects))
    if old_queries != new_queries:
        problems.append(("database queries", old_queries, new_queries))

    pip_logs = [msg for _lvl, msg in new_logs if msg in PIP_LOGS]
    rest = [(lvl, msg) for lvl, msg in new_logs if msg not in PIP_LOGS]
    if rest != old_logs:
        problems.append(("logs", old_logs, rest))
    if pip_logs != scenario["pip_logs"]:
        problems.append(("pip logs", scenario["pip_logs"], pip_logs))

    if old_outcome != new_outcome:
        problems.append(("outcome", old_outcome, new_outcome))
    return problems


def main() -> int:
    old_source = subprocess.run(
        ["git", "show", f"{OLD_REV}:{TARGET}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    new_source = (ROOT / TARGET).read_text()

    identical = divergent = 0
    for name, scenario in _scenarios():
        old = run(old_source, "old_update", scenario, "exec")
        new = run(new_source, "new_update", scenario, "main")
        problems = _problems(scenario, old, new)
        if not problems:
            identical += 1
            print(f"  ok        {name}")
            continue
        divergent += 1
        print(f"\n\u2717 {name}")
        for label, expected, actual in problems:
            print(f"    {label}:\n        expected={expected!r}")
            print(f"        got={actual!r}")

    total = identical + divergent
    print(f"\n{identical} identical, {divergent} divergent, {total} scenarios")
    return 1 if divergent else 0


if __name__ == "__main__":
    raise SystemExit(main())
