from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from forven import config as forven_config
from forven import self_update


def test_git_uses_configured_creation_flags(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(self_update.subprocess, "run", fake_run)

    result = self_update._git("rev-parse", "HEAD")

    assert result.stdout == "ok\n"
    assert captured["shell"] is False
    assert captured["creationflags"] == self_update._GIT_CREATION_FLAGS


def test_windows_git_creation_flags_hide_console():
    if self_update.os.name != "nt":
        return

    assert self_update._GIT_CREATION_FLAGS & getattr(
        subprocess,
        "CREATE_NO_WINDOW",
        0x08000000,
    )


# ---------------------------------------------------------------------------
# Channels and releases, against real throwaway git repos
# ---------------------------------------------------------------------------

pytestmark_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _run(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, name):
    (repo / f"{name}.txt").write_text(name, encoding="utf-8")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", f"Add {name}")
    return _run(repo, "rev-parse", "HEAD")


def _release(repo, version, notes="New:\n- Something new", urgent=False):
    message = f"Forven {version}\nUrgent: {'yes' if urgent else 'no'}\n\n{notes}\n"
    _run(repo, "tag", "-a", f"v{version}", "-m", message)
    _run(repo, "push", "-q", "origin", "main", f"v{version}")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """An upstream repo (where releases are cut) and a user's clone of it."""
    for key, value in {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "gitconfig").write_text("[init]\n\tdefaultBranch = main\n[tag]\n\tgpgSign = false\n", encoding="utf-8")
    remote = tmp_path / "remote.git"
    _run(tmp_path, "init", "-q", "--bare", str(remote))
    upstream = tmp_path / "upstream"
    _run(tmp_path, "clone", "-q", str(remote), str(upstream))
    _commit(upstream, "first")
    _run(upstream, "push", "-q", "origin", "main")
    user = tmp_path / "user"
    _run(tmp_path, "clone", "-q", str(remote), str(user))

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(self_update, "_repo_root", lambda: user)
    monkeypatch.setattr(forven_config, "FORVEN_HOME", home)
    monkeypatch.delenv("FORVEN_UPDATE_CHANNEL", raising=False)
    monkeypatch.delenv("FORVEN_UPDATE_REMOTE", raising=False)
    monkeypatch.delenv("FORVEN_UPDATE_BRANCH", raising=False)
    monkeypatch.setattr(self_update, "write_restart_sentinel", lambda reason: "sentinel")
    return upstream, user, home


@pytestmark_git
def test_channel_defaults_to_stable_and_saves(repos):
    _, _, home = repos
    assert self_update.get_channel() == {"channel": "stable", "locked": False}
    assert self_update.set_channel("latest") == {"channel": "latest", "locked": False}
    assert json.loads((home / "update_channel.json").read_text(encoding="utf-8")) == {"channel": "latest"}
    with pytest.raises(ValueError):
        self_update.set_channel("nightly")


@pytestmark_git
def test_unwritable_channel_keeps_previous_preference_and_gives_remedy(
    repos, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from forven.routers import updates

    _, _, home = repos
    self_update.set_channel("latest")

    def fail_replace(*args: object) -> None:
        raise PermissionError("private-path")

    monkeypatch.setattr(self_update.os, "replace", fail_replace)
    with pytest.raises(HTTPException) as failed:
        updates.post_update_channel(updates.UpdateChannelBody(channel="stable"))
    assert failed.value.status_code == 503
    assert "permission" in failed.value.detail and "private-path" not in failed.value.detail
    assert self_update.get_channel()["channel"] == "latest"
    assert list(home.iterdir()) == [home / "update_channel.json"]


@pytestmark_git
def test_restart_signal_failure_reports_merged_state_and_recovery(repos, monkeypatch: pytest.MonkeyPatch) -> None:
    upstream, user, _ = repos
    target = _commit(upstream, "second")
    _release(upstream, "0.2.0")

    def unavailable(reason: str) -> str:
        raise PermissionError("private-path")

    monkeypatch.setattr(self_update, "write_restart_sentinel", unavailable)
    status = self_update.apply_update()
    assert status["status"] == "failed" and not status["restart_pending"]
    assert status["to_sha"] == target == _run(user, "rev-parse", "HEAD")
    assert "manually" in status["reason"] and "private-path" not in json.dumps(status)


@pytestmark_git
def test_env_channel_wins_and_locks(repos, monkeypatch):
    self_update.set_channel("stable")
    monkeypatch.setenv("FORVEN_UPDATE_CHANNEL", "latest")
    assert self_update.get_channel() == {"channel": "latest", "locked": True}


@pytestmark_git
def test_stable_ignores_commits_until_a_release(repos):
    upstream, _, _ = repos
    _commit(upstream, "second")
    _run(upstream, "push", "-q", "origin", "main")

    status = self_update.check_for_update()

    assert status["channel"] == "stable"
    assert status["update_available"] is False
    assert status["reason"] == "No releases have been published yet."


@pytestmark_git
def test_lightweight_tags_are_not_stable_releases_or_restart_proof(repos) -> None:
    upstream, user, _ = repos
    head = _commit(upstream, "preview")
    _run(upstream, "tag", "v9.9.9")
    _run(upstream, "push", "-q", "origin", "main", "v9.9.9")
    status = self_update.check_for_update()
    assert status["update_available"] is False and not status["releases"]
    _run(user, "merge", "--ff-only", head)
    assert self_update.capture_update_runtime()["version"] is None


@pytestmark_git
def test_local_only_annotated_tag_cannot_make_an_unreleased_commit_installable(repos) -> None:
    upstream, user, _ = repos
    initial = _run(user, "rev-parse", "HEAD")
    head = _commit(upstream, "preview")
    _run(upstream, "push", "-q", "origin", "main")
    _run(user, "fetch", "-q", "origin", "main")
    _run(user, "tag", "-a", "v8.8.8", head, "-m", "local note")
    status = self_update.check_for_update()
    assert not status["can_apply"]
    assert "verif" in status["blocked_reason"].lower()
    assert not status["update_available"] and "local note" not in json.dumps(status)
    assert self_update.apply_update(fetch=False)["status"] == "blocked"
    assert _run(user, "rev-parse", "HEAD") == initial
    assert _run(user, "tag", "-l", "v8.8.8") == "v8.8.8"


@pytestmark_git
def test_withdrawal_discards_remote_offer_without_deleting_local_tags(repos) -> None:
    upstream, user, _ = repos
    initial = _run(user, "rev-parse", "HEAD")
    _commit(upstream, "second")
    _release(upstream, "0.2.0", urgent=True)
    assert self_update.check_for_update()["can_apply"]
    _run(user, "tag", "my-local-tag")
    _run(upstream, "push", "-q", "origin", ":refs/tags/v0.2.0")

    status = self_update.check_for_update()
    assert not status["fetch_failed"]
    assert not status["can_apply"] and not status["update_available"]
    assert not status.get("urgent") and not status["releases"]
    assert self_update.apply_update(fetch=False)["status"] == "blocked"
    assert _run(user, "rev-parse", "HEAD") == initial
    assert _run(user, "tag", "-l").splitlines() == ["my-local-tag", "v0.2.0"]


@pytestmark_git
def test_cached_tag_notes_cannot_be_substituted_on_the_same_commit(repos) -> None:
    upstream, user, _ = repos
    head = _commit(upstream, "second")
    _release(upstream, "0.2.0")
    assert self_update.check_for_update()["can_apply"]
    _run(user, "tag", "-f", "-a", "v0.2.0", head, "-m", "Urgent: yes\n\nNew:\n- local edit")

    status = self_update.check_for_update(fetch=False)
    assert not status["can_apply"] and not status.get("urgent")
    assert "local edit" not in json.dumps(status)
    assert self_update.apply_update(fetch=False)["status"] == "blocked"


@pytestmark_git
@pytest.mark.parametrize("channel", ["stable", "latest"])
def test_apply_rechecks_branch_and_release_after_review(
    repos, monkeypatch: pytest.MonkeyPatch, channel: str,
) -> None:
    upstream, user, _ = repos
    self_update.set_channel(channel)
    before = _run(user, "rev-parse", "HEAD")
    _commit(upstream, "second")
    _release(upstream, "0.2.0")
    check = self_update.check_for_update

    def withdraw(*, fetch: bool) -> dict:
        status = check(fetch=fetch)
        assert status["can_apply"]
        if channel == "stable":
            _run(user, "update-ref", "-d", "refs/forven/updates/origin/v0.2.0")
        else:
            _run(user, "update-ref", "refs/remotes/origin/main", before)
        return status

    monkeypatch.setattr(self_update, "check_for_update", withdraw)
    assert self_update.apply_update()["status"] == "blocked"
    assert _run(user, "rev-parse", "HEAD") == before


@pytestmark_git
def test_successful_merge_does_not_return_private_git_output(repos, monkeypatch: pytest.MonkeyPatch) -> None:
    upstream, _, _ = repos
    _commit(upstream, "second")
    _release(upstream, "0.2.0")
    git = self_update._git

    def diagnose(*args: str, **kwargs: object) -> subprocess.CompletedProcess:
        result = git(*args, **kwargs)
        if args[0] == "merge":
            result.stdout = "private-file-list"
            result.stderr = "private-local-diagnostic"
        return result

    monkeypatch.setattr(self_update, "_git", diagnose)
    status = self_update.apply_update()
    assert status["status"] == "updated" and "private-" not in json.dumps(status)


@pytestmark_git
def test_failed_fetch_blocks_cached_updates_and_keeps_git_diagnostics_private(
    repos, monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream, user, _ = repos
    initial = _run(user, "rev-parse", "HEAD")
    _commit(upstream, "second")
    _release(upstream, "0.2.0")
    assert self_update.check_for_update()["can_apply"]
    original = self_update._git

    def offline(*args: str, **kwargs: object) -> subprocess.CompletedProcess:
        if args[0] == "fetch":
            raise RuntimeError("private-transport-error")
        return original(*args, **kwargs)

    monkeypatch.setattr(self_update, "_git", offline)
    status = self_update.check_for_update()
    assert status["fetch_failed"] and not status["can_apply"]
    assert status["reason"] and "private-transport-error" not in json.dumps(status)
    assert self_update.apply_update()["status"] == "blocked"
    assert _run(user, "rev-parse", "HEAD") == initial


@pytestmark_git
@pytest.mark.parametrize("name, value", [
    ("FORVEN_UPDATE_BRANCH", "--help"), ("FORVEN_UPDATE_BRANCH", "main..other"),
    ("FORVEN_UPDATE_REMOTE", "--version"), ("FORVEN_UPDATE_REMOTE", "bad value"),
])
def test_invalid_update_configuration_is_an_actionable_status(
    repos, monkeypatch: pytest.MonkeyPatch, name: str, value: str,
) -> None:
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(self_update, "_git", lambda *a, **kw: pytest.fail("invalid ref reached Git"))
    status = self_update.check_for_update()
    assert not status["supported"] and not status["can_apply"]
    assert name in status["reason"] and value not in status["reason"]


@pytestmark_git
def test_stable_offers_release_with_notes_and_applies_it(repos):
    upstream, user, _ = repos
    _commit(upstream, "second")
    _release(upstream, "0.2.0", notes="New:\n- Weekly releases\nFixes:\n- Banner spam")
    _commit(upstream, "third")
    _run(upstream, "push", "-q", "origin", "main")

    status = self_update.check_for_update()

    assert status["update_available"] is True
    assert status["can_apply"] is True
    assert status["target_version"] == "0.2.0"
    assert status["urgent"] is False
    latest = status["latest_release"]
    assert latest["title"] == "Forven 0.2.0"
    assert latest["sections"] == [
        {"title": "New", "items": ["Weekly releases"]},
        {"title": "Fixes", "items": ["Banner spam"]},
    ]

    result = self_update.apply_update()

    assert result["status"] == "updated"
    assert result["restart_pending"] is True
    assert result["to_version"] == "0.2.0"
    # Stops at the release, not at the newer unreleased commit.
    assert _run(user, "rev-parse", "HEAD") == _run(upstream, "rev-parse", "v0.2.0^{commit}")
    after = self_update.check_for_update(fetch=False)
    assert after["current_version"] == "0.2.0"
    assert after["update_available"] is False


@pytestmark_git
def test_urgent_flag_carries_through_skipped_releases(repos):
    upstream, _, _ = repos
    _commit(upstream, "fix")
    _release(upstream, "0.2.1", notes="Safety:\n- Stop a bad order", urgent=True)
    _commit(upstream, "more")
    _release(upstream, "0.3.0")

    status = self_update.check_for_update()

    assert status["target_version"] == "0.3.0"
    assert [r["version"] for r in status["pending_releases"]] == ["0.3.0", "0.2.1"]
    assert status["urgent"] is True


@pytestmark_git
def test_latest_channel_offers_every_commit(repos):
    upstream, user, _ = repos
    self_update.set_channel("latest")
    _commit(upstream, "second")
    _commit(upstream, "third")
    _run(upstream, "push", "-q", "origin", "main")

    status = self_update.check_for_update()

    assert status["update_available"] is True
    assert status["behind"] == 2
    assert status["pending_commits"] == ["Add third", "Add second"]
    assert self_update.apply_update()["status"] == "updated"
    assert _run(user, "rev-parse", "HEAD") == _run(upstream, "rev-parse", "HEAD")


@pytestmark_git
def test_version_shows_commits_past_release(repos):
    upstream, user, _ = repos
    _release(upstream, "0.2.0")
    _commit(upstream, "after")
    _run(upstream, "push", "-q", "origin", "main")
    _run(user, "pull", "-q", "--ff-only", "origin", "main")

    status = self_update.check_for_update()

    assert status["current_version"] == "0.2.0"
    assert status["commits_past_release"] == 1
    assert status["update_available"] is False


@pytestmark_git
def test_untracked_files_do_not_block_but_edits_do(repos):
    upstream, user, _ = repos
    _commit(upstream, "second")
    _release(upstream, "0.2.0")
    (user / "my-notes.md").write_text("mine", encoding="utf-8")

    assert self_update.check_for_update()["can_apply"] is True

    (user / "first.txt").write_text("edited", encoding="utf-8")
    status = self_update.check_for_update(fetch=False)
    assert status["can_apply"] is False
    assert "uncommitted changes" in status["blocked_reason"]
    assert self_update.apply_update(fetch=False)["status"] == "blocked"


@pytestmark_git
def test_update_never_overwrites_an_ignored_profile_file(repos, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    upstream, user, _ = repos
    before = _run(user, "rev-parse", "HEAD")
    (user / ".git/info/exclude").write_text(".env\n", encoding="utf-8")
    local_env = user / ".env"
    local_env.write_bytes(b"FORVEN_HOME=synthetic-populated-profile\n")
    (upstream / ".env").write_bytes(b"FORVEN_HOME=new-default-path\n")
    _commit(upstream, "new-layout")
    _release(upstream, "0.2.0")
    sentinel = Mock()
    monkeypatch.setattr(self_update, "write_restart_sentinel", sentinel)

    with pytest.raises(RuntimeError, match="conflicting local files"):
        self_update.apply_update()
    assert _run(user, "rev-parse", "HEAD") == before
    assert local_env.read_bytes() == b"FORVEN_HOME=synthetic-populated-profile\n"
    sentinel.assert_not_called()


def test_parse_release_notes_handles_plain_messages():
    notes = self_update.parse_release_notes("Quick fix for the banner\n\nFixed the thing.\n")
    assert notes == {
        "title": "Quick fix for the banner",
        "urgent": False,
        "sections": [{"title": "", "items": ["Fixed the thing."]}],
    }


def test_parse_release_notes_reads_markdown_headings():
    notes = self_update.parse_release_notes("Forven 0.4.0\nUrgent: yes\n\n## Safety\n- Cap order size\n* Halt on bad data\n")
    assert notes == {
        "title": "Forven 0.4.0",
        "urgent": True,
        "sections": [{"title": "Safety", "items": ["Cap order size", "Halt on bad data"]}],
    }


@pytestmark_git
@pytest.mark.parametrize("project", [
    'requires-python = ">=99"\ndependencies = []',
    'dependencies = ["forven-incompatible-fixture>=99"]',
    'dependencies = ["invalid requirement !!!"]',
    "dependencies = invalid",
])
def test_incompatible_target_does_not_replace_running_source(repos, monkeypatch, project: str) -> None:
    upstream, user, _ = repos
    before = _run(user, "rev-parse", "HEAD")
    (upstream / "pyproject.toml").write_text("[project]\n" + project + "\n", encoding="utf-8")
    _commit(upstream, "new-runtime")
    _release(upstream, "1.0.0")
    monkeypatch.setattr(self_update, "write_restart_sentinel", lambda _: pytest.fail("unexpected restart"))
    status = self_update.check_for_update()
    assert status["update_available"] and not status["can_apply"]
    result = self_update.apply_update(fetch=False)
    assert result["status"] == "blocked" and not result["restart_pending"]
    assert "docs/UPGRADE.md" in result["reason"]
    assert _run(user, "rev-parse", "HEAD") == before
    assert not (user / "pyproject.toml").exists()


@pytestmark_git
def test_compatible_target_can_still_fast_forward(repos) -> None:
    upstream, user, _ = repos
    (upstream / "pyproject.toml").write_text(
        '[project]\nrequires-python = ">=3.11"\ndependencies = ["packaging", "uninstalled; python_version < \'2\'"]\n',
        encoding="utf-8",
    )
    expected = _commit(upstream, "compatible")
    _release(upstream, "1.0.0")
    assert self_update.apply_update()["status"] == "updated"
    assert _run(user, "rev-parse", "HEAD") == expected


@pytestmark_git
def test_update_runtime_identifies_loaded_revision_and_install_without_paths(repos) -> None:
    upstream, user, home = repos
    first = self_update.capture_update_runtime()
    peer = self_update.capture_update_runtime()
    assert first["boot_id"] != peer["boot_id"]
    assert first["install_id"] == peer["install_id"]
    assert first["boot_sha"] == _run(user, "rev-parse", "HEAD")
    assert str(user) not in json.dumps(first) and str(home) not in json.dumps(first)
    assert first["version"] is None

    sha = _commit(upstream, "tagged")
    _release(upstream, "0.2.0")
    self_update.apply_update()
    assert first["boot_sha"] != sha  # the original boot still identifies the old code
    restarted = self_update.capture_update_runtime()
    assert restarted["install_id"] == first["install_id"]
    assert restarted["boot_sha"] == sha and restarted["version"] == "0.2.0"
    assert restarted["boot_id"] != first["boot_id"]


def test_update_runtime_never_queries_git_outside_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(self_update, "_is_git_checkout", lambda: False)
    monkeypatch.setattr(self_update, "_git", lambda *a, **kw: pytest.fail("git in packaged install"))
    snapshot = self_update.capture_update_runtime()
    assert snapshot["boot_sha"] is None and snapshot["version"] is None


def test_update_runtime_requires_operator_and_never_rereads_head(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import Response

    from forven.api_security import require_operator_access
    from forven.routers import updates

    route = next(r for r in updates.router.routes if r.path == "/api/system/update/runtime")
    assert any(d.dependency is require_operator_access for d in route.dependencies)
    monkeypatch.setattr(self_update, "_git", lambda *a, **kw: pytest.fail("git while polling"))
    response = Response()
    runtime = updates.get_update_runtime(response)
    assert response.headers["cache-control"] == "no-store"
    assert set(runtime) == {"boot_id", "install_id", "version", "boot_sha"}
    assert runtime == updates.get_update_runtime(Response())


def test_update_runtime_hides_broken_git_and_distinguishes_homes(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    def broken(*args: str, **kwargs: int) -> str:
        assert kwargs["timeout"] <= 2
        raise RuntimeError(str(tmp_path))

    monkeypatch.setattr(self_update, "_is_git_checkout", lambda: True)
    monkeypatch.setattr(self_update, "_git_out", broken)
    before = self_update.capture_update_runtime()
    monkeypatch.setattr(forven_config, "FORVEN_HOME", tmp_path / "other")
    after = self_update.capture_update_runtime()
    assert before["install_id"] != after["install_id"]
    assert after["boot_sha"] is None and str(tmp_path) not in json.dumps(after)


@pytestmark_git
@pytest.mark.parametrize(
    "change", ["target", "checkout", "during_check", "channel", "install", "remote", "branch", "tag", "untrusted"],
)
def test_reviewed_update_refuses_drift_before_merge(repos, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    upstream, user, _ = repos
    middle = _commit(upstream, "middle")
    _commit(upstream, "reviewed")
    _release(upstream, "0.2.0")
    checked = self_update.check_for_update()
    expected = {key: checked.get(key) for key in (
        "install_id", "current_sha", "target_sha", "target_version", "channel", "target_remote", "target_branch",
    )}
    if change == "target":
        _commit(upstream, "unreviewed")
        _release(upstream, "0.3.0")
        _run(user, "fetch", "--tags", "origin", "main")
    elif change == "checkout":
        _run(user, "merge", "--ff-only", middle)
    elif change == "during_check":
        check = self_update.check_for_update

        def move_head(*, fetch: bool) -> dict:
            outcome = check(fetch=fetch)
            _run(user, "merge", "--ff-only", middle)
            return outcome

        monkeypatch.setattr(self_update, "check_for_update", move_head)
    elif change == "channel":
        self_update.set_channel("latest")  # same target, different channel
    elif change == "install":
        monkeypatch.setattr(forven_config, "FORVEN_HOME", user / "another-home")
    elif change == "remote":
        expected["target_remote"] = "another"
    elif change == "branch":
        expected["target_branch"] = "another"
    elif change == "tag":
        expected["target_version"] = "0.1.0"
    else:
        expected["target_sha"] = "--help"
    before = _run(user, "rev-parse", "HEAD")
    original = self_update._git

    def guarded_git(*args: str, **kwargs: object) -> subprocess.CompletedProcess:
        assert args[0] != "merge" and "--help" not in args
        return original(*args, **kwargs)

    monkeypatch.setattr(self_update, "_git", guarded_git)
    monkeypatch.setattr(self_update, "write_restart_sentinel", lambda reason: pytest.fail("unreviewed restart"))
    result = self_update.apply_update(fetch=False, expected=expected)
    assert result["status"] == "blocked" and not result["restart_pending"]
    assert _run(user, "rev-parse", "HEAD") == (middle if change == "during_check" else before)


@pytestmark_git
def test_reviewed_update_matches_runtime_and_applies_only_reviewed_target(repos, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from forven.routers import updates

    upstream, user, _ = repos
    target = _commit(upstream, "reviewed")
    _release(upstream, "0.2.0")
    runtime = self_update.capture_update_runtime()
    checked = updates.get_update_check()
    assert checked["install_id"] == runtime["install_id"]
    review = updates.UpdateReview.model_validate(checked)

    async def inline(fn, **kwargs: object) -> dict:
        return fn(**kwargs)

    monkeypatch.setattr(updates.asyncio, "to_thread", inline)
    monkeypatch.setattr(updates, "_BOOT_RUNTIME", {**runtime, "boot_sha": "0" * 40})
    assert asyncio.run(updates.post_update_apply(fetch=False, expected=review))["status"] == "blocked"
    assert _run(user, "rev-parse", "HEAD") == checked["current_sha"]
    monkeypatch.setattr(updates, "_BOOT_RUNTIME", runtime)
    result = asyncio.run(updates.post_update_apply(fetch=False, expected=review))
    assert result["status"] == "updated" and result["to_sha"] == target
