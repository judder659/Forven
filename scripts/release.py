"""Cut a Forven release: tag a tested commit of main, publish notes, post to Discord.

Run by .github/workflows/release.yml (weekly on Monday, or by hand for an
urgent hotfix). Standard library only, so it needs no install step.

A release is an annotated ``vX.Y.Z`` tag whose message carries the notes the
in-app updater shows (see ``forven.self_update.parse_release_notes``)::

    Forven 0.3.0
    Urgent: no

    New:
    - Strategies show what they wait on
    Fixes:
    - ...

Weekly releases bump the minor version and only tag a commit that passed both
the normal CI and the nightly Windows full suite. Hotfixes bump the patch
version and need only the normal CI.
For a read-only major rehearsal, use --kind major --dry-run --candidate SHA
with a full commit ID. This uses local tags and committed release notes.

Notes come from, in order: a hand-written ``docs/release-notes/vX.Y.Z.md``;
notes an AI model writes from the merged PRs when RELEASE_NOTES_API_KEY is set
(any OpenAI-compatible endpoint, OpenRouter by default); or the PR titles.

Environment: GITHUB_TOKEN, GITHUB_REPOSITORY, and optionally
DISCORD_RELEASE_WEBHOOK, RELEASE_NOTES_API_KEY, RELEASE_NOTES_BASE_URL and
RELEASE_NOTES_MODEL. ``--dry-run`` prints what it would do.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from typing import Any

TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
MERGE_RE = re.compile(r"^Merge pull request #(\d+) from ")
SQUASH_RE = re.compile(r"^(?P<title>.+?) \(#(?P<number>\d+)\)$")

# How a PR title is sorted into the notes. Order matters: Safety wins.
SAFETY_WORDS = re.compile(
    r"\b(live|mainnet|real money|risk|halt|kill switch|orders|probation|security|secret|leak)\b",
    re.IGNORECASE,
)
FIX_WORDS = re.compile(
    r"^(fix|fixes|fixed|stop|stops|keep|keeps|don't|do not|repair|restore|handle|guard|prevent|correct)\b",
    re.IGNORECASE,
)
SECTIONS = ("New", "Fixes", "Safety")
_APSW_UPGRADE = (
    "Before updating, stop Forven and back up your installation as described in docs/UPGRADE.md. "
    "The v1.2.0 update helper on the release page can install and verify APSW in a dedicated environment."
)

CI_WORKFLOW = "ci.yml"
WINDOWS_WORKFLOW = "windows-full.yml"
DISCORD_DESCRIPTION_LIMIT = 4096
DISCORD_SUMMARY_LIMIT = 4000

NOTES_BASE_URL = "https://openrouter.ai/api/v1"
NOTES_MODEL = "anthropic/claude-sonnet-4.5"
NOTES_TIMEOUT_SECONDS = 180
NOTES_BODY_LIMIT = 1200
NOTES_MAX_ITEMS = 20
NOTES_ITEM_LIMIT = 300
NOTES_DIR = os.path.join("docs", "release-notes")
NOTES_INSTRUCTIONS = """\
You write the release notes for Forven, a self-hosted crypto trading research app.
Its users are traders, not developers. Below are the pull requests merged since the
last release. Write notes in this exact format and nothing else:

New:
- one line per change
Fixes:
- one line per change
Safety:
- one line per change

Rules:
- Plain words a trader understands. Say what changes for the user, not how the code changed.
- Merge related PRs into one line. Leave out PRs users would never notice (tests, CI,
  refactors, docs, internal tooling) unless they change what users see.
