"""Keep the shared settings credential store encrypted across integration edits."""

import json
import os
import sqlite3
import uuid

from fastapi import HTTPException

from forven.db import kv_get, kv_set, kv_write_scope
from forven.secret_storage import decrypt_secret, encrypt_secret, is_encrypted_secret
from forven.settings_apply import _SETTINGS_MUTATION_LOCK, _SETTINGS_SECRET_STORAGE_KEY, credential_access


def _protected_snapshot(conn: sqlite3.Connection) -> tuple[dict, bool]:
    # kv_get decrypts this key for consumers. Read the stored representation
    # so editing one field does not rewrite its siblings as plaintext or
    # rotate working ciphertext. Reject damage before changing any field.
    row = conn.execute("SELECT value FROM kv WHERE key=?", (_SETTINGS_SECRET_STORAGE_KEY,)).fetchone()
    if row is None:
        return {}, False
    raw = json.loads(row["value"])
    if not isinstance(raw, dict):
        raise ValueError("Invalid credential store")
    changed = False
    for name, value in raw.items():
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise ValueError("Invalid credential record")
        if is_encrypted_secret(value):
            decrypt_secret(value)
        else:
            raw[name] = encrypt_secret(value)
            changed = True
    return raw, changed


def protect_legacy_settings() -> bool:
    """Repair legacy mixed records once, including when Propr is now disabled."""
    with credential_access(), _SETTINGS_MUTATION_LOCK, kv_write_scope() as conn:
        protected, changed = _protected_snapshot(conn)
        if changed:
            kv_set(_SETTINGS_SECRET_STORAGE_KEY, protected)
        return changed


_PROPR_REVISION = "forven:propr:connection_revision"


def propr_connection_info() -> dict:
    """An opaque change marker for other tabs and API workers. Never a key digest."""
    return {
        "credential_revision": kv_get(_PROPR_REVISION, ""),
        "environment_key": bool(os.environ.get("FORVEN_PROPR_API_KEY", "").strip()),
    }


def change_propr_key(value: str | None, *, expected_revision: str | None = None) -> None:
    """Update or clear only the reviewed credential, leaving all others usable."""
    from forven import propr_mirror as mirror

    if value is not None:
        value = value.strip()
        if not value or is_encrypted_secret(value):
            raise HTTPException(status_code=422, detail="Enter the original Propr API key and retry.")
    with credential_access(), _SETTINGS_MUTATION_LOCK, kv_write_scope() as conn:
        current = propr_connection_info()
        if current["environment_key"]:
            raise HTTPException(409, "The server environment controls the Propr key.")
        if expected_revision is not None and expected_revision != current["credential_revision"]:
            raise HTTPException(409, "The saved key changed. Refresh before changing the connection again.")
        protected, changed = _protected_snapshot(conn)
        if value is None:
            if "propr_api_key" not in protected and not changed:
                return
            protected.pop("propr_api_key", None)
        else:
            protected["propr_api_key"] = encrypt_secret(value)
        kv_set(_SETTINGS_SECRET_STORAGE_KEY, protected)
        kv_set(_PROPR_REVISION, uuid.uuid4().hex)
        # Older profiles may still have an enabled roster with no account
        # binding. A replacement key must never inherit that authorization.
        if mirror.mirror_enabled() and not kv_get(mirror.BINDING_KEY, {}):
            kv_set(mirror.ACCOUNT_REVIEW_KEY, True)

    from forven.propr_scorecard import invalidate_scorecard

    invalidate_scorecard()
