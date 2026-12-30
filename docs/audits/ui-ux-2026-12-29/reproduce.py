"""Run the UI review against a disposable copy of the current worktree."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

AUDIT = Path(__file__).resolve().parent
ROOT = AUDIT.parents[2]


def snapshot(work: Path) -> None:
    """Copy source and the shipped example only. Never copy a profile or custom code."""
    files = subprocess.check_output(
        ["git", "ls-files", "-co", "--exclude-standard", "-z", "--",
         "forven", "templates/workspace", "frontend", "pyproject.toml",
         "packaging/config/seed_data/ohlcv/BTC-USDT/1h.parquet"],
        cwd=ROOT,
    )
    for raw in files.split(b"\0"):
        if not raw:
            continue
        path = Path(os.fsdecode(raw))
        src = ROOT / path
        if not src.is_file() or src.is_symlink() or src.resolve() != src:
            continue
        if any(part.startswith(".") for part in path.parts):
            continue
        if path.is_relative_to("forven/strategies/custom") and path.name != "__init__.py":
            continue
        if path.parts[0] == "forven" and path.suffix not in {".py", ".json", ".txt", ".md", ".pine"}:
            continue
        if path.parts[0] == "frontend" and path.parts[1] not in {
            "src", "public", "static", "package.json", "tsconfig.json", "svelte.config.js",
            "tailwind.config.js", "postcss.config.js", "vite.config.ts", "lan-guard.ts",
        }:
            continue
        dest = work / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    shutil.copytree(ROOT / "frontend/node_modules", work / "frontend/node_modules",
                    symlinks=True, ignore=shutil.ignore_patterns(".vite", ".vite-temp"))
    shutil.copytree(AUDIT / "checks", work / "frontend/ux-checks")


def port_pair() -> tuple[int, int]:
    with socket.socket() as api, socket.socket() as web:
        api.bind(("127.0.0.1", 0))
        web.bind(("127.0.0.1", 0))
        return api.getsockname()[1], web.getsockname()[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="Path to Chrome or Chromium. Defaults to Playwright Chromium.")
    parser.add_argument("--strict", action="store_true", help="Also fail if any review finding reproduces.")
    parser.add_argument("--grep", help="Run only Playwright tests matching this expression.")
    args = parser.parse_args()
    if not (ROOT / "frontend/node_modules/playwright/cli.js").is_file():
        parser.error("Install the project's existing frontend dependencies with npm ci in frontend first.")
    if not shutil.which("node"):
        parser.error("Use a supported Node version on PATH.")
    output = Path(tempfile.mkdtemp(prefix="forven-ux-results-"))
    print(f"Evidence directory {output}", flush=True)
    with tempfile.TemporaryDirectory(prefix="forven-ux-work-") as folder:
        work = Path(folder)
        snapshot(work)
        api, web = port_pair()
        home = work / "profile"
        home.mkdir()
        env = {key: os.environ[key] for key in (
            "PATH", "SystemRoot", "COMSPEC", "PATHEXT", "WINDIR", "LANG", "LC_ALL",
            "TEMP", "TMP", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH",
        ) if key in os.environ}
        if not args.browser and "PLAYWRIGHT_BROWSERS_PATH" not in env:
            cache = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(os.getenv("LOCALAPPDATA", cache)) / "ms-playwright")
        env.update(
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
            HOME=str(home), USERPROFILE=str(home), FORVEN_HOME=str(home),
            FORVEN_DATA_DIR=str(home / "data/ohlcv"), FORVEN_REPO_RESULTS_DIR=str(home / "results"),
            FORVEN_PORT=str(api), FORVEN_BIND_HOST="127.0.0.1", FORVEN_EXECUTION_MODE="paper",
            FORVEN_DEFAULT_SEED_DATA="", FORVEN_API_CONTROL_PLANE_ONLY="1",
            FORVEN_ALLOW_MAINNET="0", FORVEN_PROPR_ENABLED="0", GIT_ALLOW_PROTOCOL="file",
            FORVEN_CORS_ORIGINS=f"http://127.0.0.1:{web}",
            FORVEN_API_ORIGIN=f"http://127.0.0.1:{api}",
            FORVEN_CLIENT_BASE=f"http://127.0.0.1:{api}",
            UX_RESULTS=str(output), UX_WEB_PORT=str(web), UX_BROWSER=args.browser or "",
        )
        cmd = ["node", "node_modules/playwright/cli.js", "test", "-c", "ux-checks/audit.config.ts"]
        if args.grep:
            cmd.extend(["--grep", args.grep])
        status = subprocess.run(cmd, cwd=work / "frontend", env=env, check=False).returncode
    rows = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("check-*.json"))]
    findings = [row for row in rows if row["reproduced"]]
    print(f"Completed {len(rows)} observations. Reproduced {len(findings)} findings.")
    for row in rows:
        print("REVIEW" if row["reproduced"] else "CLEAR ", row["id"], row["observed"])
    print(f"See {output}")
    if status or not rows:
        print("Incomplete run. Check the Playwright output before interpreting the observations.")
        return status or 1
    return 2 if args.strict and findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
