"""Mutation check for the `update.py` differential harness.

A harness that reports "identical" tells you nothing until you know it can tell
the difference. This breaks `update.py` -- and the new pip step in particular --
one small change at a time, and demands that `tools/archive/_update_diff.py`
fail on every single one.

A mutation that survives is not a pass. It is either a hole in the harness or a
line that does not matter, and which of the two it is has to be established, not
assumed.

Run from the repo root: `python tools/archive/_update_mutants.py`
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / "update.py"

# The long anchors, spelled across lines so the file itself stays inside the
# 88-column limit. Implicit concatenation keeps the text byte for byte.
CHECKOUT_THEN_PIP = (
    "    if repo:\n"
    "        update_checkout(repo, branch)\n"
    "\n"
    "    install_requirements()"
)
PIP_THEN_CHECKOUT = (
    "    install_requirements()\n"
    "\n"
    "    if repo:\n"
    "        update_checkout(repo, branch)"
)
MISSING_FILE_GUARD = (
    '    if not path.exists("requirements.txt"):\n'
    '        log_error("No requirements.txt to install; starting with '
    'what is here")\n'
    "        return False\n"
)
PIP_FAILURE_REPORT = (
    "    log_error(\n"
    '        "Could not install requirements.txt; the bot starts with the '
    'packages"\n'
    '        " already in the environment"\n'
    "    )\n"
)
NO_TOKEN_GUARD = (
    '        log_error("BOT_TOKEN variable is missing! Exiting now")\n'
    "        exit(1)"
)

# (name, text to find, replacement). Each is one plausible way to get the pip
# step, or the refactor, subtly wrong while leaving code that still imports.
MUTANTS = [
    (
        "install_requirements dropped from main",
        "    install_requirements()",
        "    pass",
    ),
    (
        "-r dropped from the pip argv",
        '            "-r",\n            "requirements.txt",',
        '            "requirements.txt",',
    ),
    (
        "pip run with some other interpreter",
        '            executable,\n            "-m",\n            "pip",',
        '            "python3",\n            "-m",\n            "pip",',
    ),
    ("--no-cache-dir dropped", '            "--no-cache-dir",\n', ""),
    (
        "pip runs before the checkout is replaced",
        CHECKOUT_THEN_PIP,
        PIP_THEN_CHECKOUT,
    ),
    ("the missing requirements.txt guard is gone", MISSING_FILE_GUARD, ""),
    (
        "a failed pip raises instead of returning",
        PIP_FAILURE_REPORT + "    return False",
        '    raise RuntimeError("pip failed")',
    ),
    ("a failed pip is not reported", PIP_FAILURE_REPORT, ""),
    (
        "the stored settings row is never read",
        "    stored_overrides(config_file, bot_token)\n",
        "",
    ),
    ("the database name is not passed", "dbname=database_name, ", ""),
    (
        "the stored row is read from another column",
        "SELECT data FROM settings_config WHERE bot_id = %s",
        "SELECT config FROM settings_config WHERE bot_id = %s",
    ),
    ("the stored row is looked up under the wrong id", "(bot_id,)", "(bot_token,)"),
    (
        "the missing BOT_TOKEN no longer stops the start",
        NO_TOKEN_GUARD,
        NO_TOKEN_GUARD.removesuffix("\n        exit(1)"),
    ),
]


def _run_harness() -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "tools/archive/_update_diff.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout


def main() -> int:
    original = TARGET.read_text()
    survivors: list[tuple[str, str]] = []
    stale: list[tuple[str, str]] = []
    try:
        for name, find, replace in MUTANTS:
            source = TARGET.read_text()
            if source.count(find) != 1:
                stale.append((name, f"anchor matched {source.count(find)} times"))
                print(f"  ! stale     {name}")
                continue
            TARGET.write_text(source.replace(find, replace))
            code, out = _run_harness()
            TARGET.write_text(source)
            if code == 0:
                survivors.append((name, out.strip().splitlines()[-1]))
                print(f"  SURVIVED  {name}")
            else:
                print(f"  caught    {name}")
    finally:
        TARGET.write_text(original)

    total = len(MUTANTS)
    print(f"\n{total - len(survivors) - len(stale)}/{total} mutations caught")
    for name, why in stale:
        print(f"  ! anchor stale: {name} ({why})")
    for name, last in survivors:
        print(f"  ! survived: {name} -- harness said: {last}")
    return 1 if survivors or stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
