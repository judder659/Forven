"""Never replace the only key that could decrypt an installation's other stores."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from forven import config, db, secret_storage


@pytest.fixture
def isolated_key(forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    key = tmp_path / "profile" / ".forven_key"
    monkeypatch.delenv("FORVEN_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(secret_storage, "_preferred_key_path", lambda: key)
    monkeypatch.setattr(secret_storage, "_legacy_key_path", lambda: tmp_path / ".forven_key")
    secret_storage._reset_cache_for_tests()
    return key


@pytest.mark.parametrize("location", ["config", "secrets", "api-keys", "auth-backup"])
def test_key_loss_refuses_a_replacement_even_without_an_auth_file(isolated_key: Path, location: str) -> None:
    key = Fernet.generate_key()
    encrypted = "fernet:" + Fernet(key).encrypt(b"fixture").decode()
    if location == "config":
        config.CONFIG_FILE.write_text(json.dumps({"discord_token": encrypted}), encoding="utf-8")
    elif location == "auth-backup":
        config.AUTH_FILE.with_suffix(".json.bak.1").write_text(json.dumps({"refresh": encrypted}), encoding="utf-8")
    else:
        container = {"key": encrypted} if location == "secrets" else {"prices": {"value": encrypted}}
        db.kv_set("forven:settings:" + location, container)
    with pytest.raises(RuntimeError, match="Refusing to generate"):
        secret_storage.encrypt_secret("new fixture")
    assert not isolated_key.exists()
    isolated_key.write_bytes(key)
    assert secret_storage.decrypt_secret(encrypted) == "fixture"


def test_credential_probe_failure_never_permits_generation(isolated_key: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "FORVEN_DB", isolated_key.parent / "broken.db")
    config.FORVEN_DB.parent.mkdir(parents=True, exist_ok=True)
    config.FORVEN_DB.write_bytes(b"damaged file from a partial restore")
    with pytest.raises(RuntimeError, match="(?i)verify|inspect|restore"):
        secret_storage.encrypt_secret("new fixture")
    assert not isolated_key.exists()


def test_override_key_never_leaks_into_a_profile_after_it_is_unset(
    isolated_key: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    override = Fernet.generate_key()
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", override.decode())
    encrypted = secret_storage.encrypt_secret("env-only fixture")
    assert not isolated_key.exists()
    monkeypatch.delenv("FORVEN_ENCRYPTION_KEY")
    db.kv_set("forven:settings:secrets", {"key": encrypted})
    with pytest.raises(RuntimeError, match="Refusing to generate"):
        secret_storage.encrypt_secret("new fixture")
    assert not isolated_key.exists()


def test_wrong_key_cannot_reuse_a_previously_valid_cached_cipher(
    isolated_key: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    encrypted = secret_storage.encrypt_secret("prior fixture")
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", "invalid")
    for _ in range(2):
        with pytest.raises(ValueError):
            secret_storage.decrypt_secret(encrypted)
    monkeypatch.delenv("FORVEN_ENCRYPTION_KEY")
    assert secret_storage.decrypt_secret(encrypted) == "prior fixture"


def test_switching_profile_does_not_copy_a_cached_key(isolated_key: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_storage.encrypt_secret("fixture")
    original = isolated_key.read_bytes()
    other = isolated_key.with_name("other")
    monkeypatch.setattr(secret_storage, "_preferred_key_path", lambda: other)
    secret_storage.encrypt_secret("unrelated")
    assert other.read_bytes() != original
    assert isolated_key.read_bytes() == original


def test_concurrent_first_use_publishes_one_private_valid_key(isolated_key: Path) -> None:
    with ThreadPoolExecutor(max_workers=8) as executor:
        ciphertexts = list(executor.map(secret_storage.encrypt_secret, map(str, range(24))))
    assert len(isolated_key.read_bytes()) == 45
    assert isolated_key.read_bytes().endswith(b"\n")
    assert [secret_storage.decrypt_secret(value) for value in ciphertexts] == list(map(str, range(24)))
    if os.name == "posix":
        assert isolated_key.stat().st_mode & 0o077 == 0


def test_interrupted_key_publication_leaves_no_empty_key_or_staging_file(
    isolated_key: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_fd: int) -> None:
        raise OSError("no more space")

    with monkeypatch.context() as context:
        context.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="no more space"):
            secret_storage.encrypt_secret("fixture")
        assert not isolated_key.exists()
        assert not list(isolated_key.parent.glob(".forven-key-*"))
    protected = secret_storage.encrypt_secret("fixture")
    assert secret_storage.decrypt_secret(protected) == "fixture"
