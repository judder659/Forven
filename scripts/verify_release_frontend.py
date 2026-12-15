"""Check the packaged entry points, asset references and inline bootstrap hashes."""

import argparse
import base64
import hashlib
import json
import os
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.resources: set[str] = set()
        self.inline: list[str] = []
        self.policy: set[str] = set()
        self._script: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = {name: value or "" for name, value in attrs}
        if tag == "meta" and fields.get("http-equiv", "").lower() == "content-security-policy":
            for part in fields.get("content", "").split(";"):
                tokens = part.split()
                if tokens and tokens[0].lower() == "script-src":
                    self.policy = set(tokens[1:])
                    break
        if tag == "script" and "src" not in fields:
            if fields.get("type", "") in {"", "module", "text/javascript", "application/javascript"}:
                self._script = []
        if tag in {"img", "script"} or (tag == "link" and fields.get("rel") in {
            "icon", "modulepreload", "preload", "stylesheet", "manifest"
        }):
            url = fields.get("src") or fields.get("href")
            if url:
                self.resources.add(url)

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._script is not None:
            self.inline.append("".join(self._script))
            self._script = None


def _check_browser_credentials(root: Path) -> None:
    """Check lazy chunks and source maps too. Do not print a credential or its surrounding text."""
    markers = {b"VITE_FORVEN_API_KEY", b"VITE_FORVEN_OPERATOR_KEY"}
    for key in ("FORVEN_API_KEY", "FORVEN_OPERATOR_KEY", "VITE_FORVEN_API_KEY", "VITE_FORVEN_OPERATOR_KEY"):
        value = os.environ.get(key, "").strip()
        if value:
            markers.update(json.dumps(value, ensure_ascii=ascii_only).encode() for ascii_only in (True, False))
            if len(value) >= 12:
                markers.add(value.encode())
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Unexpected link in static build: {path.relative_to(root)}")
        if path.suffix.lower() not in {".html", ".js", ".mjs", ".json", ".map", ".css", ".svg", ".txt"}:
            continue
        data = path.read_bytes()
        if any(marker in data for marker in markers):
            raise ValueError(f"Possible embedded browser credentials in {path.relative_to(root)}. Rebuild without keys.")


def verify(root: Path) -> tuple[int, int, int]:
    root = root.resolve()
    if not (root / "index.html").is_file():
        raise ValueError("Missing packaged index.html")
    _check_browser_credentials(root)
    pages = sorted(root.rglob("*.html"))
    resources: set[Path] = set()
    scripts = 0
    for path in pages:
        page = Page()
        page.feed(path.read_text(encoding="utf-8"))
        page.close()
        name = path.relative_to(root).as_posix()
        if "'self'" not in page.policy or "'unsafe-inline'" in page.policy:
            raise ValueError(f"{name} lacks the expected script policy")
        if path == root / "index.html" and not page.inline:
            raise ValueError("Missing application bootstrap in index.html")
        for body in page.inline:
            digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
            if f"'sha256-{digest}'" not in page.policy:
                raise ValueError(f"{name} contains an inline script without a matching script-src hash")
            scripts += 1
        for url in page.resources:
            parsed = urlsplit(urljoin("/" + name, url))
            if parsed.scheme or parsed.netloc:
                continue
            asset = (root / unquote(parsed.path).lstrip("/")).resolve()
            if not asset.is_relative_to(root) or not asset.is_file():
                raise ValueError(f"{name} references a missing local asset {url}")
            if asset.stat().st_size == 0:
                raise ValueError(f"{name} references an empty local asset {url}")
            resources.add(asset)
    return len(pages), scripts, len(resources)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    counts = verify(parser.parse_args().build)
    print("Verified %d HTML pages, %d inline scripts and %d local assets" % counts)
