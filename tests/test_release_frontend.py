import base64
import hashlib
import secrets
from pathlib import Path

import pytest

from scripts.verify_release_frontend import verify


def _build(root: Path) -> Path:
    body = "\n  start();\n"
    digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    page = root / "index.html"
    page.write_text(
        f"""<!-- Example <script> in a comment -->
        <meta http-equiv="Content-Security-Policy" content="script-src 'self' 'sha256-{digest}'">
        <link rel="stylesheet" href="styles.css?v=1">
        <script type="application/json">{{}}</script>
        <script>{body}</script>""", encoding="utf-8")
    (root / "styles.css").write_text("body {}", encoding="utf-8")
    return page


def test_release_checks_local_files_and_inline_scripts(tmp_path: Path) -> None:
    page = _build(tmp_path)
    assert verify(tmp_path) == (1, 1, 1)
    page.write_text(page.read_text(encoding="utf-8").replace("start();", "changed();"), encoding="utf-8")
    with pytest.raises(ValueError, match="script-src hash"):
        verify(tmp_path)


def test_release_rejects_missing_index_and_assets(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="index.html"):
        verify(tmp_path)
    _build(tmp_path)
    (tmp_path / "styles.css").unlink()
    with pytest.raises(ValueError, match="styles.css"):
        verify(tmp_path)


def test_release_rejects_missing_policy_on_secondary_page(tmp_path: Path) -> None:
    _build(tmp_path)
    (tmp_path / "settings.html").write_text("<html></html>", encoding="utf-8")
    with pytest.raises(ValueError, match="settings.html"):
        verify(tmp_path)


def test_release_rejects_empty_assets_even_when_the_file_exists(tmp_path: Path) -> None:
    page = _build(tmp_path)
    with page.open("a", encoding="utf-8") as html:
        html.write('<link rel="icon" href="/favicon.svg">')
    (tmp_path / "favicon.svg").touch()
    with pytest.raises(ValueError, match="empty.*favicon.svg"):
        verify(tmp_path)


@pytest.mark.parametrize("key", ["VITE_FORVEN_API_KEY", "VITE_FORVEN_OPERATOR_KEY"])
def test_release_rejects_browser_build_keys_in_lazy_assets(tmp_path: Path, key: str) -> None:
    _build(tmp_path)
    (tmp_path / "lazy.js").write_text(f'const config = {{"{key}":"dummy-value"}}')
    with pytest.raises(ValueError, match="lazy.js") as error:
        verify(tmp_path)
    assert "dummy-value" not in str(error.value)


def test_release_rejects_inlined_secret_literals_without_echoing_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(tmp_path)
    canary = secrets.token_hex(16)
    monkeypatch.setenv("FORVEN_API_KEY", canary)
    (tmp_path / "chunk.js").write_text(f'function k(){{return "{canary}"}}')
    with pytest.raises(ValueError, match="chunk.js") as error:
        verify(tmp_path)
    assert canary not in str(error.value)
