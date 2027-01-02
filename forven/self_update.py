"""In-app self-update via git.

Forven is run from a git checkout (users clone the repo and launch it with
``start_all``). This module lets the running app see when a newer version is
available and fast-forward the local checkout to it — the update pill, the
"What's new" panel and Settings → System → Updates all call into here.

There are two update channels:

- ``stable`` (the default): only *releases* are offered. A release is an
  annotated ``vX.Y.Z`` tag on a commit of the tracked branch, cut weekly by the
  release workflow. Its tag message carries the release notes (see
  ``parse_release_notes``), so an install gets them with a plain ``git fetch`` —
  no GitHub API calls.
- ``latest``: every commit on the tracked branch is offered as soon as it lands
  (the old behaviour; for the maintainer's own install and testers).

The channel comes from ``FORVEN_UPDATE_CHANNEL`` when set, otherwise from the
choice saved in Settings (``$FORVEN_HOME/update_channel.json``).

Applying an update is ``git fetch`` + ``git merge --ff-only <target>``, where
the target is the release's commit (stable) or the remote branch head (latest).
The process restart is handled by the ``start_all`` supervisor, which polls for
the restart sentinel this module writes.

Design choices, all on the side of "never surprise the operator":
- We track a fixed remote/branch (default ``origin``/``main``) — configurable
  via ``FORVEN_UPDATE_REMOTE`` / ``FORVEN_UPDATE_BRANCH``.
- We only ever fast-forward. A dirty working tree, local commits the target
  doesn't have, or sitting on a different branch all *block* the apply with a
  clear reason rather than rewriting the operator's state.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import forven

log = logging.getLogger("forven.self_update")

# Defense in depth: even though every git call uses argv (shell=False), reject
# operator-supplied remote/branch values that stray outside the safe charset.
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/\-]+$")
_GIT_REMOTE_RE = re.compile(r"^[A-Za-z0-9._\-]+$")
_RELEASE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

CHANNELS = ("stable", "latest")
DEFAULT_CHANNEL = "stable"

# How many releases the history list shows.
_HISTORY_LIMIT = 10
# How many pending commit subjects the latest channel lists.
_PENDING_COMMITS_LIMIT = 30
_NOTE_SECTIONS = ("New", "Fixes", "Safety")

# Serialize apply so two concurrent clicks can't race two merges.
_APPLY_LOCK = threading.Lock()

_FETCH_TIMEOUT_S = 60
_GIT_TIMEOUT_S = 30
# The update check calls several short-lived git commands in one go.  A
# console-subsystem executable launched by the windowless backend can otherwise
# create a visible console for each command on Windows, producing a burst of
# flashing command-prompt windows during page startup.
_GIT_CREATION_FLAGS = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
)


def _repo_root() -> Path:
    # self_update.py lives at <repo>/forven/self_update.py
    return Path(__file__).resolve().parents[1]


def _get_env(name: str, default: str = "") -> str:
    return str(os.environ.get(name, default) or "").strip()


def _target_remote() -> str:
    value = _get_env("FORVEN_UPDATE_REMOTE", "origin")
    if not _GIT_REMOTE_RE.fullmatch(value) or value.startswith(("-", ".")) or ".." in value or value.endswith((".", ".lock")):
        raise RuntimeError("Invalid FORVEN_UPDATE_REMOTE. Set it to a configured Git remote such as origin.")
    return value


def _target_branch() -> str:
    value = _get_env("FORVEN_UPDATE_BRANCH", "main")
    if (not _GIT_REF_RE.fullmatch(value) or value.startswith("-") or ".." in value
            or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in value.split("/"))):
        raise RuntimeError("Invalid FORVEN_UPDATE_BRANCH. Choose a branch name such as main.")
    return value


def _is_git_checkout() -> bool:
    return (_repo_root() / ".git").exists()


def _git(*args: str, timeout: int = _GIT_TIMEOUT_S, check: bool = True) -> subprocess.CompletedProcess:
    repo = str(_repo_root())
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            shell=False,
            timeout=timeout,
            creationflags=_GIT_CREATION_FLAGS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except FileNotFoundError as exc:  # git not installed / not on PATH
        raise RuntimeError("git executable not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {args[0] if args else ''} timed out after {timeout}s") from exc
    except OSError as exc:
        raise RuntimeError("Could not run Git. Check the installation and file permissions.") from exc
    if check and proc.returncode != 0:
        # Git diagnostics can echo authenticated remote URLs and private paths.
        action = "Check for conflicting local files before retrying." if args[0] == "merge" else "Check the repository and retry."
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode}). {action}")
    return proc


def _git_out(*args: str, timeout: int = _GIT_TIMEOUT_S) -> str:
    return _git(*args, timeout=timeout).stdout.strip()


def _install_id() -> str:
    from forven.config import FORVEN_HOME

    root = _repo_root()
    install = f"{root.resolve()}\0{Path(FORVEN_HOME).resolve()}"
    return hashlib.sha256(install.encode("utf-8", errors="surrogatepass")).hexdigest()


def capture_update_runtime() -> dict[str, str | None]:
    """Capture once at API startup, before an update can move the checkout.

    Each worker keeps its original commit even after a sibling fast-forwards
    HEAD. Release automation tags an existing commit without changing the
    package constant, so stable versions come from exact tags on that commit.
    """
    runtime: dict[str, str | None] = {
        "boot_id": uuid.uuid4().hex,
        "install_id": _install_id(),
        "boot_sha": None,
        "version": None,
    }
    if not _is_git_checkout():
        return runtime
    try:
        sha = _git_out("rev-parse", "--verify", "HEAD", timeout=2)
        if re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha):
            runtime["boot_sha"] = sha
            runtime["version"] = next(
                (tag["version"] for tag in _release_tags(timeout=2) if tag["sha"] == sha), None,
            )
    except (OSError, RuntimeError, ValueError):
        # Keep the API available, but never guess a missing commit or release.
        log.warning("Could not verify the running backend revision at startup")
    return runtime


def _is_ancestor(older: str, newer: str) -> bool:
    return _git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def restart_sentinel_path() -> Path:
    # Lives under the gitignored .tmp/ dir so its presence never dirties the
    # working tree (a dirty tree would otherwise block the next fast-forward).
    return _repo_root() / ".tmp" / "restart.request"


def _write_local_state(path: Path, payload: str) -> None:
    """The launcher and parallel requests must never see partial state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with draft.open("x", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)


