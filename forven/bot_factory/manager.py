"""Bot process manager — spawn, stop, monitor, and recover bot subprocesses."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

import psutil
from filelock import FileLock, Timeout

from forven.bot_factory.broker_client import BOT_TOKEN_ENV, BROKER_HOST_ENV, NO_MASTER_KEY_ENV
from forven.bot_factory.bot_writes import VIA_API_ENV
from forven.bot_factory.performance import parse_time
from forven.bot_factory.os_isolation import (
    SandboxStatus,
    database_lock_enabled,
    ensure_sandbox_ready,
    sandbox_enabled,
    sandbox_env,
    set_database_closed,
    spawn_sandboxed,
)
from forven.config import FORVEN_DB, FORVEN_HOME
from forven.db import (
    bot_daily_pause,
    get_bot,
    get_bot_status,
    get_running_bots,
    log_activity,
    reconcile_orphaned_bot_trades,
    set_bot_run_id,
    set_bot_status,
)

logger = logging.getLogger(__name__)

# How often to check heartbeats (seconds)
_MONITOR_INTERVAL = 30
# How long before a heartbeat is considered stale
# Must be generous — LLM calls + market data fetch can take 30-60s per tick
_HEARTBEAT_STALE_SECONDS = 180
_REPO_ROOT = Path(__file__).resolve().parents[2]


# ── Per-bot credential broker (parent side) ─────────────────────────
#
# Bot subprocesses never receive the master encryption key, so they cannot
# decrypt Forven's secret stores (provider logins, exchange keys, webhooks).
# Each spawn is issued a random token; the bot presents it to the parent API,
# which decrypts and returns ONLY the LLM provider credential that bot is
# configured to use. OAuth refresh happens here, in the process that owns the
# encrypted store. The bot-side client is forven.bot_factory.broker_client.

_KV_PREFIX = "forven:bot-cred-token:"


def _kv_key(bot_id: str) -> str:
    return f"{_KV_PREFIX}{bot_id}"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_bot_token(bot_id: str, provider: str) -> str:
    """Mint a fresh token for one bot spawn; only its hash is stored.

    The hash is persisted (not held in memory) so a bot that survives an API
    restart and is adopted by the new process can still fetch credentials.
    The provider is pinned to the spawn: the runner loads its config once, so
    an edit to a running bot's model must not switch which login it is served.
    """
    from forven.db import kv_set

    token = secrets.token_urlsafe(32)
    # db_free: this spawn's code reaches Forven only through the API, so the
    # database can be closed to it.
    # live_via_api: Forven places this spawn's live orders, so it holds no
    # exchange keys and needs no database either.
    via_api = _bots_use_api()
    kv_set(
        _kv_key(bot_id),
        {"hash": _digest(token), "provider": provider, "db_free": via_api, "live_via_api": via_api},
    )
    return token


def _bots_use_api() -> bool:
    return str(os.environ.get(VIA_API_ENV, "1")).strip() != "0"


def verify_bot_token(bot_id: str, token: str | None) -> str | None:
    """The provider pinned to this bot's spawn when the token matches, else None."""
    from forven.db import kv_get

    if not bot_id or not token:
        return None
    record = kv_get(_kv_key(bot_id))
    if not isinstance(record, dict):
        return None
    expected = str(record.get("hash") or "")
    provider = str(record.get("provider") or "")
    if not expected or not provider or not hmac.compare_digest(expected, _digest(token)):
        return None
    return provider


def revoke_bot_token(bot_id: str) -> None:
    from forven.db import kv_set

    try:
        kv_set(_kv_key(bot_id), {})
    except Exception:
        logger.debug("Could not revoke credential token for bot %s", bot_id, exc_info=True)


def bot_process_is_live(bot_id: str, *, maintenance: bool = False) -> bool:
    """Require a live runner. Paused workers may perform risk maintenance only.

    The broker requires this on top of the token, so a token copied out of a
    bot that has since exited (on any path, including a runner-initiated
    shutdown that never reaches monitor_bots) stops working.
    """
    status = get_bot_status(bot_id) or {}
    pid = status.get("pid")
    paused = maintenance and status.get("status") == "paused" and status.get("run_id")
    if not pid or (status.get("status") != "running" and not paused):
        return False
    if not status.get("run_id"):  # pre-run-ID workers
        return _is_pid_alive(int(pid))
    try:
        return _verified_runner(bot_id, status) is not None
    except ValueError:
        return False


def resolve_bot_provider(bot_config: dict) -> str:
    """The LLM provider a bot's model resolves to (canonical resolver)."""
    try:
        from forven.ai import normalize_provider_and_model

        provider, _ = normalize_provider_and_model("auto", bot_config.get("model") or "")
        return str(provider or "openai")
    except Exception:
        return "openai"


def brokered_credential_for_bot(bot_id: str, provider: str) -> dict:
    """Decrypt and return only the bot's own provider credential.

    ``provider`` is the one pinned to the bot's spawn token, never taken from
    the request, so a bot cannot ask for another provider's login. Raises
    LookupError when the bot is unknown and ValueError when the provider has
    no usable credential.
    """
    from forven.auth.store import get_profile, get_token
    from forven.db import get_bot

    if not get_bot(bot_id):
        raise LookupError(f"Bot {bot_id} not found")
    try:
        token = get_token(provider)  # refreshes OAuth in the parent if needed
    except Exception as exc:
        raise ValueError(f"No usable {provider} credential: {exc}") from exc
    profile = get_profile(provider) or {}
    payload: dict = {"provider": provider, "access": token}
    base_url = str(profile.get("base_url") or "").strip()
    if base_url:
        payload["base_url"] = base_url
    expires = profile.get("expires")
    if isinstance(expires, (int, float)) and expires > 0:
        payload["expires"] = int(expires)
    return payload


