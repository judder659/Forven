from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from forven.migration.juddex_to_forven import migrate_home_directory


def _fake_home(tmp_path, monkeypatch) -> Path:
    """Create an isolated fake home dir and redirect Path.home() to it.

    Using a tmp_path subdir avoids collision with conftest's autouse
    `_isolate_forven_home` fixture, which creates `tmp_path/.forven`.
    """
    fake = tmp_path / "fake_home"
    fake.mkdir()
    monkeypatch.delenv("FORVEN_HOME", raising=False)
    monkeypatch.setenv("HOME", str(fake))
    monkeypatch.setenv("USERPROFILE", str(fake))
    monkeypatch.setattr(Path, "home", lambda: fake)
    return fake


def test_migration_moves_legacy_home(tmp_path, monkeypatch):
    home = _fake_home(tmp_path, monkeypatch)
    legacy = home / ".juddex"
    legacy.mkdir()
    (legacy / "juddex.duckdb").write_bytes(b"dbdata")
    (legacy / ".juddex_key").write_text("key")

    moved = migrate_home_directory()

    assert moved is True
    current = home / ".forven"
    assert (current / "forven.duckdb").read_bytes() == b"dbdata"
    assert (current / ".forven_key").read_text() == "key"
    assert (home / ".juddex" / "LEGACY_MOVED_TO_FORVEN").exists()


def test_migration_skips_when_forven_home_exists(tmp_path, monkeypatch):
    home = _fake_home(tmp_path, monkeypatch)
    (home / ".juddex").mkdir()
    current = home / ".forven"
    current.mkdir()
    (current / "sentinel").write_text("already here")

    moved = migrate_home_directory()

    assert moved is False
    assert (home / ".juddex").exists()


def test_migration_skips_when_legacy_absent(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch)

    moved = migrate_home_directory()

    assert moved is False


def test_explicit_profile_does_not_move_a_different_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _fake_home(tmp_path, monkeypatch)
    legacy = home / ".juddex"
    legacy.mkdir()
    (legacy / "untouched").write_text("default profile")
    monkeypatch.setenv("FORVEN_HOME", str(tmp_path / "separate"))
    assert not migrate_home_directory()
    assert not (home / ".forven").exists()
    assert (legacy / "untouched").read_text() == "default profile"


def test_explicit_profile_cannot_shadow_or_overwrite_default_workspace(tmp_path: Path) -> None:
    home, profile = tmp_path / "home", tmp_path / "paper"
    old = home / ".juddex" / "workspace" / "agents" / "brain" / "ROLE.md"
    old.parent.mkdir(parents=True)
    old.write_text("a much longer role from a different profile")
    result = subprocess.run(
        [sys.executable, "-B", "-c", """
from forven import config, workspace
name = "agents/brain/ROLE.md"
doc = config.WORKSPACE_DIR / name
doc.parent.mkdir(parents=True)
doc.write_text("local")
assert workspace.read_workspace(name) == "local"
workspace.write_workspace(name, "updated")
assert doc.read_text() == "updated"
"""],
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home), "FORVEN_HOME": str(profile)},
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert old.read_text() == "a much longer role from a different profile"
    assert not (home / ".forven").exists()