- Safety is for anything touching real money, live trading, risk limits, keys or security.
- Use only facts stated in the PRs. Never invent features, numbers or settings.
- At most {max_items} lines in total, each under {item_limit} characters. Omit an empty section.
"""


# ---------------------------------------------------------------------------
# Pure helpers (unit tested)
# ---------------------------------------------------------------------------


def parse_version(tag: str) -> tuple[int, int, int] | None:
    match = TAG_RE.match(tag.strip())
    return tuple(int(n) for n in match.groups()) if match else None  # type: ignore[return-value]


def next_version(last: tuple[int, int, int] | None, kind: str) -> str:
    """Weekly releases bump the minor version, hotfixes the patch."""
    if kind == "major":
        return f"{last[0] + 1 if last else 1}.0.0"
    if last is None:
        return "0.2.0"
    major, minor, patch = last
    if kind == "hotfix":
        return f"{major}.{minor}.{patch + 1}"
    return f"{major}.{minor + 1}.0"


def classify(title: str) -> str:
    if SAFETY_WORDS.search(title):
        return "Safety"
    if FIX_WORDS.search(title):
        return "Fixes"
    return "New"


def group_titles(titles: list[str]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {name: [] for name in SECTIONS}
    for title in titles:
        clean = title.strip().rstrip(".")
        if clean:
            grouped[classify(clean)].append(clean)
    return grouped


def tag_message(version: str, grouped: dict[str, list[str]], urgent: bool) -> str:
    lines = [f"Forven {version}", f"Urgent: {'yes' if urgent else 'no'}", ""]
    for name in SECTIONS:
        if grouped.get(name):
            lines.append(f"{name}:")
            lines.extend(f"- {item}" for item in grouped[name])
    return "\n".join(lines).rstrip() + "\n"


def _needs_maintenance(version: str, grouped: dict[str, list[str]]) -> bool:
    return version == "1.0.0" or _APSW_UPGRADE in grouped.get("Safety", [])


def release_markdown(
    version: str, grouped: dict[str, list[str]], urgent: bool, *, announcement: str | None = None,
) -> str:
    lines: list[str] = []
    if _needs_maintenance(version, grouped):
        guide = f"https://github.com/judder659/Forven/blob/v{version}"
        apsw_upgrade = _APSW_UPGRADE in grouped.get("Safety", [])
        action = ("Verify the restore before restarting." if apsw_upgrade else
                  "Use a fresh environment and verify the restore before restarting.")
        lines.append(f"**Before upgrading**, follow the [maintenance and backup guide]({guide}/docs/UPGRADE.md). "
                     f"{action}\n")
        if apsw_upgrade:
            lines.append("Eligible v1.2.0 installations can use the [one-time update helper]"
                         f"({guide}/scripts/prepare_v12_update.py) to install and verify APSW. "
                         "Use a fresh environment for other installations.\n")
    if urgent:
        lines += ["**Urgent update.** Install it as soon as you can.", ""]
    if announcement is not None:
        # The release page already supplies the version heading.
        lines += [announcement.partition("\n")[2].strip(), "", "<details>", "<summary>Detailed changes</summary>", ""]
    for name in SECTIONS:
        if grouped.get(name):
            lines.append(f"### {name}")
            lines.extend(f"- {item}" for item in grouped[name])
            lines.append("")
    if announcement is not None:
        lines.append("</details>")
    if not _needs_maintenance(version, grouped):
        lines.append("Update from the pill in Forven's top bar, or Settings > System > Updates.")
    return "\n".join(lines)


def discord_payload(
    version: str, grouped: dict[str, list[str]], urgent: bool, url: str, *, announcement: str | None = None,
) -> dict[str, Any]:
    title = f"{'Urgent update: ' if urgent else ''}Forven {version}"
    if announcement is not None:
        heading, _, body = announcement.partition("\n")
        if heading != f"# 🚀 Forven {version}" or not body.strip():
            raise ValueError("Expected a versioned announcement heading and body")
        title = heading.removeprefix("# ")
        # Embed descriptions support bold text and literal bullets reliably.
        description = re.sub(r"^#{2,3} (.+)$", r"**\1**", body.strip(), flags=re.MULTILINE)
        description = re.sub(r"^- ", "• ", description, flags=re.MULTILINE)
        if f"](https://github.com/judder659/Forven/blob/v{version}/docs/UPGRADE.md)" not in description:
            raise ValueError("The announcement must link to the upgrade guide for this version")
        # Count astral emoji conservatively. Never clip a reviewed announcement.
        if len(description.encode("utf-16-le")) // 2 > DISCORD_DESCRIPTION_LIMIT:
            raise ValueError("The announcement exceeds the Discord embed description limit")
    else:
        parts: list[str] = []
        for name in SECTIONS:
            if grouped.get(name):
                parts.append(f"**{name}**\n" + "\n".join(f"• {item}" for item in grouped[name]))
        description = "\n\n".join(parts) or "Maintenance release."
        if len(description) > DISCORD_SUMMARY_LIMIT:
            description = description[: DISCORD_SUMMARY_LIMIT - 30].rsplit("\n", 1)[0] + "\n… and more in the full notes"
    return {
        "username": "Forven releases",
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": title,
                "url": url,
                "description": description,
                "color": 0xF59E0B if urgent else 0x34D399,
                "footer": {"text": (f"Read the {version} upgrade guide and back up before updating."
                                    if _needs_maintenance(version, grouped) else "Update from the pill in Forven's top bar")},
            }
        ],
    }


def parse_notes_file(text: str) -> dict[str, list[str]]:
    """Read hand-written notes: ``New:`` / ``Fixes:`` / ``Safety:`` headers, ``- `` items."""
    grouped: dict[str, list[str]] = {name: [] for name in SECTIONS}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = line.rstrip(":").strip().title()
        if line.endswith(":") and header in grouped:
            current = header
        elif line[:1] in {"-", "*"} and current is not None:
            item = line[1:].strip()
            if item:
                grouped[current].append(item)
    return grouped


def notes_prompt(prs: list[tuple[str, str]], example: str | None) -> str:
    parts = [NOTES_INSTRUCTIONS.format(max_items=NOTES_MAX_ITEMS, item_limit=NOTES_ITEM_LIMIT)]
    if example:
        parts.append("Notes from an earlier release, for tone and length:\n\n" + example.strip())
    parts.append("Merged pull requests:")
    for title, body in prs:
        body = body.split("\n---\n")[0].strip()[:NOTES_BODY_LIMIT]
        parts.append(f"## {title}\n{body}".rstrip())
    return "\n\n".join(parts)


def accept_ai_notes(text: str) -> dict[str, list[str]] | None:
    """Parse a model's notes; None unless they are well formed and within limits."""
    grouped = parse_notes_file(text)
    items = [item for name in SECTIONS for item in grouped[name]]
    if not items or len(items) > NOTES_MAX_ITEMS:
        return None
    if any(len(item) > NOTES_ITEM_LIMIT for item in items):
        return None
    return grouped


