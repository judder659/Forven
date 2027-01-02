"""Reconcile a restart request that predates a healthy cold start."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path


def request_identity(path: Path, latest_write_ns: int | None = None) -> str:
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(entry.st_mode):
        return ""
    if latest_write_ns is not None and entry.st_mtime_ns > latest_write_ns:
        return ""
    return f"{entry.st_dev}:{entry.st_ino}:{entry.st_mtime_ns}:{entry.st_size}"


def consume_startup_request(path: Path, observed: str) -> bool:
    """Consume the observed marker while preserving any newer request."""
    if not observed or request_identity(path) != observed:
        return False

    claim_dir = Path(tempfile.mkdtemp(prefix="restart-claim-", dir=path.parent))
    claimed = claim_dir / path.name
    try:
        path.rename(claimed)
    except FileNotFoundError:
        claim_dir.rmdir()
        return False
    except OSError:
        claim_dir.rmdir()
        raise

    matched = request_identity(claimed) == observed
    if not matched:
        # Another writer replaced the marker after our last check. Restore it
        # without overwriting a request published after the claim.
        try:
            if os.name == "nt":
                claimed.rename(path)  # Windows fails if the destination already exists.
            else:
                os.link(claimed, path)
        except FileExistsError:
            pass
        except OSError as error:
            raise OSError(f"Could not restore a concurrent restart request saved at {claimed}: {error}") from error
    claimed.unlink(missing_ok=True)
    claim_dir.rmdir()
    return matched


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if len(args) in (2, 3) and args[0] == "observe":
            latest_write_ns = int(args[2]) if len(args) == 3 else None
            print(request_identity(Path(args[1]), latest_write_ns))
        elif len(args) == 3 and args[0] == "complete":
            if consume_startup_request(Path(args[1]), args[2]):
                print("Earlier restart request completed by the verified startup.")
        else:
            raise ValueError("Expected observe PATH [LATEST_WRITE_NS] or complete PATH IDENTITY.")
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
