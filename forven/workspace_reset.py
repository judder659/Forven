"""Reversible handling of result files for a confirmed workspace reset.

A results override can point at an operator's shared drive. A directory name
is not an ownership claim. Match only known artifact suffixes and exact result
or job identities from this database, and never recurse into recovery storage.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from forven.result_artifacts import (
    QUARANTINE,
    _File,
    _inventory,
    _quarantine,
    result_artifact_candidate_ids,
    safe_directory,
)

log = logging.getLogger("forven.workspace_reset")


@dataclass
class _Root:
    path: Path
    identity: os.stat_result
    files: list[_File]
    in_profile: bool


def _exact_key(file: _File) -> str:
    # Retention compares keys case-insensitively for maximum protection.
    # A reset needs an exact match even on case-sensitive shared filesystems.
    return file.name[:len(file.key)]


class ResultReset:
    """Snapshot file identities, bind them under the DB writer lock, then retire."""

    def __init__(self, home: Path, directories: tuple[Path, ...]) -> None:
        self._roots: list[_Root] = []
        self._selected = False
        for path in dict.fromkeys(directories):
            if (".." in path.parts or QUARANTINE in path.parts or path == path.parent
                    or not safe_directory(path)):
                continue
            try:
                identity = path.lstat()
                # A confirmed reset selects by ownership, even when a newly
                # closed ledger's timestamp is ahead of the system clock.
                files, _, _ = _inventory(path, minimum_age=None)
                if files and os.path.samestat(identity, path.lstat()):
                    self._roots.append(_Root(path, identity, files, home in path.parents))
            except OSError:
                log.warning("Unable to inspect a results folder. Its files will be preserved.")

    def select(self, conn: sqlite3.Connection) -> None:
        """Use the pre-reset catalog. Do not read or mutate files under the DB lock."""
        wanted = {_exact_key(file) for root in self._roots for file in root.files}
        if not wanted:
            return
        owned: set[str] = set()
        for result_id, kind, job in conn.execute(
            """SELECT result_id, result_type,
                      CASE WHEN json_valid(config_json) THEN
                        CASE WHEN json_type(config_json, '$.job_id') = 'text'
                             THEN json_extract(config_json, '$.job_id') END
                      END
                 FROM backtest_results"""
        ):
            aliases = result_artifact_candidate_ids(result_id, {"job_id": job}, kind)
            owned.update(wanted.intersection(aliases))
        for root in self._roots:
            root.files = [
                file for file in root.files
                if _exact_key(file) in owned
                # Older profile-local S-number trade ledgers pre-date the catalog.
                # A filename alone never authorizes a move outside the profile.
                or (root.in_profile and re.fullmatch(r"S[0-9]+_trades\.json", file.name))
            ]
        self._selected = True

    def retire(self) -> None:
        """Only after commit. A changed directory or replaced file is left alone."""
        if not self._selected:
            return
        for root in self._roots:
            if not root.files:
                continue
            try:
                if safe_directory(root.path) and os.path.samestat(root.identity, root.path.lstat()):
                    moved = _quarantine(root.path, root.files)
                    if len(moved) == len(root.files):
                        continue
            except OSError:
                pass
            log.warning("Some result files changed or could not be moved to recovery. Check the results folder.")