def pr_number(subject: str) -> int | None:
    for regex, group in ((MERGE_RE, 1), (SQUASH_RE, "number")):
        match = regex.match(subject)
        if match:
            return int(match.group(group))
    return None


def squash_title(subject: str) -> str:
    match = SQUASH_RE.match(subject)
    return match.group("title") if match else subject


# ---------------------------------------------------------------------------
# git + GitHub
# ---------------------------------------------------------------------------


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, encoding="utf-8").stdout.strip()


def is_ancestor(older: str, newer: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], capture_output=True).returncode == 0


def last_release() -> tuple[str, tuple[int, int, int]] | None:
    tags = [(t, parse_version(t)) for t in git("tag", "--list", "v*").splitlines()]
    tags = [(t, v) for t, v in tags if v is not None]
    if not tags:
        return None
    return max(tags, key=lambda item: item[1])  # type: ignore[arg-type,return-value]


def github(path: str, method: str = "GET", body: dict | None = None) -> Any:
    repo = os.environ["GITHUB_REPOSITORY"]
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b"null")


def green_shas(workflow: str, event: str | None = None, limit: int = 30) -> list[str]:
    """Head commits of the workflow's successful runs on main, newest first."""
    query = f"?branch=main&status=success&per_page={limit}"
    if event:
        query += f"&event={event}"
    runs = github(f"/actions/workflows/{workflow}/runs{query}").get("workflow_runs", [])
    return [run["head_sha"] for run in runs]


def pick_commit(kind: str, after: str | None) -> str | None:
    """Newest main commit that passed the checks this kind of release needs."""
    ci_green = set(green_shas(CI_WORKFLOW, event="push", limit=60))
    if kind == "hotfix":
        candidates = [sha for sha in git("rev-list", "--first-parent", "-60", "origin/main").splitlines()]
        candidates = [sha for sha in candidates if sha in ci_green]
    else:
        candidates = [sha for sha in green_shas(WINDOWS_WORKFLOW, limit=10) if sha in ci_green]
    for sha in candidates:
        if after is None or (sha != git("rev-parse", f"{after}^{{commit}}") and not is_ancestor(sha, after)):
            return sha
    return None


