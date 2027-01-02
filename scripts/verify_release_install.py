"""Boot a wheel installed in a fresh virtual environment with the packaged UI.

Run the script with the clean environment's interpreter. The two isolated
processes share only a temporary profile. No server or execution worker is started.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from contextlib import closing
from importlib import metadata
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
DYNAMIC = ("/tasks/123", "/bot-factory/bot-12", "/lab/strategy/S00001", "/integrations/mcp/sample",
           "/data/series/BTC-USDT/1h?venue=demo", "/brain/decisions/7", "/brain/tasks/32")
UNKNOWN = ("/api/missing", "/_app/missing.js", "/unknown", "/brain/tasks/0", "/brain/unknown/7")


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise RuntimeError(reason)


def route(relative: Path) -> str:
    path = relative.as_posix()
    if path == "index.html":
        return "/"
    return "/" + quote(path[:-5] if path.endswith(".html") else path)


def installed_in_environment(module: str) -> bool:
    return Path(module).resolve().is_relative_to(Path(sys.prefix).resolve())


def build_files(build: Path) -> list[Path]:
    return [item for item in sorted(build.rglob("*")) if item.is_file()]


async def probe(build: Path, profile: Path, phase: str) -> None:
    # Importing the API can initialize the database.
    require((profile / "forven.db").exists() == (phase == "restart"), "Unexpected initial database state")
    import httpx
    import forven
    from forven.api import app
    from forven.config import FORVEN_DB, WORKSPACE_DIR
    from forven.control_plane.status import root

    expected = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    require(installed_in_environment(forven.__file__), "Unexpected import location")
    require(all(version == expected for version in
                (forven.__version__, metadata.version("forven"), app.version, root()["version"])), "Version mismatch")
    require(FORVEN_DB.resolve() == profile / "forven.db", "Unexpected profile")
    require(WORKSPACE_DIR.resolve().is_relative_to(profile), "Unexpected workspace")
    note = WORKSPACE_DIR / "release-probe.txt"
    files = build_files(build)
    pages = sum(file.suffix == ".html" for file in files)
    require(pages > 1 and len(files) > pages, "Incomplete UI build")
    async with app.router.lifespan_context(app):
        if phase == "first":
            note.write_text("preserve on restart", encoding="utf-8")
        require(note.read_text(encoding="utf-8") == "preserve on restart", "Lost workspace change")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8017") as client:
            for path in ("/health", "/api/health"):
                response = await client.get(path)
                response.raise_for_status()
                health = response.json()
                require(health["mainnet_armed"] is False, "Unexpected mainnet configuration")
                require(health["status"] in ("ok", "healthy", "degraded"), "Unexpected health status")
                allowed = {"scheduler heartbeat missing", "api task-worker heartbeat stale"}
                require(set(health["issues"]) <= allowed, "Unexpected runtime health issues")

            # Exercise the installed portfolio router and every offline model.
            # A browser or rehearsal must never give this fresh profile authority.
            snapshot = await client.get("/api/portfolio/snapshot")
            snapshot.raise_for_status()
            book = snapshot.json()
            require(book["mode"] == "observe" and book["managed"] is False
                    and book["available"] is False and book["budget"]["remaining_usd"] is None,
                    "Unverified portfolio gained entry capacity")
            rehearsal = await client.post("/api/portfolio/rehearsals", json={"example": "safety"})
            rehearsal.raise_for_status()
            report = rehearsal.json()
            require(report["activation_allowed"] is False and report["provenance"] == "synthetic"
                    and report["recovery"]["duplicate_counted"] is False
                    and report["target"]["fresh_approval_required"] is True,
                    "Portfolio rehearsal safety checks failed")

            # A bounded set of simultaneous asset requests also exercises the
            # static mount under a browser-like burst during first launch.
            slots = asyncio.Semaphore(16)

            async def check_file(file: Path) -> None:
                async with slots:
                    path = route(file.relative_to(build))
                    response = await client.get(path, headers={"Accept": "text/html"})
                    expected_bytes = await asyncio.to_thread(file.read_bytes)
                    require(response.status_code == 200 and response.content == expected_bytes,
                            f"Content mismatch at {path}")

            await asyncio.gather(*(check_file(file) for file in files))
            shell = (build / "index.html").read_bytes()
            for path in DYNAMIC:
                response = await client.get(path, headers={"Accept": "text/html"})
                require(response.status_code == 200 and response.content == shell, f"Missing app shell at {path}")
            for path in UNKNOWN:
                require((await client.get(path)).status_code == 404, f"Unexpected fallback for {path}")
            defaults = await client.get("/api/backtests/defaults?example=true")
            defaults.raise_for_status()
            sample = defaults.json()["example"]
            require(sample["source"] == ("bundled" if phase == "first" else "local"),
                    "Example missing or unexpectedly installed")
            install = await client.post("/api/backtests/example-data")
            require(install.status_code == (200 if phase == "first" else 409),
                    "Example failed to install or replaced existing data")
            status = await client.post("/api/data/readiness", json={
                "symbol": "BTC/USDT", "timeframe": "1h",
                "start_date": sample["start_date"], "end_date": sample["end_date"],
            })
            status.raise_for_status()
            require(status.json()["verdict"] == "ready", "Bundled example is not ready for historical testing")
    with closing(sqlite3.connect(FORVEN_DB.as_uri() + "?mode=ro", uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed")
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "Broken reference")
        for table in ("portfolio_owners", "portfolio_reservations", "portfolio_strict_intents",
                      "portfolio_decisions", "portfolio_runs"):
            require(not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(),
                    f"Offline rehearsal escaped into {table}")
        if phase == "restart":
            require(db.execute("SELECT value FROM kv WHERE key='release_probe'").fetchone() == (json.dumps("kept"),),
                    "Lost database change")
    if phase == "first":
        with closing(sqlite3.connect(FORVEN_DB)) as db, db:
            db.execute("INSERT INTO kv(key, value) VALUES ('release_probe', ?)", (json.dumps("kept"),))
    print(json.dumps({"phase": phase, "version": expected, "files": len(files), "pages": pages,
                      "dynamic": len(DYNAMIC), "rejected": len(UNKNOWN), "health": health["status"],
                      "issues": health["issues"], "portfolio_report": report["report_id"]}), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    args = parser.parse_args()
    build = args.build.resolve(strict=True)
    require(sys.prefix != sys.base_prefix, "Use the isolated wheel environment's Python")
    require((build / "index.html").is_file(), "Missing frontend entry point")
    with tempfile.TemporaryDirectory(prefix="forven-install-") as temp:
        home = Path(temp).resolve()
        env = {k: v for k, v in os.environ.items() if k.upper() in
               {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "COMSPEC"}}
        env.update(HOME=str(home), USERPROFILE=str(home), FORVEN_HOME=str(home / "profile"),
                   FORVEN_API_CONTROL_PLANE_ONLY="1", FORVEN_FRONTEND_DIR=str(build), FORVEN_ALLOW_MAINNET="0")
        # Use an isolated interpreter with no source checkout on the import path.
        code = ("import asyncio, runpy, sys; from pathlib import Path; "
                "probe = runpy.run_path(sys.argv[1])['probe']; "
                "asyncio.run(probe(Path(sys.argv[2]), Path('profile').resolve(), sys.argv[3]))")
        for phase in ("first", "restart"):
            subprocess.run([sys.executable, "-I", "-c", code, str(Path(__file__).resolve()), str(build), phase],
                           env=env, cwd=home, timeout=180, check=True)


if __name__ == "__main__":
    main()
