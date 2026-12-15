from __future__ import annotations

import hashlib

import forven
from forven import frontend_deps


def _frontend(tmp_path, lock=b'{"lockfileVersion": 3}'):
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "package-lock.json").write_bytes(lock)
    return frontend


def test_missing_node_modules_needs_install(tmp_path):
    assert frontend_deps.needs_install(_frontend(tmp_path)) is True


def test_unstamped_node_modules_needs_one_install(tmp_path):
    frontend = _frontend(tmp_path)
    (frontend / "node_modules").mkdir()
    assert frontend_deps.needs_install(frontend) is True


def test_stamp_matching_the_lockfile_is_up_to_date_until_the_lockfile_changes(tmp_path):
    frontend = _frontend(tmp_path)
    (frontend / "node_modules").mkdir()
    lock = (frontend / "package-lock.json").read_bytes()
    (frontend / "node_modules" / ".forven-lock.sha256").write_text(hashlib.sha256(lock).hexdigest() + "\n")
    assert frontend_deps.needs_install(frontend) is False

    (frontend / "package-lock.json").write_bytes(b'{"lockfileVersion": 3, "packages": {"x": {}}}')
    assert frontend_deps.needs_install(frontend) is True


def test_install_records_the_lockfile_hash(tmp_path, monkeypatch):
    frontend = _frontend(tmp_path)
    calls = []

    def fake_call(cmd, cwd, timeout, creationflags):
        calls.append((cmd[1:], cwd))
        (frontend / "node_modules").mkdir(exist_ok=True)
        return 0

    monkeypatch.setattr(frontend_deps, "_npm", lambda: "npm")
    monkeypatch.setattr(frontend_deps.subprocess, "call", fake_call)

    assert frontend_deps.install(frontend) == 0
    assert calls == [(["install", "--no-audit", "--no-fund"], str(frontend))]
    assert frontend_deps.needs_install(frontend) is False


def test_install_without_npm_fails_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr(frontend_deps, "_npm", lambda: None)
    assert frontend_deps.install(_frontend(tmp_path)) == 1


def test_archive_version_reads_a_filled_in_release(tmp_path):
    stamp = tmp_path / "_release_version.txt"
    stamp.write_text("v0.3.0\n", encoding="utf-8")
    assert forven._archive_version(stamp) == "0.3.0"
    stamp.write_text("v0.3.0-2-gabc1234\n", encoding="utf-8")
    assert forven._archive_version(stamp) == "0.3.0-2-gabc1234"


def test_archive_version_ignores_the_checkout_placeholder(tmp_path):
    stamp = tmp_path / "_release_version.txt"
    stamp.write_text("$Format:%(describe:tags=true,match=v[0-9]*)$\n", encoding="utf-8")
    assert forven._archive_version(stamp) is None
    assert forven._archive_version(tmp_path / "missing.txt") is None


def test_source_archive_distinguishes_an_exact_release_from_a_development_snapshot() -> None:
    assert forven._package_version("1.0.0.dev1", "0.6.0-36-g6ba1184") == "1.0.0.dev1"
    assert forven._package_version("1.0.0.dev1", "1.0.0") == "1.0.0"
    assert forven._package_version("1.0.0.dev1", None) == "1.0.0.dev1"
    assert forven._package_version("1.0.0", "1.0.0-2-gabc1234") == "1.0.0-2-gabc1234"
    assert forven._package_version("1.0.0", "0.7.0-40-g15e236b") == "1.0.0"
    assert forven._package_version("1.0.0", "1.1.0-3-gabc1234") == "1.1.0-3-gabc1234"
    assert forven._package_version("1.0.0", "1.1.0") == "1.1.0"
    assert forven._package_version("1.0.0", "invalid") == "1.0.0"


def test_cli_reports_the_loaded_source_version_without_distribution_metadata(monkeypatch) -> None:
    from importlib import metadata

    from click.testing import CliRunner

    from forven.cli import cli

    monkeypatch.setattr(metadata, "version", lambda _: "0.0.0-stale")
    result = CliRunner().invoke(cli, ["--version"])
    assert result.exit_code == 0
    assert result.output.rstrip().endswith(f"version {forven.__version__}")


