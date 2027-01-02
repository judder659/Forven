"""Prepare a stopped v1.2.0 source install for its first APSW-backed update.

Run this standalone file from the approved release with the old checkout's
virtual environment. The shipped updater checks dependencies before it can
fast-forward. Leave the update, restart and data migration to Forven.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

APSW_VERSION = "3.55.0.0"


def _check_installation() -> None:
    prefix = Path(sys.prefix).resolve()
    root = prefix.parent
    if sys.prefix == sys.base_prefix or prefix.name not in {".venv", "venv"}:
        raise RuntimeError("Use the Python interpreter in Forven's .venv or venv.")
    config = (prefix / "pyvenv.cfg").read_text(encoding="utf-8").lower()
    if "include-system-site-packages = false" not in config.splitlines():
        raise RuntimeError("A private virtual environment is required.")

    for args in (
        ("merge-base", "--is-ancestor", "v1.2.0", "HEAD"),
        ("diff", "--quiet", "HEAD", "--"),
        ("diff", "--quiet", "v1.2.0", "--", "pyproject.toml"),
    ):
        subprocess.run(["git", *args], cwd=root, check=True)

    from forven import preflight

    if Path(preflight.__file__).resolve() != root / "forven" / "preflight.py":
        raise RuntimeError("The installed Forven package must belong to this checkout.")
    if preflight.check_dependencies():
        raise RuntimeError("The current installation already has dependency problems.")


def _prepare_reader() -> None:
    from forven import preflight

    if preflight._installed_version("apsw") is None and find_spec("apsw") is None:
        subprocess.run(
            [sys.executable, "-I", "-m", "pip", "--isolated", "--require-virtualenv",
             "--disable-pip-version-check", "--no-input", "install", "--only-binary=:all:",
             "--no-deps", "--no-user", f"apsw=={APSW_VERSION}"],
            check=True,
        )
        importlib.invalidate_caches()
    if preflight._installed_version("apsw") != APSW_VERSION:
        raise RuntimeError("Cannot verify the pinned APSW wheel. No existing package was replaced.")

    from apsw.sqlite_extra import path

    # Exercise the same pager used by verified snapshots without opening a profile.
    probe = subprocess.run(
        [str(path("sqlite3_shell")), "-batch", "-bail", "-init", os.devnull, "-safe", ":memory:",
         "CREATE TABLE probe(i); SELECT count(*) FROM sqlite_dbpage WHERE pgno=1 AND length(data)>0;"],
        capture_output=True, check=True, timeout=15,
    )
    if probe.stdout.strip() != b"1":
        raise RuntimeError("The SQLite snapshot reader failed its in-memory check.")


def main() -> int:
    try:
        _check_installation()
        _prepare_reader()
    except (ImportError, LookupError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Could not prepare the update. {exc}", file=sys.stderr)
        print("Keep Forven stopped and follow the fresh environment steps in docs/UPGRADE.md.", file=sys.stderr)
        return 1
    print("Snapshot reader verified. Start Forven and check for updates again in Settings.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