def write_restart_sentinel(reason: str) -> str:
    """Drop a restart-request file the ``start_all`` supervisors poll for.

    We deliberately do NOT signal the process ourselves: ``start_all.sh`` tears
    the whole stack down when the backend exits, and a console-group signal on
    Windows could hit the launcher too. Letting the supervisor own the bounce is
    the only safe, cross-platform path — it kills just the backend and relaunches
    it on the freshly pulled code.
    """
    path = restart_sentinel_path()
    stamp = datetime.now(timezone.utc).isoformat()
    _write_local_state(path, f"{stamp} {reason}".strip() + "\n")
    return str(path)


# ---------------------------------------------------------------------------
# Channel
# ---------------------------------------------------------------------------


def _channel_file() -> Path:
    from forven.config import FORVEN_HOME

    return Path(FORVEN_HOME) / "update_channel.json"


def get_channel() -> dict[str, Any]:
    """Return ``{"channel", "locked"}``; ``locked`` means the env var decides."""
    env_value = _get_env("FORVEN_UPDATE_CHANNEL").lower()
    if env_value in CHANNELS:
        return {"channel": env_value, "locked": True}
    try:
        saved = json.loads(_channel_file().read_text(encoding="utf-8"))
        value = str(saved.get("channel") or "").strip().lower()
        if value in CHANNELS:
            return {"channel": value, "locked": False}
    except (OSError, ValueError, AttributeError):
        pass
    return {"channel": DEFAULT_CHANNEL, "locked": False}


def set_channel(channel: str) -> dict[str, Any]:
    value = str(channel or "").strip().lower()
    if value not in CHANNELS:
        raise ValueError(f"Unknown update channel {channel!r}; expected one of {', '.join(CHANNELS)}.")
    _write_local_state(_channel_file(), json.dumps({"channel": value}) + "\n")
    return get_channel()


# ---------------------------------------------------------------------------
# Releases
# ---------------------------------------------------------------------------