def test_version_metadata_agrees_across_packages_and_api():
    import json
    import re
    import tomllib
    from pathlib import Path

    from forven.api import app
    from forven.control_plane.status import root

    project = Path(__file__).resolve().parents[1]
    backend = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    frontend = project / "frontend"
    package = json.loads((frontend / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((frontend / "package-lock.json").read_text(encoding="utf-8"))
    semver = re.sub(r"\.(dev)(\d+)$", r"-\1.\2", backend)
    assert semver == package["version"] == lock["version"] == lock["packages"][""]["version"]
    expected = forven._archive_version() or backend
    if "-g" in expected:
        from packaging.version import Version

        if ".dev" in backend or Version(expected.split("-")[0]) < Version(backend):
            expected = backend
    assert root()["version"] == app.version == forven.__version__ == expected


def test_failed_dashboard_preparation_leaves_running_modules_intact(tmp_path, monkeypatch) -> None:
    frontend = _frontend(tmp_path)
    modules = frontend / "node_modules"
    modules.mkdir()
    original = modules / "original"
    original.write_text("running")
    (frontend / "package.json").write_text("{}")
    monkeypatch.setattr(frontend_deps, "_npm", lambda: "npm")

    def fail_install(cmd: list[str], cwd: str, **kwargs) -> int:
        assert cmd[1] == "ci" and cwd != str(frontend)
        return 1

    monkeypatch.setattr(frontend_deps.subprocess, "call", fail_install)
    assert frontend_deps.prepare(frontend) == 1
    assert original.read_text() == "running"
    assert frontend_deps.activate(frontend) == 1


def test_dashboard_stage_must_match_current_lock(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    frontend = _frontend(tmp_path)
    (frontend / "package.json").write_text("{}")
    modules = frontend / "node_modules"
    modules.mkdir()
    original = modules / "original"
    original.write_text("running")
    monkeypatch.setattr(frontend_deps, "_npm", lambda: "npm")

    def install(cmd: list[str], cwd: str, **kwargs) -> int:
        assert cmd[1] == "ci" and cwd != str(frontend)
        prepared = Path(cwd) / "node_modules"
        (prepared / ".bin").mkdir(parents=True)
        (prepared / ".bin" / "vite").write_text("new")
        return 0

    monkeypatch.setattr(frontend_deps.subprocess, "call", install)
    assert frontend_deps.prepare(frontend) == 0
    assert original.read_text() == "running"
    lock = frontend / "package-lock.json"
    lock.write_text('{"lockfileVersion":2}')
    assert frontend_deps.activate(frontend) == 1
    assert original.read_text() == "running"
    assert frontend_deps.prepare(frontend) == 0
    assert frontend_deps.activate(frontend) == 0
    assert (modules / ".bin" / "vite").read_text() == "new"
    assert not frontend_deps.needs_install(frontend)


def test_dashboard_swap_restores_previous_modules_on_rename_error(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    frontend = _frontend(tmp_path)
    (frontend / "package.json").write_text("{}")
    modules = frontend / "node_modules"
    modules.mkdir()
    (modules / "old").touch()
    stage = frontend_deps._stage(frontend)
    (stage / "node_modules" / ".bin").mkdir(parents=True)
    (stage / "node_modules" / ".bin" / "vite").touch()
    for name in ("package.json", "package-lock.json"):
        (stage / name).write_bytes((frontend / name).read_bytes())
    frontend_deps._stamp_path(stage).write_text(frontend_deps._lock_hash(stage))
    rename = Path.rename

    def fail_new(source: Path, destination: Path) -> Path:
        if source == stage / "node_modules":
            raise PermissionError("busy")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", fail_new)
    assert frontend_deps.activate(frontend) == 1
    assert (modules / "old").is_file()
    assert not (stage / "previous").exists()
