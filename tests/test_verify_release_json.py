from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import verify_release_json as check


@pytest.mark.parametrize(("frozen", "name", "requirement", "importable", "expected"), [
    ("# orjson", "library", 'orjson; extra == "speed"', False, []),
    ("OrJson==3.11.7", "library", "", False, ["pins lists OrJson==3.11.7"]),
    ("", "orjson", "", False, ["installed orjson 3.13.0"]),
    ("", "library", "orjson>=3.9", False, ["library 3.13.0 requires orjson>=3.9"]),
    ("", "library", 'orjson; python_version < "2"', False, []),
    ("", "library", "", True, ["orjson is importable"]),
])
def test_detects_each_install_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen: str, name: str,
    requirement: str, importable: bool, expected: list[str],
) -> None:
    manifest = tmp_path / "pins"
    manifest.write_text(frozen, encoding="utf-8")
    dist = SimpleNamespace(name=name, version="3.13.0", requires=[requirement] if requirement else [])
    monkeypatch.setattr(check.metadata, "distributions", lambda: [dist])
    monkeypatch.setattr(check.util, "find_spec", lambda name: object() if importable else None)
    assert check.check_environment(manifest) == expected