def parse_release_notes(message: str) -> dict[str, Any]:
    """Parse a release tag message into a title, urgency flag and sections.

    The release workflow writes messages like::

        Forven 0.2.0
        Urgent: no

        New:
        - Strategies show what they wait on
        Fixes:
        - ...

    A section starts at a ``New:`` / ``Fixes:`` / ``Safety:`` line or a
    ``## Heading`` (git strips ``#`` lines from tag messages unless the tag is
    made with ``--cleanup=verbatim``, so the release workflow uses the colon
    form). Anything outside a section lands in an untitled one, so a
    hand-written tag message still shows up as notes.
    """
    lines = (message or "").replace("\r\n", "\n").split("\n")
    # Drop a trailing signature block from signed tags.
    for idx, line in enumerate(lines):
        if line.startswith("-----BEGIN PGP SIGNATURE-----") or line.startswith("-----BEGIN SSH SIGNATURE-----"):
            lines = lines[:idx]
            break

    title = ""
    urgent = False
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if not title and not line.startswith(("#", "-", "*")):
            title = line
            continue
        lowered = line.lower()
        if lowered.startswith("urgent:"):
            urgent = lowered.split(":", 1)[1].strip() in {"yes", "true", "1"}
            continue
        header = ""
        if line.startswith("#"):
            header = line.lstrip("#").strip()
        elif line.endswith(":") and line[:-1].strip().title() in _NOTE_SECTIONS:
            header = line[:-1].strip().title()
        if header:
            current = {"title": header, "items": []}
            sections.append(current)
            continue
        if current is None:
            current = {"title": "", "items": []}
            sections.append(current)
        item = line[1:].strip() if line[:1] in {"-", "*"} else line
        if item:
            current["items"].append(item)
    return {
        "title": title,
        "urgent": urgent,
        "sections": [section for section in sections if section["items"]],
    }


def _release_tags(*, timeout: int = _GIT_TIMEOUT_S, merged: str = "") -> list[dict[str, Any]]:
    """Only annotated vX.Y.Z tags pointing to commits can identify a release."""
    out = _git_out(
        "for-each-ref",
        *([f"--merged={merged}"] if merged else []),
        "refs/tags",
        "--format=%(refname:strip=2)|%(objecttype)|%(*objecttype)|%(*objectname)|%(creatordate:iso-strict)|%(objectname)",
        timeout=timeout,
    )
    tags: list[dict[str, Any]] = []
    for row in out.splitlines():
        parts = row.split("|")
        if len(parts) != 6:
            continue
        name, kind, target_kind, peeled, date, annotation = parts
        match = _RELEASE_TAG_RE.match(name)
        if not match or kind != "tag" or target_kind != "commit":
            continue
        tags.append(
            {
                "tag": name,
                "annotation": annotation,
                "version": name[1:],
                "key": tuple(int(n) for n in match.groups()),
                "sha": peeled,
                "date": date,
            }
        )
    tags.sort(key=lambda t: t["key"], reverse=True)
    return tags


def _release_details(tag: dict[str, Any]) -> dict[str, Any]:
    # Read the exact annotation we compared, even if another fetch moves a ref.
    message = _git_out("cat-file", "tag", tag["annotation"]).partition("\n\n")[2]
    notes = parse_release_notes(message)
    return {
        "version": tag["version"],
        "tag": tag["tag"],
        "sha": tag["sha"],
        "sha_short": tag["sha"][:9],
        "date": tag["date"],
        "title": notes["title"] or f"Forven {tag['version']}",
        "urgent": notes["urgent"],
        "sections": notes["sections"],
    }


def _advertised_tags(remote: str) -> dict[str, str]:
    """Remote annotation IDs from the last successful atomic fetch."""
    prefix = f"refs/forven/updates/{remote}/"
    refs = _git_out("for-each-ref", "--format=%(refname)|%(objectname)", prefix)
    advertised = {}
    for row in refs.splitlines():
        name, _, annotation = row.partition("|")
        if name.startswith(prefix):
            advertised[name.removeprefix(prefix)] = annotation
    return advertised


def _verified_tag(remote: str, release: dict[str, Any]) -> bool:
    """Require the local annotation and commit to match the fetched tag.

    Being on the remote branch alone is insufficient. A local tag could point
    to any unreleased commit on that branch. Compare the tag objects too so
    the notes and urgent flag match what the remote advertised.
    """
    tag = release["tag"]
    cached = f"refs/forven/updates/{remote}/{tag}"
    try:
        return (
            _git_out("rev-parse", "--verify", cached + "^{tag}") ==
            _git_out("rev-parse", "--verify", f"refs/tags/{tag}^{{tag}}")
            and _git_out("rev-parse", "--verify", cached + "^{commit}") == release["sha"]
        )
    except RuntimeError:
        return False


def _current_version(current_sha: str, tags: list[dict[str, Any]]) -> tuple[str, int]:
    """Version label for HEAD and how many commits it sits past that release."""
    for tag in tags:
        if tag["sha"] == current_sha:
            return tag["version"], 0
    for tag in tags:
        if _is_ancestor(tag["sha"], current_sha):
            past = int(_git_out("rev-list", "--count", f"{tag['sha']}..{current_sha}") or "0")
            return tag["version"], past
    return getattr(forven, "__version__", ""), 0