# ── Model availability ──────────────────────────────────────────────
# A bot calls its model on every decision, so Start checks the model is
# callable here first. These live in the manager (not the leaf ai_costs
# module) because they need forven.ai / model_selection.


def resolve_bot_route(model: str | None) -> tuple[str, str]:
    """(provider, model_id) a bot's model string routes to, falling back to
    the operator's primary model when the bot has none."""
    from forven.ai import normalize_provider_and_model

    if not str(model or "").strip():
        from forven.model_routing import get_primary_provider_model

        provider, model_id = get_primary_provider_model()
        return normalize_provider_and_model(provider, model_id)
    return normalize_provider_and_model("auto", model)


def default_model_key() -> str | None:
    """The operator's primary model as a "provider:model" key, or None."""
    try:
        from forven.model_routing import get_primary_provider_model

        provider, model_id = get_primary_provider_model()
    except Exception:
        return None
    provider = str(provider or "").strip().lower()
    model_id = str(model_id or "").strip()
    if not provider or not model_id:
        return None
    return f"{provider}:{model_id}"


def check_bot_model(model: str | None) -> dict:
    """Whether a bot's model can be called on this install.

    Mirrors the gate every provider call passes (model_selection.assert_callable):
    the provider must be connected and the model enabled or selected somewhere.
    Returns {ok, provider, model_id, reason, default_model}.
    """
    default_key = default_model_key()
    try:
        provider, model_id = resolve_bot_route(model)
    except Exception as exc:
        return {
            "ok": False, "provider": None, "model_id": str(model or ""),
            "reason": f"Model '{model}' can't be resolved to a provider ({exc}).",
            "default_model": default_key,
        }
    try:
        from forven.model_selection import enforcement_enabled, is_callable, provider_is_connected

        # Before enforcement is armed (tests, scripts) calls aren't gated, so
        # neither is Start.
        if not enforcement_enabled() or is_callable(provider, model_id):
            return {
                "ok": True, "provider": provider, "model_id": model_id,
                "reason": None, "default_model": default_key,
            }
        if not provider_is_connected(provider):
            reason = f"Provider '{provider}' isn't connected, so model '{model_id}' can't be called."
        else:
            reason = (
                f"Model '{model_id}' isn't enabled for {provider} (it may have been "
                "retired or removed from your model list)."
            )
    except Exception as exc:
        logger.debug("Bot model check failed for %s: %s", model, exc)
        return {
            "ok": True, "provider": provider, "model_id": model_id,
            "reason": None, "default_model": default_key,
        }
    return {
        "ok": False, "provider": provider, "model_id": model_id,
        "reason": reason, "default_model": default_key,
    }


def _is_pid_alive(pid: int) -> bool:
    """Check if a process is alive by PID."""
    if pid <= 0:
        return False
    try:
        process = psutil.Process(pid)
        if not process.is_running():
            return False
        if process.status() == psutil.STATUS_ZOMBIE:
            return False
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except psutil.AccessDenied:
        return True
    return True


def _build_isolated_env(bot_config: dict, bot_token: str | None = None) -> dict[str, str]:
    """Build a minimal environment for the bot subprocess.

    Passes FORVEN_HOME, BOT_ID, minimal system vars, the ChromaDB in-process
    guard, and only the credential(s) for the bot's RESOLVED LLM provider. Does
    NOT inherit the parent's full environment (no Discord/exchange secrets, etc.).
    """
    from forven.data import DATA_DIR

    env = {
        "FORVEN_HOME": str(FORVEN_HOME),
        # The backend resolves its market-data folder from its own environment:
        # with no FORVEN_HOME set (a source install) that is <repo>/data. A bot
        # is always handed FORVEN_HOME, which on its own would point it at
        # FORVEN_HOME/data instead: a folder that does not exist on a source
        # install (the bot's higher-timeframe input came back empty) or an old
        # copy that nothing updates (it read weeks-old candles as current).
        "FORVEN_DATA_DIR": str(DATA_DIR),
        "BOT_ID": bot_config["id"],
        # Minimal system env needed for Python to function
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
        # Windows needs these for Path.home() and user-level operations
        "USERPROFILE": os.environ.get("USERPROFILE", ""),
        "HOMEDRIVE": os.environ.get("HOMEDRIVE", ""),
        "HOMEPATH": os.environ.get("HOMEPATH", ""),
        "APPDATA": os.environ.get("APPDATA", ""),
        "LOCALAPPDATA": os.environ.get("LOCALAPPDATA", ""),
    }

    # Preserve the historical Windows memory opt-out across upgrades.
    # Enabling recall changes the observations sent to the model.
    if sys.platform.startswith("win"):
        env.setdefault("FORVEN_DISABLE_CHROMA_IN_PROCESS", "1")
    # #117: the bot never gets the master encryption key, whether it comes
    # from FORVEN_ENCRYPTION_KEY or the key file, and its secret_storage
    # refuses to load one. Its own provider login is served by the parent's
    # credential broker (below) using this per-spawn token.
    env[NO_MASTER_KEY_ENV] = "1"
    if not _bots_use_api():
        env[VIA_API_ENV] = "0"
    if bot_token:
        env[BOT_TOKEN_ENV] = bot_token
    env["FORVEN_PORT"] = os.environ.get("FORVEN_PORT", "8003")
    env[BROKER_HOST_ENV] = _broker_host()

    for guard_var in (
        "FORVEN_DISABLE_CHROMA_IN_PROCESS",
        "FORVEN_DISABLE_CHROMA",
        "ANONYMIZED_TELEMETRY",
    ):
        val = os.environ.get(guard_var)
        if val:
            env[guard_var] = val

    # Forward only the credential(s) for the bot's RESOLVED provider, derived
    # via the canonical resolver (not a model-name substring heuristic), so a
    # zai / openrouter / anthropic / deepseek bot whose key lives only in the
    # environment can actually authenticate.
    provider = resolve_bot_provider(bot_config)

    try:
        from forven.auth.store import _ENV_ACCESS_TOKEN_KEYS, _ENV_BASE_URL_KEYS

        token_keys = _ENV_ACCESS_TOKEN_KEYS.get(provider, ("OPENAI_API_KEY",))
        base_url_keys = _ENV_BASE_URL_KEYS.get(provider, ())
    except Exception:
        token_keys = ("OPENAI_API_KEY",)
        base_url_keys = ()

    forwarded = False
    for var in (*token_keys, *base_url_keys):
        val = os.environ.get(var)
        if val:
            env[var] = val
            forwarded = True

    # Safety net: keep the prior "unknown → OpenAI" behavior so a provider whose
    # credential lives on-disk (FORVEN_HOME, already forwarded) still has a key
    # path, and a misresolved provider isn't left with nothing.
    if not forwarded:
        openai_key = os.environ.get("OPENAI_API_KEY")
        if openai_key:
            env["OPENAI_API_KEY"] = openai_key

    # Forven places a live bot's orders for it (bot_writes.live), so by
    # default no bot gets exchange keys. Only with FORVEN_BOT_WRITES_VIA_API=0
    # does a LIVE-armed bot place orders from its own process through the
    # sanctioned live stack (bot_factory.live_exec); then it gets exactly the
    # Hyperliquid credentials, from the environment or the Settings store.
    if str(bot_config.get("execution_mode") or "paper").strip().lower() == "live" and not _bots_use_api():
        for var in (
            "FORVEN_HL_API_SECRET", "HL_API_SECRET",
            "FORVEN_HL_API_KEY", "HL_API_KEY",
            "FORVEN_HL_WALLET_ADDRESS", "HL_WALLET_ADDRESS",
            "FORVEN_HL_USE_TESTNET", "USE_TESTNET",
        ):
            val = os.environ.get(var)
            if val:
                env[var] = val
        # Without the master key the bot can't decrypt the Settings store
        # itself, so the parent resolves the Hyperliquid credentials and
        # hands over exactly those (live bots only, as before).
        for var, val in _resolve_live_exchange_env().items():
            env.setdefault(var, val)

    return env


