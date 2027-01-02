"""Verify the Phase 0 source inventory and optionally copy it to a new directory.

Run with python -I. This file only reads project files. It never starts Forven.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = Path(__file__).with_name("implementation") / "manifest.sha256"


def read_source(relative: str, expected: str) -> Path:
    path = PurePosixPath(relative)
    if (
        relative != path.as_posix() or not path.parts or path.is_absolute() or ".." in path.parts
        or "\\" in relative or ":" in relative
        or path.parts[0] in {".git", "data", "results"}
        or any(part.startswith((".env", ".forven_home")) for part in path.parts) and relative != ".env.example"
        or relative.endswith((".db", ".sqlite", ".sqlite3", "-shm", "-wal", ".key", ".pem", ".log"))
        or relative.startswith("forven/strategies/custom/") and path.name != "__init__.py"
    ):
        raise SystemExit(f"Unsafe source path {relative!r}")
    source = ROOT.joinpath(*path.parts)
    if not source.is_file() or source.resolve() != source:
        raise SystemExit(f"Missing or indirect file {relative}")
    if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
        raise SystemExit(f"Source differs at {relative}")
    return source


def verify(destination: Path | None = None) -> str:
    """Only export listed source. Reject missing, modified, repeated or substituted inputs."""
    digest = hashlib.sha256()
    previous = ""
    sources: list[tuple[Path, str, str]] = []
    for number, line in enumerate(MANIFEST.read_text(encoding="utf-8").splitlines(), 1):
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not match or match[2] <= previous:
            raise SystemExit(f"Invalid or unordered manifest entry at line {number}")
        expected, relative = match.groups()
        sources.append((read_source(relative, expected), relative, expected))
        previous = relative
        digest.update(relative.encode("utf-8") + b"\0" + bytes.fromhex(expected))
    if not sources:
        raise SystemExit("Empty source manifest")
    if destination is not None:
        if destination.resolve().is_relative_to(ROOT):
            raise SystemExit("Choose a new directory outside the checkout.")
        destination.mkdir(exist_ok=False)
        for source, relative, expected in sources:
            target = destination / relative
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy2(source, target)
            if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                raise SystemExit(f"Source changed while copying {relative}. Discard the incomplete export.")
    print(f"Verified {len(sources)} files. Candidate SHA-256 {digest.hexdigest()}")
    return digest.hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, help="Copy the listed source to a new directory outside this checkout.")
    verify(parser.parse_args().export)
