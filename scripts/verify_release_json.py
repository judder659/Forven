"""Check a clean release environment for residual orjson, without loading it.

Run with the interpreter of the installed candidate, alongside pip check.
See https://blog.trailofbits.com/2026/12/10/unpatched-critical-vulnerabilities-in-orjson/
An import shim alone does not remove the original distribution.
"""

from importlib import metadata, util
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def check_environment(frozen: Path) -> list[str]:
    issues: list[str] = []
    for line in frozen.read_text(encoding="utf-8").splitlines():
        line = line.partition("#")[0].strip()
        if line and canonicalize_name(Requirement(line).name) == "orjson":
            issues.append(f"{frozen.name} lists {line}")
    for dist in metadata.distributions():
        if canonicalize_name(dist.name) == "orjson":
            issues.append(f"installed orjson {dist.version}")
        for raw in dist.requires or ():
            req = Requirement(raw)
            if canonicalize_name(req.name) == "orjson" and (not req.marker or req.marker.evaluate()):
                issues.append(f"{dist.name} {dist.version} requires {raw}")
    if util.find_spec("orjson") is not None:
        issues.append("orjson is importable")
    return sorted(set(issues))


def main() -> int:
    issues = check_environment(ROOT / "packaging" / "requirements-frozen.txt")
    for issue in issues:
        print(f"HOLD — {issue}")
    if not issues:
        print("No orjson in the frozen manifest, installed distributions, active requirements or import path.")
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