def _broker_host() -> str:
    """The address a bot should use to reach this API's credential broker.

    Follows the API's bind host: a wildcard bind is reached over the matching
    loopback, a specific address (e.g. ``::1``) directly.
    """
    try:
        from forven.api_security import resolved_bind_host

        host = resolved_bind_host().strip().strip("[]")
    except Exception:
        host = ""
    if host in {"", "0.0.0.0"}:
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def _resolve_live_exchange_env() -> dict[str, str]:
    """Hyperliquid credentials from the encrypted Settings store, as env vars."""
    try:
        from forven.exchange.hyperliquid import _load_creds_from_forven_settings

        creds = _load_creds_from_forven_settings() or {}
    except Exception:
        logger.warning("Could not resolve Hyperliquid credentials for a live bot", exc_info=True)
        return {}
    mapping = {
        "HL_API_SECRET": "FORVEN_HL_API_SECRET",
        "HL_API_KEY": "FORVEN_HL_API_KEY",
        "HL_WALLET_ADDRESS": "FORVEN_HL_WALLET_ADDRESS",
        "USE_TESTNET": "FORVEN_HL_USE_TESTNET",
    }
    return {env_var: str(creds[key]) for key, env_var in mapping.items() if creds.get(key)}


def _sandbox_protected_paths() -> list[Path]:
    """Files a sandboxed bot must not be able to read: the master key wherever
    it lives, and .env files."""
    from forven.secret_storage import _legacy_key_path, secret_config_dir

    return [secret_config_dir(), _legacy_key_path(), _REPO_ROOT / ".env", FORVEN_HOME / ".env"]


_sandbox_warned = False


def bot_sandbox_status() -> SandboxStatus | None:
    """The low-integrity sandbox's state, or None when it is off (non-Windows,
    or FORVEN_BOT_SANDBOX=0). Prepares and self-checks it on first use."""
    if not sandbox_enabled():
        return None
    status = ensure_sandbox_ready(FORVEN_HOME, _sandbox_protected_paths(), FORVEN_DB, _REPO_ROOT)
    global _sandbox_warned
    if status.problems and not _sandbox_warned:
        # A busy-database failure is retried at the next start, so only warn
        # once the result is final. The log line survives a busy activity log.
        _sandbox_warned = not status.transient
        what = "Bot sandbox is on, with caveats" if status.usable else "Bots are starting without the sandbox"
        logger.warning("%s: %s", what, "; ".join(status.problems))
        log_activity(
            "warning", "bot_factory",
            f"{what}: {'; '.join(status.problems)}",
            {"usable": status.usable, "problems": status.problems},
        )
    return status


def _database_can_close() -> bool:
    """True when every running bot's code reaches Forven only through the API
    (for a live bot, its orders too)."""
    from forven.db import kv_get

    if not _bots_use_api():
        return False
    for row in get_running_bots():
        bot_id = row.get("bot_id")
        pid = row.get("pid")
        if not pid or not _is_pid_alive(int(pid)):
            continue
        record = kv_get(_kv_key(bot_id))
        if not isinstance(record, dict) or not record.get("db_free"):
            return False
        bot = get_bot(bot_id) or {}
        if str(bot.get("execution_mode") or "paper").strip().lower() == "live" and not record.get("live_via_api"):
            return False
    return True


