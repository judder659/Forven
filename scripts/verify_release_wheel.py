"""Verify a freshly built wheel in a disposable install, outside the source tree."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
from importlib import metadata, resources
from pathlib import Path
import sys
import forven
from forven.control_plane.status import root
from forven.api import app
from forven.routers import strategies
from forven.sample_data import BTC_SAMPLE_SHA256, btc_sample
import hashlib

expected = sys.argv[1]
if not Path(forven.__file__).resolve().is_relative_to(Path.cwd()):
    raise RuntimeError("probe imported a different checkout")
if not all(version == expected for version in
           (metadata.version("forven"), forven.__version__, root()["version"], app.version)):
    raise RuntimeError("inconsistent package or API version")
files = resources.files("forven")
for name in ("strategies/STRATEGY_TEMPLATE.md", "param_allow_list.json",
             "docs/pine/simple_ema_cross_demo.pine", "agent/README.md"):
    if not files.joinpath(name).read_bytes():
        raise RuntimeError(f"empty package resource {name}")
if not Path("templates/workspace/AGENTS.md").read_bytes():
    raise RuntimeError("missing default workspace")
sample = btc_sample()
if sample is None or not sample.is_relative_to(Path.cwd()) or hashlib.sha256(sample.read_bytes()).hexdigest() != BTC_SAMPLE_SHA256:
    raise RuntimeError("missing or changed offline sample")
strategies.data_domain.get_datasets_stub = lambda **kwargs: []
if not strategies.get_ai_dropzone_context()["strategy_template"].strip():
    raise RuntimeError("strategy template unavailable through the API")
print("Verified installed resources, strategy context and API version", expected)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    wheel = args.wheel.resolve(strict=True)
    expected = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    with tempfile.TemporaryDirectory(prefix="forven-wheel-") as temp:
        install = Path(temp) / "site"
        install.mkdir()
        env = {key: value for key, value in os.environ.items()
               if key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG")}
        env.update(HOME=temp, USERPROFILE=temp, FORVEN_HOME=str(Path(temp) / "home"),
                   PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull)
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-index", "--no-deps",
                        "--target", str(install), str(wheel)], check=True, cwd=temp, env=env)
        subprocess.run([sys.executable, "-c", PROBE, expected], cwd=install, env=env, check=True, timeout=90)
    print(wheel.name, hashlib.sha256(wheel.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
