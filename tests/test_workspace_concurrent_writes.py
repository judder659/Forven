"""Multiple API responders may initialize the same workspace at the same time."""

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from forven import workspace


def test_workspace_writers_publish_independent_complete_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_path = tmp_path / "private-workspace"
    tmp_path.mkdir()
    monkeypatch.setattr(workspace, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(workspace, "LEGACY_WORKSPACE_DIR", tmp_path)
    dest = tmp_path / "AGENTS.md"
    dest.write_text("Original", encoding="utf-8")
    other = dest.with_suffix(".tmp")
    other.write_text("Operator scratchpad", encoding="utf-8")
    ready = Barrier(2)
    replace = Path.replace

    def publish(path: Path, target: Path) -> Path:
        if target == dest:
            ready.wait(timeout=5)
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", publish)
    documents = ["one" * 10_000, "two" * 10_000]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda value: workspace.write_workspace(dest.name, value), documents))
    assert dest.read_text(encoding="utf-8") in documents
    assert other.read_text(encoding="utf-8") == "Operator scratchpad"
    assert set(tmp_path.iterdir()) == {dest, other}


def test_atomic_update_preserves_each_roots_private_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots = [tmp_path / "current", tmp_path / "legacy"]
    monkeypatch.setattr(workspace, "WORKSPACE_DIR", roots[0])
    monkeypatch.setattr(workspace, "LEGACY_WORKSPACE_DIR", roots[1])
    for root, permissions in zip(roots, (0o600, 0o640), strict=True):
        root.mkdir()
        original = root / "ROLE.md"
        original.write_text("Before", encoding="utf-8")
        original.chmod(permissions)
    workspace.write_workspace("ROLE.md", "After")
    for root, permissions in zip(roots, (0o600, 0o640), strict=True):
        saved = root / "ROLE.md"
        assert saved.read_text(encoding="utf-8") == "After"
        if os.name == "posix":
            assert stat.S_IMODE(saved.stat().st_mode) == permissions


def test_failed_atomic_replacement_cleans_only_its_own_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_path = tmp_path / "private-workspace"
    tmp_path.mkdir()
    monkeypatch.setattr(workspace, "WORKSPACE_DIR", tmp_path)
    dest = tmp_path / "ROLE.md"
    dest.write_text("Keep my document", encoding="utf-8")

    def fail_replace(path: Path, target: Path) -> Path:
        raise PermissionError("Denied")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(PermissionError):
        workspace.write_workspace(dest.name, "Replacement")
    assert dest.read_text(encoding="utf-8") == "Keep my document"
    assert set(tmp_path.iterdir()) == {dest}