def sync_database_lock(*, live_starting: bool = False) -> bool | None:
    """Close the database to sandboxed bots when nothing running needs it,
    or open it again. Returns whether it is now closed (None when the sandbox
    or the lock is off). Never raises."""
    try:
        if not database_lock_enabled():
            return None
        status = bot_sandbox_status()
        if status is None or not status.usable or not status.can_close_database:
            return None
        closed = not live_starting and _database_can_close()
        if not set_database_closed(FORVEN_DB, closed):
            if closed:
                set_database_closed(FORVEN_DB, False)
            return False
        return closed
    except Exception:
        logger.warning("Could not update the bot database lock", exc_info=True)
        return None


def warm_bot_sandbox() -> None:
    """Prepare and self-check the sandbox in the background at API startup, so
    the first bot start doesn't pay for it (a slow Start can time out in the
    UI and be clicked again)."""

    def _run() -> None:
        try:
            bot_sandbox_status()
            sync_database_lock()
        except Exception:
            logger.warning("Bot sandbox warm-up failed", exc_info=True)

    if sandbox_enabled():
        threading.Thread(target=_run, name="bot-sandbox-warmup", daemon=True).start()


def _bot_log_path(bot_id: str) -> Path:
    """Get the log file path for a bot subprocess."""
    log_dir = FORVEN_HOME / "logs" / "bots"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"bot-{bot_id}.log"


# Max size of a per-bot log before it's rotated (one .1 backup kept) so long
# soaks don't grow the append-only log unbounded.
_MAX_BOT_LOG_BYTES = 10 * 1024 * 1024


def _rotate_log_if_large(log_path: Path) -> None:
    """Rotate a bot log that has grown past the size cap, keeping one backup."""
    try:
        if log_path.exists() and log_path.stat().st_size > _MAX_BOT_LOG_BYTES:
            backup = log_path.with_suffix(log_path.suffix + ".1")
            try:
                if backup.exists():
                    backup.unlink()
            except Exception:
                pass
            log_path.replace(backup)
    except Exception:
        pass


class _BotTransition:
    """A reentrant lock for API threads and a process-wide lease for sibling workers."""

    def __init__(self, path: Path) -> None:
        self.guard = threading.RLock()
        self.lease = FileLock(path, timeout=0, mode=0o600)


_lifecycle_locks: WeakValueDictionary[Path, _BotTransition] = WeakValueDictionary()
_lifecycle_guard = threading.Lock()


@contextmanager
def bot_transition_lock(bot_id: str) -> Iterator[None]:
    """Serialize starts, stops, mode changes and removal across API workers."""
    from forven import config

    path = Path(config.FORVEN_HOME) / "bot-locks" / f"{_digest(bot_id)}.lock"
    with _lifecycle_guard:
        lock = _lifecycle_locks.setdefault(path, _BotTransition(path))
    with lock.guard:
        try:
            if path.is_symlink() or path.parent.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
                raise ValueError("The bot lock file is not private. Check the bot-locks directory.")
            lease = lock.lease.acquire()
        except Timeout as exc:
            raise ValueError("Another Forven process is updating this bot. Refresh Bot Factory and retry.") from exc
        except OSError as exc:
            raise ValueError("Could not lock the bot. Check permissions on the bot-locks directory.") from exc
        with lease:
            yield


def _verified_runner(bot_id: str, status: dict, *, owned: bool = False) -> psutil.Process | None:
    """Resolve a live runner without ever signaling an unverified or recycled PID."""
    pid = int(status.get("pid") or 0)
    if not pid or not _is_pid_alive(pid):
        return None
    message = "Cannot verify the bot process. Check its PID and run ID in Diagnostics before retrying."
    if pid <= 1 or pid == os.getpid():
        raise ValueError(message)
    try:
        process = psutil.Process(pid)
        args = process.cmdline()[1:]
        # Match the complete argv issued by _start_bot, not substrings.
        # Windows launcher shims can have a different executable name.
        if len(args) < 6 or not args[5].isdigit() or int(args[5]) <= 0:
            raise ValueError(message)
        expected = ["-m", "forven.bot_factory.runner", "--bot-id", bot_id, "--parent-pid", args[5]]
        if status.get("run_id"):
            expected.extend(["--run-id", status["run_id"]])
        if args != expected or (owned and int(args[5]) != os.getpid()):
            raise ValueError(message)
        return process if process.is_running() else None
    except psutil.NoSuchProcess:
        return None
    except (psutil.AccessDenied, OSError) as exc:
        raise ValueError(message) from exc


def _stop_runner(bot_id: str, status: dict, *, timeout: float, owned: bool, graceful: bool = False) -> None:
    """Return only after the exact runner has exited. Leave ambiguous state intact."""
    process = _verified_runner(bot_id, status, owned=owned)
    if process is None:
        return
    current = get_bot_status(bot_id) or {}
    if any(current.get(key) != status.get(key) for key in ("pid", "run_id")):
        raise ValueError("The bot run changed. Refresh Bot Factory before stopping it.")
    if owned and not graceful and current.get("last_heartbeat") != status.get("last_heartbeat"):
        raise ValueError("The bot heartbeat recovered. Keeping its current run.")
    try:
        if graceful:
            try:
                if os.name == "nt":
                    import signal

                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
                process.wait(timeout=timeout)
                return
            except psutil.TimeoutExpired:
                pass
        process.kill()
        process.wait(timeout=timeout)
    except psutil.NoSuchProcess:
        return
    except (psutil.TimeoutExpired, psutil.AccessDenied, OSError) as exc:
        raise ValueError("The bot has not confirmed its exit. Check its process in Diagnostics and retry.") from exc


