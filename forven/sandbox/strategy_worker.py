"""Out-of-process execution of UNTRUSTED strategy signal generation (Phase 2).

The execution kernel (:mod:`forven.strategies.execution_kernel`) is first-party and
trusted; the only untrusted code on the path is a strategy's signal logic
(``generate_signals`` / ``generate_signal``). Running it in-process means a strategy
that slips past the AST guard gets the host's full environment (the live HyperLiquid
key, the Fernet key) and unrestricted FS/network. This module moves that step into a
subprocess that:

  * inherits a **secret-free** environment (``build_subprocess_env``),
  * has **all network egress denied** (loopback included — compute, not exfiltrate),
  * is **database-jailed** — ``forven.db`` refuses every connection while
    ``FORVEN_IN_STRATEGY_WORKER`` is set, so the still-importable confused-deputy
    modules (``forven.scanner`` re-exports ``get_db``/``kv_get``/``kv_set``;
    ``forven.data``/``data_manager``) cannot read or tamper the DB, decrypt secrets,
    or reach a live-order sink,
  * is confined to a throwaway working directory,
  * is memory/CPU/process-capped (Win32 Job Object / POSIX rlimit, from :mod:`forven.sandbox`).

The strategy module is imported INSIDE the worker (under the AST guard), so a custom/
untrusted strategy never executes in the trusted parent. Transport is parquet, never
pickle: the parent writes the OHLCV frame, the worker writes four boolean signal
columns back, and the parent reads them as *data* and re-validates the schema — a
compromised worker therefore cannot achieve code execution in the trusted parent.

PERFORMANCE: a worker imports forven and registers the builtins ONCE at startup
(~seconds), then SERVES many signal-gen requests over a pipe, loading each requested
strategy module on first use. A module-level persistent worker (per process) is lazily
spawned, reused across calls, and respawned on death or timeout.

NOTE (Phase 2 status): this is the isolation primitive + a persistent worker. Wiring it
into the backtest/scanner hot paths — so the parent stops importing custom strategy code
and delegates per-bar execution too — is the remaining increment (see
the 2026-06 security-hardening plan). A strategy run here sees ONLY the input frame (no DB,
no network), so the trusted parent must enrich the df with any funding/OI/cross-asset
columns before delegating.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path

import pandas as pd

from forven.sandbox import (
    IS_WINDOWS,
    NO_WINDOW_CREATION_FLAGS,
    PYTHON_EXE,
    REPO_ROOT,
    _BLAS_THREAD_ENV,
    _assign_pid_to_job,
    _build_posix_preexec,
    _close_job,
    _create_windows_job_object,
)
from forven.security.env_allowlist import build_subprocess_env
from forven.strategies.base import DirectionalSignals

# A worker spawns with this var set; the flag check in backtest treats it as
# "already isolated" so the worker runs signal-gen IN-PROCESS rather than
# recursively spawning another worker.
WORKER_ENV_FLAG = "FORVEN_IN_STRATEGY_WORKER"

_SIGNAL_COLUMNS = ("long_entries", "long_exits", "short_entries", "short_exits")
_MAX_INDICATOR_SERIES = 24  # chart-overlay candidates a worker may hand back

DEFAULT_TIMEOUT_SECONDS = 120  # per-request, on an already-warm worker
READY_TIMEOUT_SECONDS = 90  # startup: import forven + register the builtins
PERSISTENT_MAX_MEMORY_MB = 2048  # worker-lifetime cap (set once at spawn)
VALIDATE_TIMEOUT_SECONDS = 60  # one-shot import+probe+certify+lookahead of one module


def _coerce_json(o):  # noqa: ANN001, ANN201
    for attr in ("item", "tolist"):
        fn = getattr(o, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                pass
    return str(o)


def _json_safe(value):  # noqa: ANN001, ANN201
    """Coerce probe metadata (which may hold numpy scalars / other non-JSON types)
    into a plain JSON-serializable structure for transport back to the parent as
    DATA. Never returns a live Python object across the trust boundary."""
    try:
        return json.loads(json.dumps(value, default=_coerce_json))
    except Exception:
        return {}


def _tag_space_axis(spec):  # noqa: ANN001, ANN201
    """One parameter_space() axis in a form that survives JSON unambiguously."""
    if isinstance(spec, tuple) and len(spec) == 3:
        return {"range": list(spec)}
    if isinstance(spec, list):
        return {"values": list(spec)}
    return spec


class StrategyWorkerError(RuntimeError):
    """Raised when the isolated worker fails to produce valid signals."""


class StrategySignalIndexError(StrategyWorkerError):
    """A vectorized strategy tried to read or write outside an array."""

    reason_code = "signal_index_out_of_range"
    message = "Strategy index out of range. Check array bounds on the first and last bars, then revalidate."

    def __init__(self) -> None:
        super().__init__(self.message)


def _signal_failure(exc: BaseException) -> dict:
    if isinstance(exc, StrategySignalIndexError):
        return {
            "ok": False,
            "reason_code": StrategySignalIndexError.reason_code,
            "error": StrategySignalIndexError.message,
        }
    return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:2000]}


# ---------------------------------------------------------------------------
# Worker side (runs in the locked-down subprocess)
# ---------------------------------------------------------------------------

def _install_network_deny() -> None:
    """Best-effort: make ALL outbound socket connects raise inside the worker.

    Defense-in-depth — the env is already secret-free and the AST guard blocks
    ``import socket`` in strategy code; this closes the residual where a guard
    bypass reaches a socket via a transitive import. Loopback is denied too: the
    worker needs no network of any kind, and a bypass must not reach the local
    control plane (``127.0.0.1:8003``) for SSRF against the trusted host
    (the 2026-06 strategy-import security audit, R3)."""
    try:
        import socket
    except Exception:
        return

    def _deny(*_a, **_k):  # noqa: ANN002, ANN003
        raise OSError("network access is disabled in the strategy sandbox")

    _real_socket = socket.socket

    class _GuardedSocket(_real_socket):  # type: ignore[misc, valid-type]
        def connect(self, address):  # noqa: ANN001
            _deny()

        def connect_ex(self, address):  # noqa: ANN001
            _deny()

    socket.socket = _GuardedSocket  # type: ignore[misc, assignment]
    socket.create_connection = _deny  # type: ignore[assignment]


def _compute_signals(workdir: Path) -> bool:
    """Build the requested strategy and write its DirectionalSignals (4 bool columns)
    to out.parquet. Assumes the registry is already populated (discover() done).
    Runs the UNTRUSTED strategy's generate_signals. Returns True when vectorized
    signals were produced, False when the strategy has NO vectorized generate_signals
    (payload None) — the parent then falls back to the per-bar path, exactly as the
    in-process ``_resolve_strategy_vectorized_signals`` returning None does."""
    from forven.strategies import registry
    from forven.strategies.backtest import (
        _normalize_directional_signal_payload,
        _signals_from_per_bar,
    )

    request = json.loads((workdir / "request.json").read_text(encoding="utf-8"))
    df = pd.read_parquet(workdir / "in.parquet")

    strategy_type = str(request["strategy_type"])
    imported = strategy_type.startswith(registry.IMPORTED_TYPE_PREFIX)
    if imported:
        # Imported types load on demand: resolve that exact namespaced module under
        # the same AST guard without scanning the library, importing it in the
        # parent, or substituting another family.
        cls = registry.load_imported_runtime_type(strategy_type)
    else:
        cls = registry._TYPE_MAP.get(strategy_type)
    if cls is None and not imported:
        # A custom/ TYPE_NAME maps to its module only through the full scan. Only
        # the global isolation flag routes those here; pay the scan on first need.
        registry.discover()
        cls = registry._TYPE_MAP.get(strategy_type)
    if cls is None:
        raise StrategyWorkerError(f"unknown strategy type {strategy_type!r}")
    strat = cls("isolated", dict(request.get("params") or {}))
    trade_mode = str(request.get("trade_mode") or "long_only")

    if str(request.get("mode") or "") == "indicators":
        # Chart overlay: run the strategy's signal code once and return only the
        # float indicator series it computed (no signals, no objects).
        from forven.strategies.indicator_capture import collect_indicator_series

        series = collect_indicator_series(strat, df)[:_MAX_INDICATOR_SERIES]
        out = pd.DataFrame({name: arr for name, arr in series}, index=df.index, dtype=float)
        out.to_parquet(workdir / "out.parquet")
        return True

    if str(request.get("mode") or "vectorized") == "per_bar":
        # Walk the strategy's per-bar generate_signal in isolation, with the SAME
        # purity guard + bounded trailing window the in-process adapter uses.
        signals = _signals_from_per_bar(
            strat, df, warmup=int(request.get("warmup") or 0), trade_mode=trade_mode
        )
        if signals is None:
            return False
    else:
        try:
            payload = strat.generate_signals(df)
        except IndexError:
            # Classify only the strategy call, never constructors, transport,
            # or our own output normalization. Exception text is untrusted.
            raise StrategySignalIndexError() from None
        if payload is None:
            return False
        signals = _normalize_directional_signal_payload(
            payload,
            df.index,
            trade_mode=trade_mode,
            default_direction=str(request.get("default_direction") or "long"),
        )

    out = pd.DataFrame(
        {
            "long_entries": signals.long_entries.astype(bool).to_numpy(),
            "long_exits": signals.long_exits.astype(bool).to_numpy(),
            "short_entries": signals.short_entries.astype(bool).to_numpy(),
            "short_exits": signals.short_exits.astype(bool).to_numpy(),
        },
        index=df.index,
    )
    out.to_parquet(workdir / "out.parquet")
    return True


def _validate_custom_module(workdir: Path) -> dict:
    """Import + probe + certify + lookahead-scan one CUSTOM strategy module entirely
    inside the locked-down child, returning ONLY JSON metadata.

    This is the lifecycle the 2026-06 strategy-import security audit
    found unguarded: ``register_custom_strategy_file`` runs the untrusted module's
    top-level code (importlib.import_module), its ``__init__`` (probe construction)
    and ``generate_signals`` (lookahead probe) IN THE TRUSTED PARENT. Here the same
    steps run in a subprocess with a secret-free env, network denied, FS confined,
    and resource-capped — so a guard bypass cannot reach host credentials. Only the
    resulting metadata (type/params/asset/certified/lookahead) crosses back, as data."""
    request = json.loads((workdir / "request.json").read_text(encoding="utf-8"))
    module_name = str(request["module_name"])
    package = str(request.get("package") or "custom")

    from forven.strategies import registry
    from forven.strategies.certification import certify_execution_strategy
    from forven.strategies.lookahead_probe import detect_execution_crash, probe_lookahead, probe_signal_sides

    # Drop-zone files are validated as custom before moving to imported/.
    # Enforce the same guarded source and module origin in both namespaces.
    registry.discover(include_custom=False)
    try:
        module, strategy_cls = registry.load_worker_strategy_module(module_name, package=package)
    except registry.RegistryTypeError as exc:
        return {"ok": False, "error": str(exc)}
    # Mark discovery complete so certification never scans the whole library.
    registry.discover_for_single_module(module_name, package=package)

    type_name = getattr(module, "TYPE_NAME", None)
    if not type_name:
        type_name = getattr(strategy_cls, "TYPE_NAME", None)

    if not type_name:
        return {"ok": False, "error": "missing TYPE_NAME"}

    # Preserve rejection of an explicit non-strategy class even when the module
    # also has a single local subclass available to runtime discovery.
    declared = getattr(module, "STRATEGY_CLASS", None)
    if isinstance(declared, str):
        declared = getattr(module, declared, None)
    if isinstance(declared, type) and declared is not strategy_cls:
        return {"ok": False, "error": "invalid STRATEGY_CLASS"}
    validation_errors = registry._registry_type_validation_errors(strategy_cls)
    if validation_errors:
        return {"ok": False, "error": "class validation: " + "; ".join(validation_errors)}

    # Discovery never registers an imported/ module by its TYPE_NAME (only namespaced
    # keys), nor a custom/ module whose name reads as archived (``*_s12345``,
    # ``*_v2``: custom_catalog), so certification below would read "no runtime
    # class registered". This one-shot child validates exactly this module, so
    # register it by name: a graveyard re-entry check of an agent-registered
    # strategy certifies it the way intake did, and a drop-zone file named the way
    # STRATEGY_TEMPLATE.md asks ({asset}_{family}_s{XXXXX}.py) is no longer
    # archived as uncertified (9 agent strategies in 3 days, 2026-10-21).
    if str(type_name) not in registry._TYPE_MAP:
        registry.register_type(str(type_name), strategy_cls)

    probe = strategy_cls("__probe__", {})
    default_params = probe.default_params
    asset = probe.asset if hasattr(probe, "asset") else "BTC"

    # Capture the declared data requirements so the trusted parent can SEE a
    # cross-asset / multi-source need (the real class never reaches the parent). The
    # parent rejects multi-asset imports — the sandbox can't supply a second asset's
    # series, so they would silently run on incomplete data. A data_requirements() that
    # raises (or isn't a list) is reported as None → the parent treats it as unknown.
    try:
        data_reqs = probe.data_requirements()
        if not isinstance(data_reqs, list):
            data_reqs = None
    except Exception:
        data_reqs = None

    # Capture the optimizable parameter space so the parent CAN tune an imported
    # strategy (it can't introspect the absent class). JSON turns a (min, max, step)
    # tuple into a list, which the grid builder could not tell from a 3-item choice
    # list ([168, 336, 720] collapsed to one value), so each axis is tagged here:
    # {"range": [min, max, step]} or {"values": [...]}.
    try:
        param_space = probe.parameter_space()
        if isinstance(param_space, dict):
            param_space = {name: _tag_space_axis(spec) for name, spec in param_space.items()}
        else:
            param_space = None
    except Exception:
        param_space = None

    cert = certify_execution_strategy(str(type_name), default_params)
    # lookahead-probe-vacuous-pass (2026-07-25): use the STRUCTURED verdict, not the
    # `.reason`-only detect_lookahead wrapper. `.reason` is still the ONLY field that
    # blocks (a quiet strategy is not a leaking one), but the probe can now report that
    # it compared NOTHING — the all-quiet case that used to be stamped leak-free on zero
    # evidence. This is the live registration path, so the verifiability fields have to
    # cross the process boundary as data or the parent has nothing to record:
    # `intake.lookahead_verifiability()` already reads exactly these keys off this blob
    # and, until now, every payload was missing them and read as "verifiable" by default.
    lookahead = probe_lookahead(probe)
    execution_crash_reason = detect_execution_crash(probe)
    signal_sides = probe_signal_sides(probe)
    try:
        declared_modes = sorted(str(m) for m in (probe.supported_trade_modes or ()))
    except Exception:
        declared_modes = None

    return {
        "ok": True,
        "type_name": str(type_name),
        "default_params": _json_safe(default_params),
        "canonical_params": _json_safe(getattr(cert, "canonical_params", None)),
        "asset": str(asset).strip() or "BTC",
        "data_requirements": _json_safe(data_reqs) if data_reqs is not None else None,
        "parameter_space": _json_safe(param_space) if param_space is not None else None,
        "certified": bool(cert.certified),
        "cert_error": cert.primary_blocking_reason(),
        "lookahead_blocked": bool(lookahead.reason),
        "lookahead_reason": lookahead.reason,
        # Advisory, never a rejection — see intake.lookahead_verifiability().
        "lookahead_verifiable": not lookahead.inconclusive,
        "lookahead_inconclusive_reason": lookahead.inconclusive,
        "lookahead_comparisons": int(lookahead.comparisons),
        "bounded_lookback": lookahead.bounded_lookback,
        "execution_crash_reason": execution_crash_reason,
        "signal_sides": signal_sides,
        "supported_trade_modes": declared_modes,
    }


def _prepare_worker_runtime():
    """Import the trusted forven modules, deny network, then register the builtins.

    Strategy modules load per request in _compute_signals (their top-level code
    runs HERE, under the AST guard, network-denied). A full discover() at startup
    imported the whole library: past ~100s it outran READY_TIMEOUT_SECONDS, so
    every spawn was killed before it became ready (2026-10-02)."""
    import forven.strategies.backtest  # noqa: F401 — warm the (trusted) import
    from forven.strategies import registry

    _install_network_deny()
    try:
        registry.discover(include_custom=False)
    except Exception:
        # A total failure leaves an empty registry; unknown types fail per-request.
        pass


def _run_worker(workdir: Path) -> int:
    """One-shot entry point: prepare runtime, compute one request, exit."""
    status_path = workdir / "status.json"
    try:
        _prepare_worker_runtime()
        produced = _compute_signals(workdir)
        status_path.write_text(json.dumps({"ok": True, "produced": produced}), encoding="utf-8")
        return 0
    except BaseException as exc:  # noqa: BLE001 — report ANY failure as structured status
        try:
            status_path.write_text(
                json.dumps(_signal_failure(exc)),
                encoding="utf-8",
            )
        except Exception:
            pass
        return 1


def _run_validate(workdir: Path) -> int:
    """One-shot entry point: network-deny, validate one custom module, write
    result.json, exit. Does NOT discover() the whole registry — it imports only the
    single target module (its top-level code runs here, contained)."""
    try:
        _install_network_deny()
        result = _validate_custom_module(workdir)
    except BaseException as exc:  # noqa: BLE001 — report ANY failure as structured data
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:2000]}
    try:
        (workdir / "result.json").write_text(json.dumps(result), encoding="utf-8")
    except Exception:
        pass
    return 0 if result.get("ok") else 1


def _serve() -> int:
    """Persistent entry point: prepare runtime ONCE, then loop on newline-delimited
    JSON requests from stdin (each names a workdir), acking each on stdout."""
    _prepare_worker_runtime()
    sys.stdout.write(json.dumps({"ready": True}) + "\n")
    sys.stdout.flush()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        if line == "__shutdown__":
            break
        try:
            msg = json.loads(line)
            workdir = Path(msg["workdir"])
            produced = _compute_signals(workdir)
            (workdir / "status.json").write_text(json.dumps({"ok": True, "produced": produced}), encoding="utf-8")
            ack = {"ok": True, "produced": produced}
        except BaseException as exc:  # noqa: BLE001 — a bad request must not kill the worker
            ack = _signal_failure(exc)
        sys.stdout.write(json.dumps(ack) + "\n")
        sys.stdout.flush()
    return 0


# ---------------------------------------------------------------------------
# Parent side (trusted host process): a persistent, reusable worker
# ---------------------------------------------------------------------------

def _build_worker_env() -> dict:
    # ENV-HERMETIC-1: PYTHONPATH is pinned to the repo root ONLY — never extended
    # with the parent's value. On machines with a global Anaconda, an inherited
    # PYTHONPATH re-rooted the worker's pandas/numpy resolution away from the
    # project venv, so `import pandas` failed inside the sandbox while the parent
    # ran fine — bricking all custom-strategy registration for that user. The
    # allowlist likewise no longer passes PYTHONPATH/PYTHONHOME through.
    extra = {"PYTHONPATH": str(REPO_ROOT), WORKER_ENV_FLAG: "1"}
    for _k, _v in _BLAS_THREAD_ENV.items():
        extra[_k] = os.environ.get(_k, _v)
    env = build_subprocess_env(extra=extra)
    env.setdefault("PATH", os.environ.get("PATH", "/usr/bin:/usr/local/bin"))
    env.setdefault("HOME", tempfile.gettempdir())
    return env


def _worker_env_diagnostic() -> str:
    """One line naming the interpreter the worker runs on — the first question
    when its imports fail (venv vs global Anaconda) and invisible in a bare
    ImportError traceback."""
    return (
        f"worker interpreter: {PYTHON_EXE} (sys.prefix={sys.prefix}); "
        "if imports fail here but the app runs, check for a global Anaconda/"
        "PYTHONPATH contaminating the environment and start the backend from "
        "the project venv"
    )


class _PersistentWorker:
    """A long-lived signal-gen subprocess. Imports + discover() once, then serves
    many requests. A daemon thread drains stdout into a queue so requests can time
    out portably (no select on Windows pipes)."""

    def __init__(self) -> None:
        self._acks: "queue.Queue[dict]" = queue.Queue()
        self._proc: subprocess.Popen | None = None
        self._job = None
        self._kernel32 = None
        self._stderr_f = None
        self._stderr_path = Path(tempfile.gettempdir()) / f"forven_strat_worker_{os.getpid()}.stderr.log"
        self._spawn()

    def _spawn(self) -> None:
        env = _build_worker_env()
        self._stderr_f = open(self._stderr_path, "w", encoding="utf-8")  # a FILE (won't deadlock on a full pipe)
        cmd = [PYTHON_EXE, "-m", "forven.sandbox.strategy_worker", "--serve"]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_f,
            text=True,
            bufsize=1,
            env=env,
            cwd=str(REPO_ROOT),
            # No lifetime CPU cap: on Linux RLIMIT_CPU killed this long-lived worker
            # after 30 CPU-seconds in total, mid-request for whichever strategy was
            # running. Each request is bounded by its own wall-clock timeout instead.
            preexec_fn=(None if IS_WINDOWS else _build_posix_preexec(PERSISTENT_MAX_MEMORY_MB, cpu_seconds=None)),
            creationflags=NO_WINDOW_CREATION_FLAGS,
        )
        if IS_WINDOWS:
            self._job, self._kernel32 = _create_windows_job_object(PERSISTENT_MAX_MEMORY_MB)
            if self._job and self._kernel32:
                _assign_pid_to_job(self._job, self._kernel32, self._proc.pid)
        threading.Thread(target=self._read_loop, daemon=True).start()
        try:
            from forven.work_budget import remaining_time

            ready = self._acks.get(timeout=remaining_time(READY_TIMEOUT_SECONDS))
        except (queue.Empty, TimeoutError):
            self.shutdown()
            raise StrategyWorkerError(
                f"strategy worker did not become ready: {self.stderr_tail()} "
                f"[{_worker_env_diagnostic()}]"
            )
        if not ready.get("ready"):
            self.shutdown()
            raise StrategyWorkerError(
                f"strategy worker failed to report ready: {ready.get('error') or self.stderr_tail()} "
                f"[{_worker_env_diagnostic()}]"
            )

    def _read_loop(self) -> None:
        try:
            assert self._proc is not None and self._proc.stdout is not None
            for raw in self._proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    self._acks.put(json.loads(line))
                except Exception:
                    pass
        finally:
            self._acks.put({"_eof": True})

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def request(self, workdir: Path, timeout: float) -> dict:
        if not self.alive() or self._proc is None or self._proc.stdin is None:
            raise StrategyWorkerError("strategy worker is not alive")
        self._proc.stdin.write(json.dumps({"workdir": str(workdir)}) + "\n")
        self._proc.stdin.flush()
        ack = self._acks.get(timeout=timeout)  # raises queue.Empty on timeout
        if ack.get("_eof"):
            raise StrategyWorkerError("strategy worker exited mid-request")
        return ack

    def exit_description(self) -> str:
        """How the process ended (``exit code 1``, ``killed by SIGKILL``), or ``""``."""
        if self._proc is None:
            return ""
        try:
            code = self._proc.wait(timeout=1)
        except Exception:
            return ""
        if code >= 0:
            return f"exit code {code}"
        try:
            return f"killed by {signal.Signals(-code).name}"
        except ValueError:
            return f"killed by signal {-code}"

    def stderr_tail(self) -> str:
        try:
            if self._stderr_f is not None:
                self._stderr_f.flush()
            return self._stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:].strip()
        except Exception:
            return ""

    def shutdown(self) -> None:
        try:
            if self.alive() and self._proc is not None and self._proc.stdin is not None:
                self._proc.stdin.write("__shutdown__\n")
                self._proc.stdin.flush()
                self._proc.wait(timeout=3)
        except Exception:
            pass
        try:
            if self.alive() and self._proc is not None:
                self._proc.kill()
        except Exception:
            pass
        _close_job(self._job, self._kernel32)
        try:
            if self._stderr_f is not None:
                self._stderr_f.close()
        except Exception:
            pass


_worker_lock = threading.Lock()
_worker: "_PersistentWorker | None" = None


def _reset_worker() -> None:
    global _worker
    if _worker is not None:
        try:
            _worker.shutdown()
        except Exception:
            pass
    _worker = None


def _get_worker() -> "_PersistentWorker":
    global _worker
    if _worker is not None and _worker.alive():
        return _worker
    _reset_worker()
    _worker = _PersistentWorker()
    return _worker


atexit.register(_reset_worker)


def _request_signals(
    df: pd.DataFrame, request: dict, strategy_type: str, timeout: int, reader=None
) -> "DirectionalSignals | None":
    """Send one signal-gen request to the persistent worker and return validated,
    schema-checked DirectionalSignals — or ``None`` when the worker produced none for
    this mode (the strategy has no signals there → caller falls back). Raises
    :class:`StrategyWorkerError` on timeout / worker death / malformed output (fail
    closed — never a silent in-process fallback, which would defeat the isolation)."""
    from forven.work_budget import remaining_time

    def prepare(stack: ExitStack) -> Path:
        # A dead child may have left a response behind before its ack was
        # lost. Never let a replacement worker reuse its inputs or output.
        workdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="forven_strat_")))
        try:
            df.to_parquet(workdir / "in.parquet")
        except Exception as exc:  # a non-serializable frame is a programming error
            raise StrategyWorkerError(f"failed to serialize input frame: {exc}") from exc
        (workdir / "request.json").write_text(json.dumps(request), encoding="utf-8")
        return workdir

    with ExitStack() as stack:
        workdir = prepare(stack)
        if not _worker_lock.acquire(timeout=remaining_time(timeout)):
            raise StrategyWorkerError("isolated signal worker queue timed out before execution")
        try:
            # One retry on a fresh worker when the process dies under us: a death
            # caused by something else (an OS kill, a previous request's leftovers)
            # must not cost a held position its exit signal for this scan.
            for attempt in (1, 2):
                worker = _get_worker()  # a failed spawn raises its own, more useful error
                try:
                    ack = worker.request(workdir, remaining_time(timeout))
                    break
                except (queue.Empty, TimeoutError):
                    # A late ack would corrupt the next request's exchange → respawn.
                    _reset_worker()
                    raise StrategyWorkerError(
                        f"isolated signal generation for {strategy_type!r} timed out after {timeout}s"
                    )
                except (StrategyWorkerError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    # The process may disappear between alive() and the pipe
                    # write or flush. Only retry isolated signal computation.
                    tail = worker.stderr_tail()
                    exit_note = worker.exit_description()
                    _reset_worker()
                    if attempt == 2:
                        raise StrategyWorkerError(
                            f"isolated worker for {strategy_type!r} died"
                            + (f" ({exit_note})" if exit_note else "")
                            + (f": {tail}" if tail else "")
                        )
                    remaining_time(timeout)
                    workdir = prepare(stack)
        finally:
            _worker_lock.release()

        if not ack.get("ok"):
            if (
                request.get("mode") == "vectorized"
                and ack.get("reason_code") == StrategySignalIndexError.reason_code
            ):
                raise StrategySignalIndexError()
            detail = ack.get("error") or _read_status_error(workdir) or "unknown error"
            raise StrategyWorkerError(f"isolated signal generation for {strategy_type!r} failed: {detail}")
        if not ack.get("produced", True):
            return None  # strategy produced no signals for this mode → caller falls back

        out_path = workdir / "out.parquet"
        if not out_path.exists():
            raise StrategyWorkerError(f"isolated worker for {strategy_type!r} produced no output")
        return (reader or _read_and_validate_signals)(out_path, df.index, strategy_type)


def capture_indicator_series_isolated(
    df: pd.DataFrame,
    strategy_type: str,
    params: dict,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> list:
    """Chart overlay for an isolated strategy: the worker runs its signal code and
    hands back only the float indicator series it computed, as (name, array) pairs
    aligned to ``df``. Same worker, limits and fail-closed rules as signal requests."""
    result = _request_signals(
        df,
        {"mode": "indicators", "strategy_type": strategy_type, "params": params or {}},
        strategy_type,
        timeout,
        reader=_read_and_validate_indicator_series,
    )
    return result or []


def compute_directional_signals_isolated(
    df: pd.DataFrame,
    strategy_type: str,
    params: dict,
    *,
    trade_mode: str,
    default_direction: str = "long",
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> "DirectionalSignals | None":
    """Run the strategy's VECTORIZED ``generate_signals(df)`` in the isolated worker.
    Returns normalized DirectionalSignals, or ``None`` when the strategy has no
    vectorized ``generate_signals`` (caller falls back to the per-bar path). Output is
    byte-identical to building the strategy in-process and normalizing its payload."""
    return _request_signals(
        df,
        {
            "mode": "vectorized",
            "strategy_type": strategy_type,
            "params": params or {},
            "trade_mode": trade_mode,
            "default_direction": default_direction,
        },
        strategy_type,
        timeout,
    )


def compute_per_bar_signals_isolated(
    df: pd.DataFrame,
    strategy_type: str,
    params: dict,
    *,
    warmup: int,
    trade_mode: str,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> "DirectionalSignals | None":
    """Run the per-bar adapter (``_signals_from_per_bar`` — walks ``generate_signal``
    over a trailing window) in the isolated worker, for a strategy with NO vectorized
    ``generate_signals``. Returns the DirectionalSignals, or ``None`` when the strategy
    has no usable/pure per-bar method (caller falls back to the legacy slow path),
    byte-identical to the in-process adapter."""
    return _request_signals(
        df,
        {
            "mode": "per_bar",
            "strategy_type": strategy_type,
            "params": params or {},
            "trade_mode": trade_mode,
            "warmup": int(warmup),
        },
        strategy_type,
        timeout,
    )


def validate_custom_module_isolated(
    module_name: str, *, package: str = "custom", timeout: int = VALIDATE_TIMEOUT_SECONDS
) -> dict:
    """Validate a custom strategy module OUT-OF-PROCESS and return its metadata dict.

    ``package`` selects the source package — ``"custom"`` (locally-authored) or
    ``"imported"`` (untrusted-origin, sandbox-only). Either way the module is
    imported only inside the locked-down child, never the trusted parent.

    Spawns a one-shot, secret-free, network-denied, FS-confined, resource-capped child
    that imports the module, builds the probe, certifies, and lookahead-scans it — so
    none of that untrusted code runs in the trusted parent. Returns
    ``{ok, type_name, default_params, canonical_params, asset, certified, cert_error,
    lookahead_blocked, lookahead_reason, lookahead_verifiable,
    lookahead_inconclusive_reason, lookahead_comparisons, bounded_lookback}`` on
    success, or ``{ok: False, error}``. The four verifiability keys are ADVISORY —
    ``lookahead_reason`` alone rejects; the rest tell the operator whether the green
    tick was earned (``intake.lookahead_verifiability`` normalizes them).
    Raises :class:`StrategyWorkerError` on timeout / no result (fail closed)."""
    with tempfile.TemporaryDirectory(prefix="forven_validate_") as tmp:
        workdir = Path(tmp)
        (workdir / "request.json").write_text(
            json.dumps({"module_name": str(module_name), "package": str(package)}),
            encoding="utf-8",
        )
        env = _build_worker_env()
        proc = subprocess.Popen(
            [PYTHON_EXE, "-m", "forven.sandbox.strategy_worker", "--validate", str(workdir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
            preexec_fn=(None if IS_WINDOWS else _build_posix_preexec(PERSISTENT_MAX_MEMORY_MB)),
            creationflags=NO_WINDOW_CREATION_FLAGS,
        )
        job = kernel32 = None
        if IS_WINDOWS:
            job, kernel32 = _create_windows_job_object(PERSISTENT_MAX_MEMORY_MB)
            if job and kernel32:
                _assign_pid_to_job(job, kernel32, proc.pid)
        try:
            _, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            _close_job(job, kernel32)
            raise StrategyWorkerError(
                f"isolated validation of {module_name!r} timed out after {timeout}s"
            )
        finally:
            _close_job(job, kernel32)

        result_path = workdir / "result.json"
        if not result_path.exists():
            tail = (stderr or "").strip()[-1500:]
            raise StrategyWorkerError(
                f"isolated validation of {module_name!r} produced no result"
                + (f": {tail}" if tail else "")
            )
        try:
            return json.loads(result_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise StrategyWorkerError(
                f"isolated validation of {module_name!r} returned malformed result: {exc}"
            ) from exc


def _read_status_error(workdir: Path) -> str:
    try:
        status = json.loads((workdir / "status.json").read_text(encoding="utf-8"))
        return str(status.get("error") or "")
    except Exception:
        return ""


def _read_and_validate_signals(out_path: Path, index: pd.Index, strategy_type: str) -> DirectionalSignals:
    """Read the worker's parquet output as DATA and re-validate its schema before
    trusting it. Parquet carries no executable payload, and we never accept a column
    set / length / index we did not ask for."""
    out = pd.read_parquet(out_path)
    missing = [c for c in _SIGNAL_COLUMNS if c not in out.columns]
    if missing:
        raise StrategyWorkerError(
            f"isolated worker for {strategy_type!r} returned columns {list(out.columns)} (missing {missing})"
        )
    if len(out) != len(index):
        raise StrategyWorkerError(
            f"isolated worker for {strategy_type!r} returned {len(out)} rows, expected {len(index)}"
        )
    if not out.index.equals(index):
        raise StrategyWorkerError(f"isolated worker for {strategy_type!r} returned a misaligned index")
    return DirectionalSignals(
        long_entries=out["long_entries"].astype(bool),
        long_exits=out["long_exits"].astype(bool),
        short_entries=out["short_entries"].astype(bool),
        short_exits=out["short_exits"].astype(bool),
    )


def _read_and_validate_indicator_series(out_path: Path, index: pd.Index, strategy_type: str) -> list:
    """Read the worker's overlay parquet as DATA: aligned float columns only, capped
    in count, names cleaned before they reach the dashboard."""
    import numpy as np

    from forven.strategies.indicator_capture import clean_series_name

    out = pd.read_parquet(out_path)
    if len(out) != len(index) or not out.index.equals(index):
        raise StrategyWorkerError(f"isolated worker for {strategy_type!r} returned misaligned indicator series")
    series: list = []
    seen: set[str] = set()
    for col in list(out.columns)[:_MAX_INDICATOR_SERIES]:
        name = clean_series_name(col)
        if not name or name in seen or not pd.api.types.is_float_dtype(out[col].dtype):
            continue
        seen.add(name)
        series.append((name, out[col].to_numpy(dtype=float, na_value=np.nan)))
    return series


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--serve":
        raise SystemExit(_serve())
    if len(sys.argv) > 2 and sys.argv[1] == "--validate":
        raise SystemExit(_run_validate(Path(sys.argv[2])))
    _wd = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    raise SystemExit(_run_worker(_wd))