def unreleased_count(after: str | None) -> int:
    """First-parent commits on main the last release lacks, old enough to have been checked.

    A commit under 36 hours old may simply not have had its nightly run yet,
    so it does not count as held back.
    """
    span = f"{after}..origin/main" if after else "origin/main"
    try:
        return int(git("rev-list", "--first-parent", "--count", "--before=36 hours ago", span))
    except (subprocess.CalledProcessError, ValueError):
        return 0


def merged_prs(since: str | None, until: str) -> list[tuple[str, str]]:
    """(title, description) of each change merged into main since the last release."""
    if since:
        subjects = git("log", "--first-parent", "--format=%s", f"{since}..{until}").splitlines()
    else:
        # The first release: cover the last week rather than all history.
        subjects = git("log", "--first-parent", "--since=7 days ago", "--format=%s", until).splitlines()
    prs: list[tuple[str, str]] = []
    for subject in subjects:
        number = pr_number(subject)
        if number is not None:
            try:
                pull = github(f"/pulls/{number}")
                prs.append((pull["title"], pull.get("body") or ""))
                continue
            except (urllib.error.URLError, KeyError):
                pass
        prs.append((squash_title(subject), ""))
    return prs


def latest_notes_example() -> str | None:
    """The newest hand-written notes file, shown to the model as a style example."""
    if not os.path.isdir(NOTES_DIR):
        return None
    files = [(parse_version(name[:-3]), name) for name in os.listdir(NOTES_DIR) if name.endswith(".md")]
    files = [(v, name) for v, name in files if v is not None]
    if not files:
        return None
    with open(os.path.join(NOTES_DIR, max(files)[1]), encoding="utf-8") as fh:
        return fh.read()


def ai_notes(prs: list[tuple[str, str]]) -> dict[str, list[str]] | None:
    """Ask an OpenAI-compatible model for plain-English notes; None when unset or unusable."""
    key = os.environ.get("RELEASE_NOTES_API_KEY", "").strip()
    if not key:
        return None
    base_url = (os.environ.get("RELEASE_NOTES_BASE_URL") or NOTES_BASE_URL).strip().rstrip("/")
    model = (os.environ.get("RELEASE_NOTES_MODEL") or NOTES_MODEL).strip()
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        method="POST",
        data=json.dumps(
            {
                "model": model,
                "messages": [{"role": "user", "content": notes_prompt(prs, latest_notes_example())}],
                "temperature": 0.2,
            }
        ).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "forven-release",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=NOTES_TIMEOUT_SECONDS) as response:
            text = json.loads(response.read())["choices"][0]["message"]["content"]
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"::warning::AI release notes failed ({model}): {exc}; using PR titles.")
        return None
    grouped = accept_ai_notes(text or "")
    if grouped is None:
        print(f"::warning::AI release notes from {model} were not usable; using PR titles.")
    return grouped


def post_discord(webhook: str, payload: dict[str, Any]) -> None:
    request = urllib.request.Request(
        webhook,
        method="POST",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "forven-release"},
    )
    urllib.request.urlopen(request, timeout=30).close()


def _declared_version(sha: str) -> str:
    return tomllib.loads(git("show", f"{sha}:pyproject.toml"))["project"]["version"]


def _requires_apsw(ref: str) -> bool:
    project = tomllib.loads(git("show", f"{ref}:pyproject.toml"))["project"]
    return any(re.match(r"^apsw(?![\w.-])", spec.strip(), re.IGNORECASE) for spec in project.get("dependencies", []))


def _aligned_major(sha: str, version: str) -> bool:
    package = json.loads(git("show", f"{sha}:frontend/package.json"))
    lock = json.loads(git("show", f"{sha}:frontend/package-lock.json"))
    backend = git("show", f"{sha}:forven/__init__.py")
    return (
        _declared_version(sha) == package["version"] == lock["version"]
        == lock["packages"][""]["version"] == version
        and re.search(r'^__version__ = "' + re.escape(version) + r'"$', backend, re.MULTILINE) is not None
    )