# ---------------------------------------------------------------------------
# Check / apply
# ---------------------------------------------------------------------------


def _unsupported(reason: str, current_version: str, channel: dict[str, Any]) -> dict[str, Any]:
    return {
        "supported": False,
        "reason": reason,
        "current_version": current_version,
        "channel": channel["channel"],
        "channel_locked": channel["locked"],
        "update_available": False,
        "can_apply": False,
        "releases": [],
    }


def check_for_update(*, fetch: bool = True) -> dict[str, Any]:
    """Report how the local checkout compares to what its channel offers.

    Never mutates the checkout. ``fetch=False`` skips the network round-trip and
    compares against the last-known remote refs and tags (used for the
    lightweight page-load check so it can't hang the UI).
    """
    channel = get_channel()
    package_version = getattr(forven, "__version__", "")

    if not _is_git_checkout():
        return _unsupported(
            "This installation uses packaged files. Follow the upgrade guide to install a newer release.",
            package_version,
            channel,
        )

    try:
        remote = _target_remote()
        branch = _target_branch()
    except RuntimeError as exc:
        return _unsupported(str(exc), package_version, channel)
    remote_ref = f"refs/remotes/{remote}/{branch}"

    fetch_error = ""
    if fetch:
        try:
            # Keep a remote-specific copy of advertised release annotations.
            # Pruning is limited to the explicit tracking refspecs. Do not
            # prune local tags, overwrite conflicting tags or use partial refs.
            _git(
                "fetch", "--quiet", "--atomic", "--tags", "--prune", "--no-prune-tags",
                "--refmap=", remote, f"+refs/heads/{branch}:{remote_ref}",
                f"refs/tags/v*:refs/forven/updates/{remote}/v*", timeout=_FETCH_TIMEOUT_S,
            )
        except RuntimeError:
            fetch_error = "Could not verify updates. Check your connection and Git remote, then retry."
            log.info("self-update fetch failed")

    base: dict[str, Any] = {
        "supported": True,
        "package_version": package_version,
        "fetch_failed": bool(fetch_error),
        "cached": not fetch or bool(fetch_error),
        "install_id": _install_id(),
        "channel": channel["channel"],
        "channel_locked": channel["locked"],
        "target_branch": branch,
        "target_remote": remote,
        "update_available": False,
        "can_apply": False,
        "releases": [],
    }

    try:
        current_sha = _git_out("rev-parse", "HEAD")
        current_branch = _git_out("rev-parse", "--abbrev-ref", "HEAD")
        dirty = bool(_git_out("status", "--porcelain", "--untracked-files=no"))

        # The remote-tracking ref may not exist (e.g. branch never fetched).
        remote_known = _git("rev-parse", "--verify", "--quiet", remote_ref, check=False).returncode == 0

        # Releases must live on the tracked branch; a stray tag elsewhere is ignored.
        tags = _release_tags(merged=remote_ref) if remote_known else []
        advertised = _advertised_tags(remote)
        verified = [tag for tag in tags if advertised.get(tag["tag"]) == tag["annotation"]]
        current_version, commits_past_release = _current_version(current_sha, verified)
        releases = [_release_details(tag) for tag in verified[:_HISTORY_LIMIT]]
    except RuntimeError as exc:
        return {**base, "reason": str(exc), "current_version": package_version}

    base.update(
        {
            "current_version": current_version,
            "commits_past_release": commits_past_release,
            "current_branch": current_branch,
            "on_target_branch": current_branch == branch,
            "current_sha": current_sha,
            "current_sha_short": current_sha[:9],
            "dirty": dirty,
            "releases": releases,
            "latest_release": releases[0] if releases else None,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    if not remote_known:
        return {**base, "reason": fetch_error or f"Remote ref {remote_ref} is unknown locally."}

    if channel["channel"] == "stable" and tags and tags[0] not in verified:
        reason = fetch_error or (
            "Could not verify the newest local release tag. Check for updates again. "
            "If this persists, review the remote and local tags before installing."
        )
        return {**base, "blocked_reason": reason, "reason": reason}

    try:
        if channel["channel"] == "stable":
            target = _stable_target(current_sha, releases)
        else:
            target = _latest_target(current_sha, remote_ref)
    except RuntimeError as exc:
        return {**base, "reason": str(exc)}

    update_available = target["update_available"]

    # We only ever fast-forward. Spell out why an available update can't be
    # applied so the UI can tell the operator what to fix.
    blocked_reason = fetch_error
    if update_available and not blocked_reason:
        if current_branch != branch:
            blocked_reason = (
                f"You're on branch '{current_branch}', but the updater tracks '{branch}'. "
                f"Switch to '{branch}' to update from inside the app."
            )
        elif target["ahead"] > 0:
            blocked_reason = (
                f"This copy has {target['ahead']} local commit(s) the update doesn't have, so it can't "
                "fast-forward. Back up your work and reconcile the branches before retrying."
            )
        elif dirty:
            blocked_reason = "This copy has uncommitted changes. Commit or stash them, then update."

    if update_available and not blocked_reason:
        blocked_reason = _runtime_block(target["target_sha"])

    reason = fetch_error
    if not reason and channel["channel"] == "stable" and not releases:
        reason = "No releases have been published yet."

    return {
        **base,
        **target,
        "reason": reason,
        "blocked_reason": blocked_reason,
        "can_apply": update_available and not blocked_reason,
        "urgent": bool(update_available and target.get("urgent")),
    }


def _runtime_block(target_sha: str) -> str:
    """Check the prospective Python environment before changing a running checkout."""
    import platform
    import tomllib

    from forven import preflight

    instructions = "Use a fresh environment and the maintenance procedure in docs/UPGRADE.md."
    try:
        from packaging.requirements import Requirement
        from packaging.specifiers import SpecifierSet

        if not _git_out("ls-tree", "--name-only", target_sha, "--", "pyproject.toml"):
            if (_repo_root() / "pyproject.toml").exists():
                return f"The update is missing its Python manifest. {instructions}"
            return ""
        project = tomllib.loads(_git_out("show", f"{target_sha}:pyproject.toml"))["project"]
        if platform.python_version() not in SpecifierSet(project.get("requires-python", "")):
            return f"The update requires a different Python version. {instructions}"
        requirements = project["dependencies"]
        if not isinstance(requirements, list):
            raise ValueError("Invalid dependency list")
        for spec in requirements:
            Requirement(spec)  # The bootstrap checker tolerates malformed specifications.
        if preflight._problems(requirements, preflight._installed_version) or preflight._json_present():
            return f"The update requires a change to the running Python environment. {instructions}"
    except (ImportError, RuntimeError, KeyError, TypeError, ValueError, AttributeError):
        return f"Could not verify the update's Python requirements. {instructions}"
    return ""


def _stable_target(current_sha: str, releases: list[dict[str, Any]]) -> dict[str, Any]:
    """Offer the newest release when this checkout is behind it."""
    if not releases:
        return {"update_available": False, "ahead": 0, "behind": 0, "target_sha": None}
    latest = releases[0]
    target_sha = latest["sha"]
    behind = int(_git_out("rev-list", "--count", f"{current_sha}..{target_sha}") or "0")
    ahead = int(_git_out("rev-list", "--count", f"{target_sha}..{current_sha}") or "0")
    # Releases this update brings, newest first: every newer release whose
    # commit HEAD doesn't have yet. An urgent one among them makes the whole
    # update urgent.
    pending = [r for r in releases if r["sha"] != current_sha and not _is_ancestor(r["sha"], current_sha)]
    update_available = behind > 0
    return {
        "update_available": update_available,
        "behind": behind,
        "ahead": ahead,
        "target_sha": target_sha,
        "target_sha_short": target_sha[:9],
        "target_version": latest["version"] if update_available else None,
        "pending_releases": pending if update_available else [],
        "urgent": any(r["urgent"] for r in pending) if update_available else False,
    }


def _latest_target(current_sha: str, remote_ref: str) -> dict[str, Any]:
    """Offer the head of the tracked branch, listing the commits it brings."""
    target_sha = _git_out("rev-parse", remote_ref)
    behind = int(_git_out("rev-list", "--count", f"HEAD..{remote_ref}") or "0")
    ahead = int(_git_out("rev-list", "--count", f"{remote_ref}..HEAD") or "0")
    subjects = _git_out(
        "log",
        f"--max-count={_PENDING_COMMITS_LIMIT}",
        "--first-parent",
        "--format=%s",
        f"HEAD..{remote_ref}",
    )
    return {
        "update_available": behind > 0,
        "behind": behind,
        "ahead": ahead,
        "target_sha": target_sha,
        "target_sha_short": target_sha[:9],
        "target_version": None,
        "pending_commits": [line for line in subjects.splitlines() if line.strip()],
        "latest_commit_subject": _git_out("log", "-1", "--format=%s", remote_ref),
        "latest_commit_date": _git_out("log", "-1", "--format=%cI", remote_ref),
    }


def apply_update(*, fetch: bool = True, expected: dict[str, str | None] | None = None) -> dict[str, Any]:
    """Fast-forward the checkout to what its channel offers.

    Returns a dict whose ``restart_pending`` flag tells the caller whether new
    code was pulled and the process should restart. Raises ``RuntimeError`` only
    on unexpected git failures; expected refusals (dirty tree, wrong branch,
    nothing to do) come back as a structured ``blocked``/``noop`` status.
    ``fetch=False`` applies what the last check downloaded (the UI's Install
    step runs right after its Download step).
    """
    if not _APPLY_LOCK.acquire(blocking=False):
        return {"status": "busy", "restart_pending": False, "reason": "An update is already in progress."}
    try:
        status = check_for_update(fetch=fetch)

        if not status.get("supported"):
            return {"status": "unsupported", "restart_pending": False, "reason": status.get("reason", "")}
        if status.get("fetch_failed") or status.get("blocked_reason"):
            return {"status": "blocked", "restart_pending": False, "reason": status.get("blocked_reason") or status["reason"]}
        if expected is not None:
            # Compare under the apply lock. Never pass caller-supplied refs
            # or revisions to Git, even when they match the reviewed offer.
            fields = ("install_id", "current_sha", "target_sha", "target_version", "channel",
                      "target_remote", "target_branch")
            if expected != {key: status.get(key) for key in fields}:
                return {
                    "status": "blocked", "restart_pending": False,
                    "reason": "The update or installation changed. Review the new details before installing.",
                }
        if not status.get("update_available"):
            return {
                "status": "noop",
                "restart_pending": False,
                "reason": status.get("reason") or "Already up to date.",
                "current_sha": status.get("current_sha"),
            }
        if not status.get("can_apply"):
            return {"status": "blocked", "restart_pending": False, "reason": status.get("blocked_reason", "")}

        from_sha = status.get("current_sha", "")
        target_sha = status["target_sha"]
        remote = status["target_remote"]
        remote_ref = f"refs/remotes/{remote}/{status['target_branch']}"
        if status["channel"] == "stable":
            verified = _verified_tag(remote, status["latest_release"]) and _is_ancestor(target_sha, remote_ref)
        else:
            verified = _git_out("rev-parse", "--verify", remote_ref) == target_sha
        if not verified:
            return {"status": "blocked", "restart_pending": False, "reason": "Update verification changed. Check again."}
        if (_git_out("rev-parse", "HEAD") != from_sha
                or _git_out("rev-parse", "--abbrev-ref", "HEAD") != status["target_branch"]
                or _git_out("status", "--porcelain", "--untracked-files=no")):
            return {"status": "blocked", "restart_pending": False, "reason": "The checkout changed. Check again."}

        log.info("self-update (%s): git merge --ff-only %s", status["channel"], target_sha[:9])
        # Git normally lets a merge overwrite ignored files. A profile can
        # keep its private configuration and custom source inside the checkout.
        _git("merge", "--ff-only", "--no-overwrite-ignore", target_sha, timeout=_FETCH_TIMEOUT_S)
        to_sha = _git_out("rev-parse", "HEAD")
        if to_sha != target_sha:
            return {
                "status": "failed", "restart_pending": False,
                "reason": "The checkout does not match the reviewed update. Inspect the installation before restarting.",
            }

        restart_pending = from_sha != to_sha
        if restart_pending:
            try:
                write_restart_sentinel(f"self-update {from_sha[:9]}->{to_sha[:9]}")
            except OSError:
                return {
                    "status": "failed",
                    "restart_pending": False,
                    "from_sha": from_sha,
                    "to_sha": to_sha,
                    "reason": (
                        "The update was installed but the launcher could not be notified. "
                        "Check write permissions for .tmp and restart Forven manually."
                    ),
                }

        log.info("self-update applied: %s -> %s", from_sha[:9], to_sha[:9])
        return {
            "status": "updated",
            "restart_pending": restart_pending,
            "channel": status["channel"],
            "from_version": status.get("current_version"),
            "to_version": status.get("target_version"),
            "from_sha": from_sha,
            "to_sha": to_sha,
            "from_sha_short": from_sha[:9],
            "to_sha_short": to_sha[:9],
        }
    finally:
        _APPLY_LOCK.release()
