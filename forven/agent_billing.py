"""Profile-scoped accounting for agent model calls.

A reservation owns one provider attempt. Its ID is also the primary key of
agent_model_calls, so settling a late receipt cannot increment spend twice.
Positive IDs are agent tasks. Negative IDs are Brain queue items. Interactive chat uses 0.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4

from forven.agent_claims import require_claim
from forven.agent_context import BillingHold as BillingHold, BudgetNotReserved, ClaimLost, current_claim, current_tool, experiment_review_active
from forven.research_missions.planning_ledger import PROVIDER as PLANNING_PROVIDER


# Exact first-party, text-only Chat Completions routes. Reserve the *entire*
# context for input plus the enforced completion limit. A tokenizer estimate
# cannot bound message framing or server-injected tokens. No API-key pricing
# assumptions for OAuth, CLI, gateway variants or custom endpoints.
# https://developers.openai.com/api/docs/models/gpt-4o-mini
# https://developers.openai.com/api/docs/models/gpt-4o
# https://developers.openai.com/api/docs/models/gpt-4.1-mini
# https://developers.openai.com/api/docs/models/gpt-5.2
_INPUT_LIMITS = {"gpt-4o-mini": 128_000, "gpt-4o": 128_000, "gpt-4.1-mini": 1_047_576, "gpt-5.2": 400_000}
_MILLION = Decimal(1_000_000)
_text_agent: ContextVar[str | None] = ContextVar("text_agent", default=None)
_local_endpoint: ContextVar[str | None] = ContextVar("agent_lmstudio_endpoint", default=None)


def admitted_local_endpoint() -> str | None:
    """The LM Studio URL verified for this attempt, regardless of later profile edits."""
    return _local_endpoint.get()


@dataclass(frozen=True)
class Call:
    id: str
    task_id: int
    agent_id: str
    provider: str
    model_id: str
    requested_at: str
    max_cost_microusd: int | None
    capped: bool


def _bound(provider: str, model_id: str, token: str) -> int:
    from forven.agents.providers import LMStudioProvider, _AGENT_MAX_TOKENS
    from forven.codex_responses import is_openai_oauth_token
    from forven.cost_pricing import resolve_rate

    rate = resolve_rate(provider, model_id)
    if rate == (0.0, 0.0):
        if provider == "openrouter" and model_id.endswith(":free"):
            return 0
        if provider == "lmstudio":
            endpoint = urlsplit(admitted_local_endpoint() or LMStudioProvider._get_base_url())
            if endpoint.scheme in {"http", "https"} and endpoint.hostname in {"127.0.0.1", "::1", "localhost"}:
                return 0
    if provider == "openai" and model_id in _INPUT_LIMITS and rate and not is_openai_oauth_token(token):
        cost = Decimal(str(rate[0])) * _INPUT_LIMITS[model_id] + Decimal(str(rate[1])) * _AGENT_MAX_TOKENS
        if cost.is_finite() and cost > 0:
            return int(cost.to_integral_value(rounding=ROUND_CEILING))
    raise BillingHold(
        "The daily agent cap requires a bounded model route. This route lacks verified pricing or a "
        "maximum billable request. Select an eligible model in Agents setup."
    )


def verified_free(provider: str, model_id: str) -> bool:
    """Let known free routes proceed when a paid budget has been consumed."""
    if provider not in {"openrouter", "lmstudio"}:
        return False
    try:
        return _bound(provider, model_id, "") == 0
    except Exception:
        return False


def require_call_capacity(conn: sqlite3.Connection, now: datetime, cap: float, maximum: int) -> None:
    """Apply the same daily projection to all bounded agent calls under the writer lock."""
    from forven import billing_guard

    if maximum == 0:
        return
    if cap <= 0:
        if billing_guard.planning_hold(conn):
            raise BillingHold("Reconcile disputed planning usage before another paid call.")
        return
    usage = billing_guard._today(conn, now)
    if usage.unknown:
        raise BillingHold("Unverified agent spend. Reconcile outstanding usage before another paid call.")
    available = (Decimal(str(cap)) * _MILLION).to_integral_value(rounding=ROUND_FLOOR)
    # Strip binary addition noise before rounding up to a microdollar.
    charged = (Decimal(str(round(usage.total, 12))) * _MILLION).to_integral_value(rounding=ROUND_CEILING)
    if maximum + charged + usage.reserved > available:
        raise BudgetNotReserved(
            f"Daily agent budget cannot cover a maximum ${maximum / 1_000_000:.6f} request. "
            "Inspect pending calls and remaining capacity before resuming."
        )


def reserve_call(
    provider: str, model_id: str, *, task_id: int, agent_id: str, token: str, text_fallback: bool = False,
) -> Call | None:
    """Check current policy, outstanding calls and capacity in one writer transaction."""
    from forven import billing_guard
    from forven.agent_spend import utc_now
    from forven.db import get_db_immediate, kv_read_scope, preserve_legacy_charge, unresolved_agent_call
    from forven.research_missions.mission_receipts import MISSION_PROVIDERS

    if experiment_review_active(agent_id):
        raise BillingHold("Experiment reviews require a separate, authorized mission reservation.")
    if str(provider or "").strip().casefold() == PLANNING_PROVIDER:
        raise BillingHold("Planning recordings require their own authorized reservation.")
    if str(provider or "").strip().casefold() in MISSION_PROVIDERS:
        raise BillingHold("The offline comparison adapter requires an authorized mission.")

    try:
        with get_db_immediate() as conn, kv_read_scope(connection=conn):
            claim = current_claim.get()
            if claim:
                # A library reached by an agent may have no task argument, or
                # its own default identity. The active claim takes precedence.
                task_id, agent_id = claim.task_id, claim.agent_id
            if task_id:
                require_claim(conn, task_id, dispatch=True)
                preserve_legacy_charge(conn, task_id)
            if current_tool.get():
                from forven.agents.tool_registry import require_active_tool_grant

                require_active_tool_grant(conn)
            cap = billing_guard.get_daily_cost_cap()
            # Non-task library use can precede application/database setup.
            if not task_id and not cap and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_tasks'"
            ).fetchone():
                return None
            # A missing table is a storage error. kv_get also supports standalone
            # adapters where no database has been installed yet (handled above).
            conn.execute("SELECT 1 FROM kv LIMIT 0")
            now = utc_now()
            maximum = None
            if cap <= 0 and verified_free(provider, model_id):
                maximum = 0
            if cap > 0 or current_tool.get():
                maximum = _bound(provider, model_id, token)
                if text_fallback and maximum:
                    raise BillingHold("The daily agent cap blocks paid text calls without a usage receipt.")
            if maximum is not None:
                require_call_capacity(conn, now, cap, maximum)
            elif billing_guard.planning_hold(conn):
                raise BillingHold("Reconcile disputed planning usage before another paid call.")
            if task_id and unresolved_agent_call(conn, task_id):
                raise BillingHold("A previous model call still needs a receipt. Reconcile it before retrying.")
            call = Call(uuid4().hex, task_id, agent_id, provider, model_id, now.isoformat(), maximum, cap > 0)
            conn.execute(
                "INSERT INTO agent_call_reservations "
                "(id,task_id,agent_id,provider,model_id,requested_at,max_cost_microusd,capped,state,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,'pending',?)",
                (call.id, task_id, agent_id, provider, model_id, call.requested_at, maximum,
                 int(call.capped), call.requested_at),
            )
            return call
    except (BillingHold, ClaimLost):
        raise
    except Exception as exc:
        raise BillingHold("Agent budget unavailable. Check settings and the usage ledger before retrying.") from exc


def _update(conn: sqlite3.Connection, call: Call, state: str, reason: str | None) -> None:
    from forven.agent_spend import utc_now

    conn.execute(
        "UPDATE agent_call_reservations SET state=?,reason=?,updated_at=? "
        "WHERE id=? AND state IN ('pending','held','unverified')",
        (state, reason, utc_now().isoformat(), call.id),
    )


def _failed_call(call: Call, exc: BaseException) -> None:
    """Only explicit rejection or failure before contact can release capacity."""
    import httpx

    from forven.db import get_db_immediate
    from forven.model_selection import UnconfiguredRouteError

    rejected = isinstance(exc, (UnconfiguredRouteError, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) or (
        isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {400, 401, 403, 404, 413, 422, 429}
    )
    if call.max_cost_microusd == 0:
        state, reason = "released", "free_route"
    elif rejected:
        state, reason = "released", "request_not_accepted"
    elif call.max_cost_microusd:
        state, reason = "held", "response_interrupted"
    else:
        state, reason = "unverified", "response_interrupted"
    try:
        with get_db_immediate() as conn:
            _update(conn, call, state, reason)
    except Exception as error:
        # The pre-dispatch row still reserves the maximum after a process failure.
        raise BillingHold(f"Could not reconcile model call {call.id}. Inspect the usage ledger.") from error
    if state == "held" and isinstance(exc, Exception):
        raise BillingHold(f"Model call {call.id} may have been billed. Reconcile its receipt before retrying.") from exc


@contextmanager
def provider_attempt(
    provider: str, model_id: str, *, task_id: int, agent_id: str, token: str, text_fallback: bool = False,
) -> Iterator[Call | None]:
    """Reserve immediately before dispatch and retain ambiguous transport failures."""
    from forven.agents.providers import LMStudioProvider

    endpoint = _local_endpoint.set(LMStudioProvider._get_base_url() if provider == "lmstudio" else None)
    call = None
    try:
        call = reserve_call(
            provider, model_id, task_id=task_id, agent_id=agent_id, token=token, text_fallback=text_fallback,
        )
        yield call
    except BudgetNotReserved as exc:
        if call is not None:
            # Only reserve_call can attest that this attempt never started.
            raise BillingHold("Review the dispatched model request before retrying.") from exc
        raise
    except BillingHold:
        raise
    except BaseException as exc:
        if call is not None:
            _failed_call(call, exc)
        raise
    finally:
        _local_endpoint.reset(endpoint)


def _tokens(usage: dict, name: str, alias: str) -> int | None:
    raw = usage.get(name, usage.get(alias))
    if type(raw) is not int or raw < 0:
        return None
    if alias in usage and (type(usage[alias]) is not int or usage[alias] != raw):
        return None
    return raw


def _cost(
    provider: str, model_id: str, incoming: int, outgoing: int,
) -> tuple[float | None, float]:
    from forven.agent_spend import _unpriced_rate
    from forven.cost_pricing import estimate_cost_usd, has_pricing, resolve_rate

    if not has_pricing(provider, model_id):
        buy, sell = _unpriced_rate(provider, model_id)
        return None, (incoming * buy + outgoing * sell) / 1_000_000
    rate = resolve_rate(provider, model_id)
    if rate is not None:
        # Round *up* at micro-dollar precision. A small paid request cannot turn
        # into a verified free receipt through nearest-cent or float rounding.
        micros = Decimal(str(rate[0])) * incoming + Decimal(str(rate[1])) * outgoing
        amount = float(micros.to_integral_value(rounding=ROUND_CEILING) / _MILLION)
    else:
        amount = estimate_cost_usd(provider, model_id, {"input_tokens": incoming, "output_tokens": outgoing})
    return amount, amount


def _journal_call(conn: sqlite3.Connection, call_id: str) -> tuple[Call, str]:
    row = conn.execute("SELECT * FROM agent_call_reservations WHERE id=?", (call_id,)).fetchone()
    if not row:
        raise BillingHold("Unknown model call. Check the profile and call ID.")
    return Call(
        row["id"], row["task_id"], row["agent_id"], row["provider"], row["model_id"],
        row["requested_at"], row["max_cost_microusd"], bool(row["capped"]),
    ), row["state"]


def write_call_receipt(
    conn: sqlite3.Connection, call: Call, incoming: int, outgoing: int, cost: float | None, estimate: float,
) -> None:
    """Commit a unique model-call receipt and its daily projection together."""
    conn.execute(
        "INSERT INTO agent_model_calls "
        "(id, task_id, agent_id, provider, model_id, input_tokens, output_tokens, cost_usd, estimated_cost_usd, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (call.id, call.task_id, call.agent_id, call.provider, call.model_id, incoming, outgoing,
         cost, estimate, call.requested_at),
    )
    conn.execute(
        "INSERT INTO agent_spend_daily(day,agent_id,tasks,cost_usd,input_tokens,output_tokens) "
        "VALUES (?,?,0,?,?,?) ON CONFLICT(day,agent_id) DO UPDATE SET "
        "cost_usd=cost_usd+excluded.cost_usd,input_tokens=input_tokens+excluded.input_tokens,"
        "output_tokens=output_tokens+excluded.output_tokens,updated_at=excluded.updated_at",
        (call.requested_at[:10], call.agent_id, cost or 0.0, incoming, outgoing),
    )


def settle_call(call_id: str, usage: dict) -> None:
    """Apply a response (including a late receipt) exactly once to its original UTC day."""
    from forven.db import get_db_immediate
    from forven.agent_spend import utc_now
    from forven.research_missions.mission_receipts import MISSION_PROVIDERS, settle

    with get_db_immediate() as conn:
        call, status = _journal_call(conn, call_id)
        if call.provider == PLANNING_PROVIDER:
            from forven.research_missions import planning_ledger
            from forven.research_missions.models import MissionError

            try:
                # Planning records use absolute UTC even while the simulation clock is paused.
                result = planning_ledger.settle(
                    conn, call_id, usage, datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                    lambda incoming, outgoing, cost: write_call_receipt(conn, call, incoming, outgoing, cost, cost),
                )
            except MissionError as exc:
                raise BillingHold(str(exc)) from exc
            hold = ""
            if result != "settled" or planning_ledger.disputed(conn, call_id):
                hold = "Reconcile the planning receipt before another paid call."
        elif call.provider in MISSION_PROVIDERS:
            from forven import config, db
            from forven.research_missions import availability

            hold = settle(
                conn, call.id, usage, utc_now().isoformat(),
                lambda incoming, outgoing, cost: write_call_receipt(conn, call, incoming, outgoing, cost, cost),
                lambda: availability.shadow_enabled(config, db),
            )
        else:
            hold = _settle_model_call(conn, call, status, usage)
    if hold:
        raise BillingHold(hold)


def _settle_model_call(conn: sqlite3.Connection, call: Call, status: str, usage: dict) -> str:
    from forven.cost_pricing import resolve_rate
    from forven.agents.providers import _AGENT_MAX_TOKENS

    incoming = _tokens(usage, "input_tokens", "prompt_tokens")
    outgoing = _tokens(usage, "output_tokens", "completion_tokens")
    conflicting = (
        (incoming is None and "input_tokens" in usage and "prompt_tokens" in usage)
        or (outgoing is None and "output_tokens" in usage and "completion_tokens" in usage)
    )
    if incoming is not None and outgoing is not None and "total_tokens" in usage:
        total = usage["total_tokens"]
        if type(total) is not int or total != incoming + outgoing:
            conflicting = True
            incoming = outgoing = None
    hold = ""
    call_id = call.id
    if status == "released":
        # A stale worker may still return actual token counts after a
        # verified zero-cost interruption. Never reopen a rejected call.
        if call.max_cost_microusd != 0 or not conn.execute(
            "UPDATE agent_call_reservations SET state='pending' WHERE id=? AND reason='interrupted_free_route'",
            (call_id,),
        ).rowcount:
            raise BillingHold(f"Model call {call.id} was rejected. Review the conflicting receipt.")
    remote_local = call.provider == "lmstudio" and call.max_cost_microusd is None
    free = not remote_local and resolve_rate(call.provider, call.model_id) == (0.0, 0.0)
    if free:
        incoming, outgoing = incoming or 0, outgoing or 0
    if status in {"settled", "overrun"}:
        existing = conn.execute(
            "SELECT input_tokens,output_tokens FROM agent_model_calls WHERE id=?", (call_id,),
        ).fetchone()
        if not existing or (incoming, outgoing) != tuple(existing):
            raise BillingHold(f"Usage differs for model call {call.id}. Reconcile receipts.")
        if status == "overrun":
            raise BillingHold(f"Model call {call.id} exceeded its reservation.")
        return ""
    if not free and (not incoming or outgoing is None):
        reason = "conflicting_usage" if conflicting else "missing_usage"
        # A paid tool request always has a verified bound, including
        # profiles without a daily cap. It still needs a real receipt.
        bounded = call.max_cost_microusd is not None
        _update(conn, call, "held" if bounded else "unverified", reason)
        if bounded:
            description = "has conflicting usage" if conflicting else "lacks complete usage"
            hold = f"Model call {call.id} {description}. Reconcile its receipt before retrying."
    else:
        incoming = incoming or 0
        outgoing = outgoing or 0
        cost, estimate = (None, 0.0) if remote_local else _cost(call.provider, call.model_id, incoming, outgoing)
        overrun = call.max_cost_microusd is not None and (
            cost is None or Decimal(str(cost)) * _MILLION > call.max_cost_microusd
            or (not free and (incoming > _INPUT_LIMITS.get(call.model_id, 0) or outgoing > _AGENT_MAX_TOKENS))
        )
        write_call_receipt(conn, call, incoming, outgoing, cost, estimate)
        if overrun:
            _update(conn, call, "overrun", "provider_exceeded_maximum")
            hold = f"Model call {call.id} exceeded its reservation. Review provider billing."
        else:
            _update(conn, call, "settled", None)
    return hold


def settle_response(call: Call | None, usage: dict | None) -> None:
    """Record before tool dispatch. A write failure must never trigger provider fallback."""
    if call is None:
        return
    try:
        settle_call(call.id, usage or {})
    except BillingHold:
        raise
    except Exception as exc:
        raise BillingHold(f"Unable to settle model call {call.id}. Check its receipt before retrying.") from exc


async def tool_text(
    provider: str, model: str, messages: list[dict], system: str | None, *,
    max_tokens: int, temperature: float, response_schema: dict | None, response_schema_name: str,
) -> str:
    """A model call inside an agent tool is a separate, bounded, receipted attempt."""
    from forven.agents.context import _current_agent_id_var
    from forven.agents.providers import _AGENT_MAX_TOKENS, get_provider
    from forven.agents.tool_registry import require_active_tool_grant
    from forven.auth.store import get_token
    from forven.db import get_db
    from forven.model_selection import assert_callable
    from forven.providers.frontier import chat_generation_params

    assert_callable(provider, model, slot=f"agent-tool:{current_tool.get()}")
    token = get_token(provider)
    agent_id = _current_agent_id_var.get() or "brain"
    with provider_attempt(provider, model, task_id=0, agent_id=agent_id, token=token) as call:
        # Use the same receipt-bearing, output-bounded adapter as a worker
        # turn, with no further tools and no transparent transport retries.
        adapter = get_provider(provider)
        adapter.text_options = chat_generation_params(provider, model, min(max_tokens, _AGENT_MAX_TOKENS), temperature)
        if response_schema:
            adapter.text_options["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": response_schema_name, "strict": True, "schema": response_schema},
            }
        response = await adapter.call(model, messages, system or "", [], token)
        settle_response(call, response.usage)
    with get_db() as conn:
        require_active_tool_grant(conn)
    return response.text


@contextmanager
def _text_request(provider: str, model: str, agent_id: str, request: dict) -> Iterator[None]:
    """Pin a capped request to its selected free route before alias normalization."""
    from forven.billing_guard import get_daily_cost_cap

    if experiment_review_active(agent_id):
        raise BillingHold("Experiment reviewers cannot use general text or chat requests.")

    try:
        capped = get_daily_cost_cap() > 0
    except Exception as exc:
        raise BillingHold("Agent budget unavailable. Check settings before retrying.") from exc
    if capped and not current_tool.get() and _bound(provider, model, ""):
        raise BillingHold("The daily agent cap blocks paid text calls without a usage receipt.")
    if capped or (request.get("fallback") is False and request.get("route") is None and verified_free(provider, model)):
        # fallback=False alone still normalizes glm-4.7 onto a hosted provider.
        request["fallback"] = False
        request["route"] = [(provider, model)]
    token = _text_agent.set(agent_id)
    try:
        yield
    finally:
        _text_agent.reset(token)


@contextmanager
def text_attempt(provider: str, model: str) -> Iterator[None]:
    """Charge each actual agent text dispatch, including fallback and truncation retries."""
    claim = current_claim.get()
    agent_id = claim.agent_id if claim else _text_agent.get()
    if experiment_review_active(agent_id):
        raise BillingHold("Experiment reviewers cannot use general text or chat requests.")
    if agent_id is None:
        yield
        return
    with provider_attempt(provider, model, agent_id=agent_id, task_id=0, token="", text_fallback=True) as call:
        yield
        settle_response(call, None)


async def agent_text(provider: str, model: str, *, agent_id: str = "brain", **request: object) -> str:
    from forven.ai import call_ai

    with _text_request(provider, model, agent_id, request):
        return await call_ai(provider=provider, model=model, **request)


def agent_text_sync(provider: str, model: str, *, agent_id: str, **request: object) -> str:
    from forven.ai import call_ai_sync

    with _text_request(provider, model, agent_id, request):
        return call_ai_sync(provider=provider, model=model, **request)