def major_release(sha: str, approval: str | None = None) -> int:
    """Never fall back to a different green revision or infer publication consent."""
    if git("rev-parse", "HEAD") != sha:
        print("HOLD — check out the specified candidate first.")
        return 1
    previous = last_release()
    if not previous:
        print("HOLD — no previous release tag available.")
        return 1
    previous_sha = git("rev-parse", f"{previous[0]}^{{commit}}")
    if previous_sha == sha or not is_ancestor(previous_sha, sha):
        print("HOLD — candidate must follow the latest local release tag.")
        return 1
    version = next_version(previous[1], "major")
    path = f"docs/release-notes/v{version}.md"
    try:
        notes = parse_notes_file(git("show", f"{sha}:{path}"))
    except subprocess.CalledProcessError:
        print(f"HOLD — missing {path} at the specified commit.")
        return 1
    if not all(notes.values()):
        print(f"HOLD — complete all sections of {path}.")
        return 1
    if not _aligned_major(sha, version):
        print("HOLD — package and release versions disagree.")
        return 1
    if approval is not None and not (
        approval == f"v{version}@{sha}"
        and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.getenv("GITHUB_REF") == "refs/heads/main"
        and os.getenv("GITHUB_SHA") == sha
    ):
        print("HOLD — major publication requires explicit approval for this version and main revision.")
        return 1
    print(f"{'Preview only' if approval is None else 'Major candidate'} — {sha} after {previous[0]}")
    print(tag_message(version, notes, False))
    announcement = None
    if version == "1.0.0":
        # Verify the exact text from the tested commit before any publication writes.
        announcement_path = f"docs/release-notes/announcements/v{version}.md"
        try:
            announcement = git("show", f"{sha}:{announcement_path}")
            embed = discord_payload(version, notes, False, "", announcement=announcement)["embeds"][0]
        except subprocess.CalledProcessError:
            print(f"HOLD — missing {announcement_path} at the specified commit.")
            return 1
        except ValueError as exc:
            print(f"HOLD — invalid {announcement_path}. {exc}")
            return 1
        print("Discord preview", embed["title"], embed["description"], embed["footer"]["text"], sep="\n")
    if not all(os.getenv(key) for key in ("GITHUB_REPOSITORY", "GITHUB_TOKEN")):
        print("HOLD — offline preview. CI and Windows results are unverified.")
        return 1
    try:
        if github("/commits/main").get("sha") != sha:
            print("HOLD — candidate differs from current main.")
            return 1
        for workflow, events in ((CI_WORKFLOW, ("push",)), (WINDOWS_WORKFLOW, ("schedule", "workflow_dispatch"))):
            query = f"?branch=main&head_sha={sha}"
            if workflow == CI_WORKFLOW:
                query += "&event=push"
            # Look at the newest run, including pending or failed reruns.
            runs = github(f"/actions/workflows/{workflow}/runs{query}&per_page=1").get("workflow_runs") or []
            latest = runs[0] if runs else {}
            if not (latest.get("head_sha") == sha and latest.get("head_branch") == "main"
                    and latest.get("event") in events and latest.get("status") == "completed"
                    and latest.get("conclusion") == "success"):
                print(f"HOLD — no current passing {workflow} result for this revision.")
                return 1
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        print("HOLD — could not verify the release checks.")
        return 1
    if approval is None:
        print("CI and Windows passed for this preview. No publication was attempted.")
        return 0
    # Check again at the write boundary. Both the branch and release history
    # must still be the ones verified above.
    git("fetch", "--quiet", "--tags", "origin", "main")
    if last_release() != previous or github("/commits/main").get("sha") != sha:
        print("HOLD — release history or main moved during verification.")
        return 1
    return _publish(sha, version, notes, False, announcement=announcement)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kind", choices=("weekly", "hotfix", "major"), default="weekly")
    parser.add_argument("--urgent", action="store_true", help="Mark the release urgent (hotfixes)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--candidate", help="Full commit ID for a major rehearsal")
    parser.add_argument("--approve-major", help="Manual dispatch only, vX.Y.Z@<full SHA>")
    args = parser.parse_args(argv)
    if args.kind == "major":
        if args.urgent or not re.fullmatch(r"[0-9a-f]{40}", args.candidate or ""):
            parser.error("major requires --candidate <full SHA> and disallows --urgent")
        if args.dry_run == bool(args.approve_major):
            parser.error("major requires exactly one of --dry-run or --approve-major")
        return major_release(args.candidate, args.approve_major or None)
    if args.candidate is not None or args.approve_major is not None:
        parser.error("candidate and approval are only available for major releases")

    git("fetch", "--quiet", "--tags", "origin", "main")
    previous = last_release()
    previous_tag = previous[0] if previous else None

    sha = pick_commit(args.kind, previous_tag)
    if sha is None:
        waiting = unreleased_count(previous_tag)
        if waiting:
            # Fail the run so the owner hears about it: a red required check
            # (say, the nightly Windows suite) otherwise holds back every
            # release in silence while the schedule keeps reporting success.
            checks = "CI" if args.kind == "hotfix" else "CI and the nightly Windows suite"
            print(
                f"::error::{waiting} change(s) merged since {previous_tag or 'the start'} are waiting, "
                f"but no commit has passed {checks}. Nothing was released; fix the failing check."
            )
            return 0 if args.dry_run else 1
        print("Nothing merged since the last release; nothing to release.")
        return 0

    # The weekly picker can select an older successful SHA. Guard both
    # main and that target so neither can cross a major release boundary.
    last_major = previous[1][0] if previous else 0
    for ref in ("origin/main", sha):
        if int(_declared_version(ref).split(".", 1)[0]) != last_major:
            print("HOLD — weekly and hotfix releases cannot cross the major version boundary.")
            return 1
    prs = merged_prs(previous_tag, sha)
    if not prs:
        print("Nothing merged since the last release; skipping.")
        return 0

    version = next_version(previous[1] if previous else None, args.kind)
    urgent = args.urgent
    # A hand-written docs/release-notes/vX.Y.Z.md, when one is committed for
    # this version, replaces the AI-written or PR-title notes.
    notes_file = os.path.join(NOTES_DIR, f"v{version}.md")
    if os.path.isfile(notes_file):
        with open(notes_file, encoding="utf-8") as fh:
            grouped = parse_notes_file(fh.read())
        print(f"Using hand-written notes from {notes_file}")
    elif (written := ai_notes(prs)) is not None:
        grouped = written
        print("Using notes written by the AI model from the merged PRs")
    else:
        grouped = group_titles([title for title, _ in prs])
    # An older updater reads the tag before it can load the new code. A stock
    # environment without APSW will refuse this update at preflight.
    if previous_tag and _requires_apsw(sha) and not _requires_apsw(previous_tag):
        grouped["Safety"] = [_APSW_UPGRADE, *grouped.get("Safety", [])]
    message = tag_message(version, grouped, urgent)
    print(f"Releasing v{version} at {sha[:9]} (previous: {previous_tag or 'none'})\n")
    print(message)
    if args.dry_run:
        return 0

    return _publish(sha, version, grouped, urgent)


def _publish(
    sha: str, version: str, grouped: dict[str, list[str]], urgent: bool, *, announcement: str | None = None,
) -> int:
    message = tag_message(version, grouped, urgent)
    git("tag", "-a", f"v{version}", sha, "-m", message)
    git("push", "origin", f"v{version}")
    release = github(
        "/releases",
        method="POST",
        body={
            "tag_name": f"v{version}",
            "name": f"Forven {version}{' (urgent)' if urgent else ''}",
            "body": release_markdown(version, grouped, urgent, announcement=announcement),
        },
    )
    print(f"Published {release.get('html_url')}")

    webhook = os.environ.get("DISCORD_RELEASE_WEBHOOK", "").strip()
    if webhook:
        try:
            payload = discord_payload(version, grouped, urgent, release.get("html_url", ""), announcement=announcement)
            post_discord(webhook, payload)
            print("Posted to Discord.")
        except urllib.error.URLError as exc:
            # The release is out; a missed Discord post shouldn't fail the run.
            print(f"::warning::Discord post failed: {exc}")
    else:
        print("DISCORD_RELEASE_WEBHOOK not set; skipped the Discord post.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