@pytest.mark.parametrize("name", ["juddex.db", "juddex_lab.db"])
def test_module_startup_preserves_legacy_sqlite_records_and_committed_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    legacy = home / ".juddex"
    legacy.mkdir()
    with closing(sqlite3.connect(legacy / name)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE saved(note TEXT)")
        writer.execute("INSERT INTO saved VALUES ('committed')")
        writer.commit()
        writer.execute("INSERT INTO saved VALUES ('unfinished')")
        # Match the CLI entry point followed by the shared configuration import.
        migrate_home_directory()
        target = _resolve_forven_home() / name.replace("juddex", "forven")
        assert target.is_file()
        assert not Path(str(target) + "-wal").exists()
        with closing(sqlite3.connect(target)) as restored:
            assert restored.execute("SELECT * FROM saved").fetchall() == [("committed",)]
            assert restored.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert (legacy / name).exists()


@pytest.mark.parametrize("legacy_name", [".juddex", ".judex"])
def test_legacy_sidecars_cannot_attach_to_an_existing_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_name: str,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    legacy, current = home / legacy_name, home / ".forven"
    legacy.mkdir()
    current.mkdir()
    (current / "forven.db").write_bytes(b"keep")
    (legacy / "juddex.db").write_bytes(b"unrelated")
    for suffix in ("-wal", "-shm", "-journal"):
        (legacy / ("juddex.db" + suffix)).write_bytes(b"unrelated")
    assert _resolve_forven_home() == current
    assert (current / "forven.db").read_bytes() == b"keep"
    assert not list(current.glob("forven.db-*"))


def test_previous_rename_did_not_strand_sqlite_in_the_default_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    current = home / ".forven"
    current.mkdir()
    with closing(sqlite3.connect(current / "juddex.db")) as source:
        source.execute("CREATE TABLE original(id INTEGER)")
    assert _resolve_forven_home() == current
    assert (current / "forven.db").is_file()
    with closing(sqlite3.connect(current / "forven.db")) as restored:
        assert restored.execute("SELECT * FROM original").fetchall() == []
    assert (current / "juddex.db").is_file()


@pytest.mark.parametrize("name", [".juddex", ".judex"])
def test_cli_and_packaged_bootstrap_use_one_profile_for_old_home_names(
    tmp_path: Path, name: str,
) -> None:
    legacy = tmp_path / name
    legacy.mkdir()
    with closing(sqlite3.connect(legacy / "juddex.db")) as original:
        original.execute("CREATE TABLE original(id INTEGER)")
        original.execute("INSERT INTO original VALUES (23)")
        original.commit()
    default_env = tmp_path / "default.env"
    default_env.write_text("FORVEN_ENV=beta\n")
    seed = tmp_path / "sample" / "ohlcv" / "TEST" / "1h.parquet"
    seed.parent.mkdir(parents=True)
    seed.write_bytes(b"market data")
    env = {
        **os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
        "FORVEN_HOME": "~/" + name, "FORVEN_DEFAULT_ENV": str(default_env),
        "FORVEN_DEFAULT_SEED_DATA": str(tmp_path / "sample"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    env.pop("FORVEN_DATA_DIR", None)
    for command in (["-m", "forven", "--help"],
                    ["-c", "from forven.config import ensure_seed_data_bootstrapped as seed; seed()"]):
        result = subprocess.run(
            [sys.executable, "-B", *command], env=env, cwd=tmp_path, text=True,
            capture_output=True, timeout=45,
        )
        assert result.returncode == 0, result.stderr
    current = tmp_path / ".forven"
    assert not (tmp_path / "~").exists()
    assert (current / ".env").read_text() == "FORVEN_ENV=beta\n"
    assert (current / "data" / "ohlcv" / "TEST" / seed.name).read_bytes() == b"market data"
    with closing(sqlite3.connect(current / "forven.db")) as restored:
        assert restored.execute("SELECT * FROM original").fetchall() == [(23,)]
    assert not (legacy / ".env").exists()


@pytest.mark.parametrize("incomplete", ["juddex.db-wal", "forven.db-wal", "juddex.db"])
def test_damaged_legacy_profile_never_publishes_an_empty_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incomplete: str,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    legacy = home / ".juddex"
    current = home / ".forven"
    legacy.mkdir()
    current.mkdir()
    damaged = (current if incomplete == "forven.db-wal" else legacy) / incomplete
    damaged.write_bytes(b"incomplete database")
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        _resolve_forven_home()
    assert damaged.read_bytes() == b"incomplete database"
    assert not list(current.glob(".legacy-*"))
    assert not (current / "forven.db").exists()


def test_existing_default_does_not_reimport_old_settings_or_other_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    current, legacy = home / ".forven", home / ".juddex"
    legacy.mkdir()
    current.mkdir()
    (current / "forven.db").write_bytes(b"current")
    (legacy / "juddex.db").write_bytes(b"earlier")
    (legacy / "config.json").write_text('{"retired": true}')
    (legacy / ".juddex_key").write_text("old key")
    assert _resolve_forven_home() == current
    assert not (current / "config.json").exists()
    assert not (current / ".forven_key").exists()


def test_newest_database_name_wins_within_the_same_legacy_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    legacy = home / ".judex"
    legacy.mkdir()
    for name, value in (("juddex.db", 1), ("forven.db", 2)):
        with closing(sqlite3.connect(legacy / name)) as source:
            source.execute("CREATE TABLE saved AS SELECT ? AS id", (value,))
    with closing(sqlite3.connect(_resolve_forven_home() / "forven.db")) as restored:
        assert restored.execute("SELECT * FROM saved").fetchall() == [(2,)]


def _manual_cutover(home: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    script = Path(__file__).resolve().parents[1] / "scripts" / "migrate_juddex_home.py"
    return subprocess.run(
        [sys.executable, "-I", str(script), *flags],
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home), "FORVEN_HOME": str(home / ".forven")},
        cwd=home, text=True, capture_output=True, timeout=45,
    )


def _seed_strategies(path: Path, *ids: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE strategies(id INTEGER)")
        db.executemany("INSERT INTO strategies VALUES (?)", [(sid,) for sid in ids])
        db.commit()


def _read_ids(path: Path) -> list[int]:
    assert path.is_file()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return [row[0] for row in db.execute("SELECT id FROM strategies ORDER BY id")]


def test_manual_cutover_preserves_older_backups_and_imports_the_committed_snapshot(tmp_path: Path) -> None:
    source = tmp_path / ".juddex" / "juddex.db"
    target = tmp_path / ".forven" / "forven.db"
    _seed_strategies(source, 11)
    _seed_strategies(target, 1)
    previous = target.with_name(target.name + ".pre-juddex-migration.bak")
    previous.write_bytes(b"retained backup")
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO strategies VALUES (12)")
        writer.commit()
        writer.execute("INSERT INTO strategies VALUES (13)")
        result = _manual_cutover(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert previous.read_bytes() == b"retained backup"
        assert not target.with_name(target.name + "-wal").exists()
        assert _read_ids(target) == [11, 12]
        backups = [p for p in target.parent.glob("forven.db.pre-juddex-migration.bak*") if p != previous]
        assert len(backups) == 1 and _read_ids(backups[0]) == [1]
    assert _read_ids(source) == [11, 12]


def test_manual_cleanup_cannot_discard_unmerged_files_or_a_skipped_lab(tmp_path: Path) -> None:
    old, new = tmp_path / ".juddex", tmp_path / ".forven"
    _seed_strategies(old / "juddex.db", 1)
    _seed_strategies(old / "juddex_lab.db", 2)
    _seed_strategies(new / "forven_lab.db", 3, 4)
    (old / "notes").write_text("prior notes")
    (new / "notes").write_text("recent notes")
    result = _manual_cutover(tmp_path, "--cleanup")
    assert result.returncode != 0
    assert _read_ids(old / "juddex_lab.db") == [2]
    assert _read_ids(new / "forven_lab.db") == [3, 4]
    assert (old / "notes").read_text() == "prior notes"
    assert (new / "notes").read_text() == "recent notes"


def test_manual_cutover_refuses_to_attach_a_stranded_sidecar(tmp_path: Path) -> None:
    old, new = tmp_path / ".juddex", tmp_path / ".forven"
    _seed_strategies(old / "juddex.db", 7)
    new.mkdir(exist_ok=True)
    (new / "forven.db-wal").write_bytes(b"orphan")
    result = _manual_cutover(tmp_path, "--cleanup")
    assert result.returncode != 0
    assert (new / "forven.db-wal").read_bytes() == b"orphan"
    assert not (new / "forven.db").exists()
    assert _read_ids(old / "juddex.db") == [7]


def test_manual_cleanup_verifies_complete_cutover(tmp_path: Path) -> None:
    old, new = tmp_path / ".juddex", tmp_path / ".forven"
    _seed_strategies(old / "juddex.db", 1)
    (old / ".juddex_key").write_text("prior test key")
    (old / "notes").write_text("prior notes")
    result = _manual_cutover(tmp_path, "--cleanup")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _read_ids(new / "forven.db") == [1]
    assert (new / ".forven_key").read_text() == "prior test key"
    assert (new / "notes").read_text() == "prior notes"
    assert not old.exists()


@pytest.mark.parametrize("manual", [False, True])
def test_conflicting_profile_keys_preserve_both_homes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    old, new = home / ".juddex", home / ".forven"
    _seed_strategies(old / "juddex.db", 1)
    new.mkdir()
    (old / ".juddex_key").write_text("original")
    (new / ".forven_key").write_text("unrelated")
    if manual:
        assert _manual_cutover(home, "--cleanup").returncode != 0
    else:
        with pytest.raises(RuntimeError, match="key"):
            _resolve_forven_home()
    assert not (new / "forven.db").exists()
    assert (old / ".juddex_key").read_text() == "original"
    assert (new / ".forven_key").read_text() == "unrelated"
    assert _read_ids(old / "juddex.db") == [1]


def test_manual_cutover_can_recover_an_empty_database_placeholder(tmp_path: Path) -> None:
    old, new = tmp_path / ".juddex", tmp_path / ".forven"
    _seed_strategies(old / "juddex.db", 1)
    new.mkdir(exist_ok=True)
    (new / "forven.db").touch()
    result = _manual_cutover(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _read_ids(new / "forven.db") == [1]
    assert (new / "forven.db.pre-juddex-migration.bak").read_bytes() == b""


def test_cleanup_of_a_stopped_wal_profile_does_not_create_new_sidecars(tmp_path: Path) -> None:
    old, new = tmp_path / ".juddex", tmp_path / ".forven"
    _seed_strategies(old / "juddex.db", 8)
    with closing(sqlite3.connect(old / "juddex.db")) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert not list(old.glob("juddex.db-*"))
    result = _manual_cutover(tmp_path, "--cleanup")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _read_ids(new / "forven.db") == [8]
    assert not old.exists()


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_cleanup_keeps_orphaned_sidecars_for_an_older_name(tmp_path: Path, suffix: str) -> None:
    old = tmp_path / ".juddex"
    _seed_strategies(old / "forven.db", 1)
    orphan = old / ("juddex.db" + suffix)
    orphan.write_bytes(b"needed for recovery")
    result = _manual_cutover(tmp_path, "--cleanup")
    assert result.returncode != 0
    assert orphan.read_bytes() == b"needed for recovery"
    assert _read_ids(old / "forven.db") == [1]


def test_cleanup_keeps_a_directory_matching_a_database_name(tmp_path: Path) -> None:
    old = tmp_path / ".juddex"
    _seed_strategies(old / "forven.db", 1)
    stored = old / "juddex.db" / "backup.db"
    _seed_strategies(stored, 2)
    assert _manual_cutover(tmp_path, "--cleanup").returncode != 0
    assert _read_ids(stored) == [2]


@pytest.mark.parametrize("existing", [False, True])
def test_incomplete_manual_copy_never_activates_a_database_before_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool,
) -> None:
    from forven.config import _resolve_forven_home
    from scripts import migrate_juddex_home as cutover

    home = _fake_home(tmp_path, monkeypatch)
    old, new = home / ".juddex", home / ".forven"
    _seed_strategies(old / "juddex.db", 11, 12)
    if existing:
        _seed_strategies(new / "forven.db", 1)
    (old / ".juddex_key").write_text("profile key")
    (old / "config.json").write_text('{"profile":"original"}')
    monkeypatch.setattr(cutover, "LEGACY", old)
    monkeypatch.setattr(cutover, "CANONICAL", new)
    copy = cutover.shutil.copy2

    def fail_on_config(src: Path, dst: str) -> str:
        if src.name == "config.json":
            Path(dst).write_text("partial")
            raise OSError("simulated storage failure")
        return copy(src, dst)

    with monkeypatch.context() as failure:
        failure.setattr(cutover.shutil, "copy2", fail_on_config)
        with pytest.raises(OSError, match="storage failure"):
            cutover._cutover(False)
    if existing:
        assert _read_ids(new / "forven.db") == [1]
        assert not list(new.glob("*.bak*"))
    else:
        assert not (new / "forven.db").exists()
    assert not (new / "config.json").exists()
    assert not list(new.glob(".legacy-*"))
    assert _read_ids(old / "juddex.db") == [11, 12]
    # A default first launch can retry automatically. An existing profile
    # requires an explicit retry before its database may be replaced.
    if existing:
        assert _manual_cutover(home).returncode == 0
        assert _read_ids(new / "forven.db.pre-juddex-migration.bak") == [1]
    assert _resolve_forven_home() == new
    assert _read_ids(new / "forven.db") == [11, 12]
    assert (new / ".forven_key").read_text() == "profile key"
    assert (new / "config.json").read_text() == '{"profile":"original"}'


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("key_source", ["preferred", "environment", "directory"])
def test_import_checks_the_effective_key_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool, key_source: str,
) -> None:
    from forven import secret_storage
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    old, new = home / ".juddex", home / ".forven"
    _seed_strategies(old / "juddex.db", 1)
    (old / ".juddex_key").write_text("original")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "local"))
    preferred = secret_storage._preferred_key_path()
    if key_source == "environment":
        monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", "unrelated")
    elif key_source == "preferred":
        preferred.parent.mkdir(parents=True)
        preferred.write_text("unrelated")
    else:
        (new / ".forven_key").mkdir(parents=True)
    if manual:
        failed = _manual_cutover(home, "--cleanup")
        assert failed.returncode != 0 and "key" in failed.stderr
        assert "unrelated" not in failed.stderr
    else:
        with pytest.raises(RuntimeError, match="key"):
            _resolve_forven_home()
    assert not (new / "forven.db").exists()
    assert (old / ".juddex_key").read_text() == "original"
    assert _read_ids(old / "juddex.db") == [1]
    if key_source == "preferred":
        assert preferred.read_text() == "unrelated"
        preferred.write_text("original\n")
    elif key_source == "environment":
        monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", "original")
    else:
        (new / ".forven_key").rmdir()
    if manual:
        assert _manual_cutover(home).returncode == 0
    assert _resolve_forven_home() == new
    assert _read_ids(new / "forven.db") == [1]


@pytest.mark.parametrize("location", ["legacy", "default", "custom"])
def test_a_zero_byte_alias_never_masks_an_existing_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    folder = home / {"legacy": ".juddex", "default": ".forven", "custom": "chosen"}[location]
    if location == "custom":
        monkeypatch.setenv("FORVEN_HOME", str(folder))
    _seed_strategies(folder / "juddex.db", 42)
    (folder / "forven.db").touch()
    with pytest.raises(RuntimeError, match="empty"):
        _resolve_forven_home()
    assert _read_ids(folder / "juddex.db") == [42]
    assert (folder / "forven.db").read_bytes() == b""
    if location == "legacy":
        assert not (home / ".forven" / "forven.db").exists()


@pytest.mark.parametrize("legacy_name", [".juddex", ".judex"])
def test_a_zero_byte_default_does_not_hide_a_populated_legacy_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_name: str,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    old, new = home / legacy_name, home / ".forven"
    _seed_strategies(old / "juddex.db", 42)
    new.mkdir()
    (new / "forven.db").touch()
    with pytest.raises(RuntimeError, match="empty"):
        _resolve_forven_home()
    assert _read_ids(old / "juddex.db") == [42]
    assert (new / "forven.db").read_bytes() == b""


@pytest.mark.parametrize("custom", [False, True])
def test_in_place_recovery_keeps_the_key_and_uses_only_the_requested_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom: bool,
) -> None:
    from forven.config import _resolve_forven_home

    home = _fake_home(tmp_path, monkeypatch)
    chosen = home / ("chosen" if custom else ".forven")
    if custom:
        monkeypatch.setenv("FORVEN_HOME", str(chosen))
    for other in (home / ".juddex", home / "sibling"):
        _seed_strategies(other / "juddex.db", 99)
        (other / ".juddex_key").write_text("unrelated")
    _seed_strategies(chosen / "juddex.db", 42)
    _seed_strategies(chosen / "juddex_lab.db", 17)
    (chosen / ".juddex_key").write_text("original")
    assert _resolve_forven_home() == chosen
    assert (chosen / ".forven_key").read_text() == "original"
    assert (chosen / ".juddex_key").read_text() == "original"
    assert _read_ids(chosen / "forven.db") == [42]
    assert _read_ids(chosen / "forven_lab.db") == [17]
    with closing(sqlite3.connect(chosen / "forven.db")) as restored:
        restored.execute("INSERT INTO strategies VALUES (43)")
        restored.commit()
    assert _resolve_forven_home() == chosen
    assert _read_ids(chosen / "forven.db") == [42, 43]
    assert _read_ids(chosen / "juddex.db") == [42]
    for other in (home / ".juddex", home / "sibling"):
        assert not (other / "forven.db").exists()
        assert not (other / ".forven_key").exists()
    if custom:
        assert not (home / ".forven").exists()