class BotManager:
    """Manages bot subprocess lifecycles."""

    _instance: BotManager | None = None
    _processes: dict[str, subprocess.Popen]

    def __init__(self):
        self._processes = {}
        # Bots whose previous run was still alive when recovery ran (the old
        # backend hadn't finished stopping them). Recovery skipped them; the
        # monitor restarts each one once that old run exits. bot_id -> old pid and run ID.
        self._awaiting_exit: dict[str, tuple[int, str | None]] = {}
        self._monitor_task: asyncio.Task | None = None

    @classmethod
    def get_instance(cls) -> BotManager:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def start_bot(self, bot_id: str) -> dict:
        """Spawn a bot subprocess with isolated credentials.

        Serialised per bot: two Start requests arriving together (a retried
        click after a slow first start, say) must not both pass the
        "already running" check and spawn two copies.
        """
        with bot_transition_lock(bot_id):
            return self._start_bot(bot_id)

    def _start_bot(self, bot_id: str) -> dict:
        bot = get_bot(bot_id)
        if not bot:
            raise ValueError(f"Bot {bot_id} not found")

        # Fail closed on a live-armed bot whose arming state has decayed since
        # go-live: the protective stop config and the per-bot notional ceiling
        # are both load-bearing for live opens.
        if str(bot.get("execution_mode") or "paper").strip().lower() == "live":
            from forven.bot_factory.live_exec import live_ceiling
            from forven.bot_factory.performance import finite_metric

            stop = finite_metric(bot.get("stop_loss_pct"))
            if not stop or not 0 < stop < 100:
                raise ValueError(
                    "Live bot needs stop_loss_pct above 0 and below 100. Review it in paper mode."
                )
            try:
                if not live_ceiling(bot_id):
                    raise ValueError(
                        "Live bot has no go-live notional ceiling recorded — re-arm via go-live."
                    )
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(
                    f"Cannot verify the live notional ceiling ({exc}) — refusing to start a live bot."
                )
            wallet_label = str(bot.get("live_wallet") or "").strip().lower()
            if wallet_label:
                try:
                    from forven.exchange import books

                    registered = wallet_label in books.named_wallets()
                except Exception as exc:
                    raise ValueError(
                        f"Cannot verify wallet '{wallet_label}' ({exc}) — refusing to start a live bot."
                    )
                if not registered:
                    raise ValueError(
                        f"Live bot routes to wallet '{wallet_label}' which is no longer "
                        "registered — re-arm via go-live (or restore the wallet)."
                    )

        # A model that can't be called here (provider disconnected, model
        # retired or not enabled) would fail on the first decision; refuse the
        # start with the fix instead.
        from forven.bot_factory.rules import needs_ai, validate_rule_params

        problem = validate_rule_params(bot.get("bot_type"), bot.get("rule_params"))
        if problem:
            raise ValueError(f"Can't start: {problem}")
        model_check = check_bot_model(bot.get("model")) if needs_ai(bot) else {"ok": True}
        if not model_check["ok"]:
            fix = (
                f" Pick another model in the editor, or use your default ({model_check['default_model']})."
                if model_check.get("default_model") else " Pick another model in the editor."
            )
            raise ValueError(f"Can't start: {model_check['reason']}{fix}")

        status = bot.get("runtime_status") or bot.get("status", "stopped")
        existing_pid = bot.get("pid")
        if existing_pid and _is_pid_alive(existing_pid):
            raise ValueError(f"Bot {bot_id} is already running")
        if status == "running":
            # LIFE-7: a hard crash can leave a stale 'running' label. If the
            # recorded PID is not actually alive, treat it as stopped and respawn
            # rather than blocking the operator from restarting from the UI.
            logger.warning(
                "Bot %s marked running but PID %s is dead — clearing stale status and respawning",
                bot_id, existing_pid,
            )
            set_bot_status(bot_id, "stopped")

        log_path = _bot_log_path(bot_id)
        _rotate_log_if_large(log_path)
        # Claim the bot for this run BEFORE spawning: any older process still
        # alive for it (a wedged copy the monitor couldn't kill, a stray from
        # a retried Start) sees it no longer owns the bot and stops itself.
        run_id = uuid4().hex[:8]
        set_bot_run_id(bot_id, run_id)
        argv = [
            sys.executable, "-m", "forven.bot_factory.runner",
            "--bot-id", bot_id,
            "--parent-pid", str(os.getpid()),
            "--run-id", run_id,
        ]

        try:
            env = _build_isolated_env(bot, issue_bot_token(bot_id, resolve_bot_provider(bot)))
            # Windows: run the bot at low integrity so it can't read the master key
            # or change Forven's code. Never blocks a start: if the sandbox is
            # unusable here, the bot starts as before (and the activity log says why).
            process = None
            sandboxed = False
            live_start = str(bot.get("execution_mode") or "paper").strip().lower() == "live"
            if live_start and not _bots_use_api():
                # This bot places and records its own live orders, so open the
                # database first.
                sync_database_lock(live_starting=True)
            sandbox = bot_sandbox_status()
            if sandbox is not None and sandbox.usable:
                try:
                    process = spawn_sandboxed(
                        argv, env=sandbox_env(env, FORVEN_HOME), cwd=_REPO_ROOT, log_path=log_path,
                    )
                    sandboxed = True
                except Exception as exc:
                    logger.warning("Sandboxed start failed for bot %s; starting unsandboxed: %s", bot_id, exc)
            if process is None:
                process = self._spawn_unsandboxed(argv, env, log_path)

        except Exception as exc:
            if (get_bot_status(bot_id) or {}).get("run_id") == run_id:
                set_bot_status(bot_id, "stopped", error_message="Could not start the worker. Check Bot Factory logs.")
                revoke_bot_token(bot_id)
            sync_database_lock()
            if isinstance(exc, OSError):
                # Local callers need the original OS failure (errno, filename).
                # The API boundary translates it before returning a public error.
                raise
            raise ValueError("The bot worker could not start. Check its log and process permissions, then retry.") from exc

        self._processes[bot_id] = process
        if (bot_daily_pause(bot.get("error_message"))
                and bot.get("llm_calls_reset_date") == datetime.now(timezone.utc).date().isoformat()):
            set_bot_status(bot_id, "paused", pid=process.pid, error_message=bot["error_message"])
        else:
            set_bot_status(bot_id, "running", pid=process.pid)
        log_activity(
            "info", "bot_factory",
            f"Bot '{bot.get('name', bot_id)}' started (PID {process.pid}, run {run_id})"
            + (" in the sandbox" if sandboxed else ""),
            {"bot_id": bot_id, "pid": process.pid, "sandboxed": sandboxed, "run_id": run_id},
        )
        sync_database_lock()

        return {"status": "started", "pid": process.pid, "run_id": run_id, "log_path": str(log_path)}

    @staticmethod
    def _spawn_unsandboxed(argv: list[str], env: dict[str, str], log_path: Path) -> subprocess.Popen:
        """Spawn the runner as a normal child process."""
        # H-R1: open the log file, hand it to Popen, then close OUR copy so the
        # FD doesn't leak if we repeatedly start/restart bots. The child keeps
        # its inherited copy. If Popen itself raises, we still close in `finally`.
        log_handle = log_path.open("a", encoding="utf-8")
        popen_kwargs = {
            "env": env,
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }

        if os.name == "nt":
            # CREATE_NO_WINDOW only — never combine with DETACHED_PROCESS:
            # Windows ignores CREATE_NO_WINDOW when DETACHED_PROCESS is set, so
            # the child runs console-less and the venv launcher's re-spawned
            # base interpreter allocates a fresh VISIBLE console (terminal
            # window pops up on every bot start). With CREATE_NO_WINDOW alone
            # the child owns a hidden console the grandchild inherits.
            creationflags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
            popen_kwargs["creationflags"] = creationflags
        else:
            popen_kwargs["start_new_session"] = True

        try:
            return subprocess.Popen(argv, **popen_kwargs)
        finally:
            try:
                log_handle.close()
            except Exception:
                pass

    def stop_bot(self, bot_id: str, timeout: float = 5.0) -> dict:
        """Stop only the recorded worker. Never flatten while a runner can still trade."""
        with bot_transition_lock(bot_id):
            return self._stop_bot(bot_id, timeout)

    def _stop_bot(self, bot_id: str, timeout: float) -> dict:
        self._awaiting_exit.pop(bot_id, None)
        status = get_bot_status(bot_id)
        if not status:
            raise ValueError("This bot no longer exists. Refresh Bot Factory.")
        _stop_runner(bot_id, status, timeout=timeout, owned=False)
        current = get_bot_status(bot_id) or {}
        if any(current.get(key) != status.get(key) for key in ("pid", "run_id")) and (
            current.get("pid") or current.get("run_id") or current.get("status") != "stopped"
        ):
            raise ValueError("The bot run changed. Refresh Bot Factory before stopping it.")
        self._processes.pop(bot_id, None)
        set_bot_status(bot_id, "stopped")
        revoke_bot_token(bot_id)

        bot = get_bot(bot_id)
        # LIVE-STOP-1: a stopped bot no longer manages its positions, so leaving
        # a REAL exchange position open (unmanaged) is unsafe and surprising.
        # Flatten the bot's live positions now — the subprocess is already dead,
        # so it can't race the reduce-only closes. Paper bots have no live rows,
        # so this is a no-op for them.
        flattened = self._flatten_live_positions_on_stop(bot, reason="bot_stopped")

        summary = f"Bot '{(bot or {}).get('name', bot_id)}' stopped"
        if flattened:
            closed = sum(1 for r in flattened if r.get("state") == "closed")
            pending = sum(1 for r in flattened if r.get("state") == "pending")
            parts = []
            if closed:
                parts.append(f"{closed} live position(s) closed")
            if pending:
                parts.append(f"{pending} close(s) pending exchange reconcile")
            if parts:
                summary += " — " + ", ".join(parts)
        log_activity(
            "info", "bot_factory", summary,
            {"bot_id": bot_id, "flattened": flattened},
        )
        sync_database_lock()
        return {"status": "stopped", "flattened": flattened}

    def _flatten_live_positions_on_stop(self, bot: dict | None, *, reason: str) -> list[dict]:
        """Reduce-only close every OPEN live position the bot holds. Best-effort:
        a single failed close never blocks the stop, and the resting exchange
        stop still protects a position whose close is pending reconcile."""
        if not bot or str(bot.get("execution_mode") or "paper").strip().lower() != "live":
            return []
        try:
            from forven.bot_factory.live_exec import flatten_live_positions

            results = flatten_live_positions(bot, reason=reason)
            if results:
                logger.warning(
                    "Bot %s stop flattened live positions: %s", bot.get("id"), results,
                )
            return results
        except Exception as exc:
            logger.error(
                "Bot %s stop: live-position flatten FAILED: %s", (bot or {}).get("id"), exc,
                exc_info=True,
            )
            return [{"state": "failed", "message": str(exc)}]

    def kill_all(self) -> dict:
        """Stop all running bots immediately."""
        running = get_running_bots(include_paused=True)
        stopped = failed_stops = closed = pending = failed = 0
        for bot_info in running:
            try:
                result = self.stop_bot(bot_info["bot_id"], timeout=5.0)
            except Exception as exc:
                failed_stops += 1
                logger.error("Failed to stop bot %s (%s)", bot_info["bot_id"], type(exc).__name__)
                continue
            stopped += 1
            for position in result.get("flattened") or []:
                state = position.get("state") if isinstance(position, dict) else None
                if state == "closed":
                    closed += 1
                elif state == "pending":
                    pending += 1
                else:
                    failed += 1
        outcomes = {
            "failed_stops": failed_stops, "closed_positions": closed,
            "pending_closes": pending, "failed_closes": failed,
        }
        log_activity(
            "warning", "bot_factory",
            f"Kill-all stopped {stopped} bots. {failed_stops} stops failed. "
            f"Live closes confirmed {closed}, pending {pending}, failed or unverified {failed}.",
            {"stopped_count": stopped, **outcomes},
        )
        return {"stopped": stopped, **outcomes}

    async def monitor_bots(self, *, stopping: Callable[[], bool] | None = None) -> None:
        """Background loop that checks heartbeats and marks stale bots as error."""
        from forven.bot_factory.alerts import BotAlertWatcher
        from forven.db import get_bot_trade_events_since, list_bots
        from forven.notifications import emit_notification

        alerts = BotAlertWatcher(
            list_bots=list_bots,
            trade_events=get_bot_trade_events_since,
            emit=emit_notification,
        )
        cycle = 0
        while True:
            if stopping is not None and stopping():
                # No broker endpoint is accepting pulses during a graceful
                # drain. Preserve owned runs for recovery, even if an HTTP
                # request takes longer than the heartbeat cutoff to finish.
                await asyncio.to_thread(self.shutdown_all)
                return
            try:
                self._respawn_exited_survivors()
            except Exception as e:
                logger.error("Bot respawn after restart failed: %s", e)
            try:
                cycle += 1
                running = get_running_bots()
                now = datetime.now(timezone.utc)

                for bot_info in running:
                    try:
                        self._check_runner(bot_info, now)
                    except ValueError as exc:
                        logger.warning("Leaving bot %s unchanged: %s", bot_info["bot_id"], exc)

                # PERSIST-2: periodically close orphaned bot trades (deleted or
                # never-recovered bots) so phantom OPEN paper rows don't linger
                # between restarts. Every ~10 min (20 × 30s).
                if cycle % 20 == 0:
                    self._reconcile_orphans()

            except Exception as e:
                logger.error("Bot monitor error: %s", e)

            # After the status checks above, so a bot just marked dead is
            # announced this cycle.
            try:
                alerts.poll()
            except Exception as e:
                logger.warning("Bot alerts failed: %s", e)

            await asyncio.sleep(_MONITOR_INTERVAL)

    def _check_runner(self, snapshot: dict, now: datetime) -> None:
        """Review stale or dead runners, leaving a replacement and its token untouched."""
        bot_id = snapshot["bot_id"]
        pid = snapshot.get("pid")
        if not pid:
            return
        dead = not _is_pid_alive(pid)
        if dead:
            reason = "Process died unexpectedly"
        else:
            stamp = parse_time(snapshot.get("last_heartbeat"))
            if not stamp or (age := (now - stamp).total_seconds()) <= _HEARTBEAT_STALE_SECONDS:
                return
            reason = f"Heartbeat stale ({int(age)}s)"
        with bot_transition_lock(bot_id):
            current = get_bot_status(bot_id) or {}
            if current.get("status") != "running" or any(
                current.get(key) != snapshot.get(key) for key in ("pid", "run_id", "last_heartbeat")
            ):
                return
            if dead:
                if _is_pid_alive(pid):
                    return
            else:
                _stop_runner(bot_id, current, timeout=3.0, owned=True)
            self._processes.pop(bot_id, None)
            set_bot_status(bot_id, "error", error_message=reason)
            revoke_bot_token(bot_id)
            log_activity(
                "error" if dead else "warning", "bot_factory",
                f"Bot '{snapshot.get('name', bot_id)}': {reason} (PID {pid})", {"bot_id": bot_id, "pid": pid},
            )

    def _respawn_exited_survivors(self) -> None:
        """Start bots whose pre-restart run outlived recovery and has now exited.

        On a restart the old backend may still be stopping its bots when the
        new one recovers them, so recovery sees a live PID and skips the bot;
        a moment later that old run exits and the bot sat stopped until someone
        pressed Start. A bot an operator stopped in the meantime is not in
        ``_awaiting_exit`` (``stop_bot`` drops it), and a paused bot stays paused.
        """
        for bot_id, (old_pid, run_id) in list(self._awaiting_exit.items()):
            if _is_pid_alive(old_pid):
                continue
            try:
                with bot_transition_lock(bot_id):
                    if self._awaiting_exit.pop(bot_id, None) != (old_pid, run_id) or bot_id in self._processes:
                        continue
                    status = get_bot_status(bot_id) or {}
                    if run_id and status.get("run_id") != run_id:
                        continue  # a manager stopped or replaced this exact run
                    if status.get("pid") not in (None, old_pid):
                        continue
                    daily = status.get("status") == "paused" and bot_daily_pause(status.get("error_message"))
                    if not daily and status.get("status") not in ("running", "error", "stopped"):
                        continue
                    self._restart_bot(bot_id, old_pid)
            except ValueError as exc:
                logger.warning("Bot %s recovery deferred: %s", bot_id, exc)

    def _restart_bot(self, bot_id: str, old_pid: int | None) -> bool:
        """Restart under the caller's lifecycle lock after confirming owner exit."""
        if old_pid and _is_pid_alive(old_pid):
            self._awaiting_exit[bot_id] = (old_pid, (get_bot_status(bot_id) or {}).get("run_id"))
            return False
        set_bot_status(bot_id, "stopped")
        try:
            self.start_bot(bot_id)
        except Exception as exc:
            logger.error("Failed to restart bot %s: %s", bot_id, exc)
            current = get_bot_status(bot_id) or {}
            if current.get("status") == "stopped" and not current.get("pid") and not current.get("run_id"):
                set_bot_status(bot_id, "error", error_message=f"Recovery failed: {exc}")
            return False
        log_activity(
            "info", "bot_factory", f"Bot '{(get_bot(bot_id) or {}).get('name', bot_id)}' recovered after restart",
            {"bot_id": bot_id, "old_pid": old_pid},
        )
        return True

    def _reconcile_orphans(self) -> None:
        """Close OPEN paper trades whose owning bot is neither tracked here nor
        alive on its recorded PID. Shared by the startup recovery and the
        periodic monitor sweep."""
        from forven.db import get_db, reconcile_orphaned_bot_trades

        try:
            with get_db() as conn:
                alive_rows = conn.execute(
                    "SELECT bot_id, pid FROM bot_status WHERE status IN ('running', 'paused') AND pid IS NOT NULL"
                ).fetchall()
            still_alive = {
                r["bot_id"] for r in alive_rows if r["pid"] and _is_pid_alive(r["pid"])
            }
            active_ids = set(self._processes.keys()) | still_alive
            orphans = reconcile_orphaned_bot_trades(active_bot_ids=active_ids)
            if orphans:
                logger.info(
                    "Periodic orphan reconcile: closed %d bot trade(s) for inactive bots",
                    len(orphans),
                )
        except Exception as e:
            logger.error("Periodic orphan reconcile failed: %s", e)

    def recover_bots(self) -> dict:
        """On startup, recover bots that should be running.

        Recovers daily-capped workers and bots marked 'running' or 'error'
        (heartbeat stale / process died), or that were stopped by
        shutdown_all during a clean restart. Uses a separate flag
        to track which bots were intentionally running.
        """
        from forven.db import get_db

        # Find all bots that were running or errored (not manually stopped)
        with get_db() as conn:
            rows = conn.execute(
                """SELECT s.bot_id, s.pid, s.status, s.run_id, s.error_message, c.name
                   FROM bot_status s
                   JOIN bot_configs c ON s.bot_id = c.id
                   WHERE s.status IN ('running', 'error')
                      OR (s.status = 'paused' AND s.run_id IS NOT NULL)
                      OR (s.status = 'stopped' AND s.started_at IS NOT NULL
                          AND s.pid IS NOT NULL)"""
            ).fetchall()
            candidates = [
                dict(r) for r in rows if r["status"] != "paused" or bot_daily_pause(r["error_message"])
            ]

        recovered = 0
        cleaned = 0

        for bot_info in candidates:
            bot_id = bot_info["bot_id"]
            pid = bot_info.get("pid")

            try:
                with bot_transition_lock(bot_id):
                    current = get_bot_status(bot_id) or {}
                    if any(current.get(key) != bot_info.get(key) for key in ("pid", "run_id", "status", "error_message")):
                        continue  # another worker or the operator already handled it
                    if pid and _is_pid_alive(pid):
                        self._awaiting_exit[bot_id] = (int(pid), current.get("run_id"))
                        continue
                    if self._restart_bot(bot_id, pid):
                        recovered += 1
                    else:
                        cleaned += 1
            except ValueError as exc:
                logger.warning("Bot %s recovery deferred: %s", bot_id, exc)

        # Close OPEN trades whose bot we did not bring back. After
        # recovery, `self._processes` has every bot we expect to be live.
        # Also include every still-alive pre-existing PID — those are bots
        # we didn't touch but that are still running the previous process.
        try:
            with get_db() as conn:
                alive_rows = conn.execute(
                    """SELECT bot_id, pid FROM bot_status
                        WHERE status IN ('running', 'paused') AND pid IS NOT NULL"""
                ).fetchall()
            still_alive = {
                r["bot_id"] for r in alive_rows
                if r["pid"] and _is_pid_alive(r["pid"])
            }
            # LIFE-5: also spare bots we ATTEMPTED to recover this startup (even
            # if respawn failed transiently) so a flaky start doesn't force-close
            # their positions. The periodic monitor reconcile catches any that
            # stay dead.
            attempted_ids = {c["bot_id"] for c in candidates}
            active_ids = set(self._processes.keys()) | still_alive | attempted_ids
            orphans = reconcile_orphaned_bot_trades(active_bot_ids=active_ids)
            if orphans:
                logger.info(
                    "Orphan reconcile on startup: closed %d trade(s) for bots not recovered",
                    len(orphans),
                )
                log_activity(
                    "warning", "bot_factory",
                    f"Orphan reconcile: closed {len(orphans)} bot trades at startup",
                    {"count": len(orphans)},
                )
        except Exception as e:
            logger.error("Orphan reconcile failed: %s", e)

        return {"recovered": recovered, "failed": cleaned}

    def shutdown_all(self) -> None:
        """Gracefully stop all bot processes during server shutdown.

        Kills processes but does NOT update DB status — so that
        recover_bots() on next startup sees them as needing restart.
        """
        for status in get_running_bots(include_paused=True):
            bot_id = status["bot_id"]
            try:
                with bot_transition_lock(bot_id):
                    _stop_runner(bot_id, status, timeout=3.0, owned=True, graceful=True)
                    self._processes.pop(bot_id, None)
            except ValueError as exc:
                logger.warning("Leaving bot %s unchanged during shutdown: %s", bot_id, exc)
