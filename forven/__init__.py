# SPDX-FileCopyrightText: 2026 Judder <judder@forven.app>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Forven — Algorithmic trading operations framework."""

__version__ = "1.0.0"


def _cap_math_library_threads() -> None:
    """One thread per numeric pool unless the operator set their own.

    OpenBLAS starts one thread per core for each Python thread that calls it.
    The backend runs 20+ Python threads at once (scanner pools, scheduler jobs,
    API), so on a 12-core PC every numpy call could wake 12 more and the live
    scan crawled on an oversubscribed CPU (2026-10-30: load ~11 on 12 cores,
    execution scans 220-390 s). Forven's parallelism comes from its own
    threads and processes, so a single-threaded BLAS is the faster setting.
    Must run before numpy is first imported; setdefault keeps any value the
    operator exported. The sandbox applies the same caps to its children.
    """
    import os

    for name in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    ):
        os.environ.setdefault(name, "1")


_cap_math_library_threads()


def _archive_version(path=None) -> str | None:
    """The release a source download was built from, if this is one.

    A git checkout reads its version from the release tags (see
    ``forven.self_update``). A download without history can't, so git fills in
    ``_release_version.txt`` when it builds the archive (``export-subst`` in
    .gitattributes); in a checkout the file still holds the unexpanded
    placeholder and this returns None.
    """
    from pathlib import Path

    try:
        source = Path(path) if path else Path(__file__).with_name("_release_version.txt")
        raw = source.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.startswith("v") or "$" in raw:
        return None
    return raw[1:]


def _package_version(declared: str, archive: str | None) -> str:
    """Respect exact release tags without downgrading a newer source snapshot."""
    import re

    stamp = re.fullmatch(r"(\d+\.\d+\.\d+)(-\d+-g[0-9a-f]+)?", archive or "")
    if not stamp:
        return declared
    if stamp[2]:
        # git archive can describe the candidate using an earlier release.
        # Keep the distance suffix only for builds of that release or later.
        base = tuple(map(int, stamp[1].split(".")))
        if ".dev" in declared or base < tuple(map(int, declared.split("."))):
            return declared
    return stamp[0]


__version__ = _package_version(__version__, _archive_version())


def _install_ta_import_tripwire() -> None:
    """Raise ModuleNotFoundError if anything tries to `import ta`.

    The `ta` library (https://github.com/bukosabino/ta) is permanently banned
    from this codebase. See `tests/test_no_ta_imports.py` for the history:
    ~150 strategy files silently depending on it produced fake "successful"
    backtests for months.

    This tripwire runs at `forven` package import time and installs a
    `MetaPathFinder` that blocks any attempt to import `ta` or its submodules.
    The error message points at the banned-imports guidance so anyone hitting
    it (human or LLM) knows what to do instead.

    The tripwire is intentionally run unconditionally — even if the real `ta`
    package is installed on the machine (e.g. as a transitive dep of something
    else), attempts to import it from within forven code will fail loudly.
    """
    import sys
    from importlib.abc import MetaPathFinder

    _BANNED_ROOTS = frozenset({"ta"})

    class _BannedTaImportFinder(MetaPathFinder):
        """Refuses to resolve `ta` or any `ta.*` submodule."""

        def find_spec(self, fullname, path=None, target=None):  # noqa: D401
            root = fullname.split(".")[0]
            if root in _BANNED_ROOTS:
                raise ModuleNotFoundError(
                    f"Import of '{fullname}' is blocked. The `ta` library is "
                    "permanently banned in forven — use native pandas/numpy "
                    "instead. See forven/strategies/STRATEGY_TEMPLATE.md and "
                    "tests/test_no_ta_imports.py for the full history."
                )
            return None  # Defer to the next finder.

    # Insert at the front so nothing else can resolve `ta` before us.
    # Idempotent: only install once per process.
    if not any(isinstance(f, _BannedTaImportFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _BannedTaImportFinder())


_install_ta_import_tripwire()
