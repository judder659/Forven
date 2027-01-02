"""Declarative tool registry — single source of truth for agent tools.

Tools self-register via the ``@register_tool`` decorator placed on their
handler functions.  The registry replaces the manual elif dispatch chain
and the separate static definition lists that previously lived in
``tool_definitions.py``.

Usage::

    from forven.agents.tool_registry import register_tool

    @register_tool(
        name="my_tool",
        description="Does a thing.",
        input_schema={"type": "object", "properties": {...}, "required": [...]},
        permissions={"brain"},      # default {"*"} = all agents
        is_async=True,              # default False
        run_in_thread=True,         # default True (ignored when is_async=True)
    )
    def _tool_my_tool(param_a: str, param_b: int = 5) -> str:
        ...

Handler signatures are auto-adapted: the registry inspects parameter names
and extracts matching keys from the AI's ``tool_input`` dict, so handlers
keep clean, typed signatures.
"""

import asyncio
import gzip
import inspect
import logging
import sqlite3
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Callable

from forven.agent_billing import BillingHold
from forven.agent_claims import ClaimLost, current_claim, current_tool, require_claim
from forven.agent_context import BudgetNotReserved, ToolDeferred, experiment_review_active
from forven.agents.context import (
    _current_agent_id_var,
    _current_task_display_id_var,
    _current_tools_context_var,
)
from forven.agents.execution_state import IncompleteTask, current_execution
from forven.db import agent_task_is_mission, get_db
from forven.redact import redact
from forven.research_missions import guidance
from forven.roster import REVIEW_TASK_TYPE, is_experiment_review

# ---------------------------------------------------------------------------
# Tool output discipline (Hermes-inspired Phase 0)
# ---------------------------------------------------------------------------
# Caps applied AFTER redaction, BEFORE the agent sees the output. The full
# (post-redaction) output is gzip-persisted to tool_truncations for "expand
# from DB" UI. Per-tool overrides are read from ToolDef.output_caps when set.
DEFAULT_MAX_BYTES = 50 * 1024  # 50 KB
DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_CHARS_PER_LINE = 2000
TRUNCATION_LINE_MARKER = "…[truncated]"

log = logging.getLogger("forven.agents.tool_registry")

# ---------------------------------------------------------------------------
# Registry data structures
# ---------------------------------------------------------------------------

@dataclass
class ToolDef:
    """A registered tool: metadata + async dispatcher."""

    name: str
    description: str
    input_schema: dict
    handler: Callable[..., Any]  # adapted async (dict) -> str
    permissions: frozenset[str] = field(default_factory=lambda: frozenset({"*"}))
    # Phase 5 / P5-T05: tool category for per-context override matching.
    # Defaults to 'general'. MCP tools registered via mcp_router set
    # category='mcp'; research / exchange / destructive tools set their own.
    category: str = "general"


_REGISTRY: dict[str, ToolDef] = {}

# Phase 5 / P5-T05: per-context default-OFF rules. Most tool calls in any
# context are allowed by default; the rules below carve out contexts where
# a category should be denied unless an explicit override re-enables it.
_CONTEXT_DEFAULT_DENY: dict[str, frozenset[str]] = {
    # Scheduled brain cycles should not be running open-ended research
    # without explicit operator approval — research tools may have their own
    # rate limits and side effects. Catastrophic tools (factory_reset) have no
    # legitimate autonomous use: a prompt-injected string in any agent output
    # the brain reads must never be able to wipe the pipeline DB.
    "scheduled": frozenset({"research", "catastrophic", "codegen"}),
    # Recovery context (post-failure retry) should not run destructive tools
    # like archive/delete.
    "recovery": frozenset({"destructive", "catastrophic", "codegen"}),
    # Research context: ingests the most untrusted content; never catastrophic,
    # and never arbitrary code execution (audit 2026-06-22, H4) — a prompt-injected
    # research page must not be able to reach run_code / raw-code writes.
    "research": frozenset({"catastrophic", "codegen"}),
    # Code-authoring autonomous tasks (develop_candidate) legitimately need codegen
    # (register_strategy) AND research (read the operator-seeded hypothesis
    # artifact), so a full default-deny would break strategy authoring. But a
    # prompt-injected develop task must never reach a catastrophic primitive
    # (factory_reset wipes the pipeline DB), so deny that. The real containment for
    # the inject→register→execute chain is the AST guard (P1.2) + out-of-process
    # execution (Phase 2, see the 2026-06 security-hardening plan). (audit P1.1)
    "develop": frozenset({"catastrophic"}),
}

CONFIGURABLE_CONTEXTS = ("scheduled", "interactive", "recovery", "research", "develop")
VALID_CONTEXTS = (*CONFIGURABLE_CONTEXTS, REVIEW_TASK_TYPE)
_REVIEW_DENIAL = "Permission denied: experiment reviews use only the supplied evidence packet."

# Canonical role tokens come from the roster (execution-trader retired
# 2026-06-30 — deliberately absent so no agent can be granted its tools).
from forven.roster import CANONICAL_AGENT_ROLES as _CANONICAL_AGENT_ROLES


def _role_tokens_from_text(value: object) -> set[str]:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return set()

    direct = normalized.replace(" ", "-")
    tokens: set[str] = set()
    if direct in _CANONICAL_AGENT_ROLES:
        tokens.add(direct)

    alias_checks = {
        "brain": ("brain", "orchestrator"),
        "full-stack-engineer": ("full stack engineer", "full-stack-engineer"),
        "quant-researcher": ("quant researcher", "quant-researcher"),
        "risk-manager": ("risk manager", "risk-manager"),
        "simulation-agent": ("simulation agent", "simulation-agent"),
        "strategy-developer": ("strategy developer", "strategy-developer"),
    }
    for canonical_role, phrases in alias_checks.items():
        if any(phrase in normalized for phrase in phrases):
            tokens.add(canonical_role)

    semantic_checks = {
        "strategy-developer": (
            "generate market hypotheses",
            "hypothesis-to-strategy",
            "testable strategy container logic",
        ),
        "quant-researcher": (
            "market structure",
            "benchmark external ideas",
            "data-gap discovery",
        ),
    }
    for canonical_role, phrases in semantic_checks.items():
        if any(phrase in normalized for phrase in phrases):
            tokens.add(canonical_role)

    return tokens


def _permission_subjects(
    agent_id: str | None, *, connection: sqlite3.Connection | None = None,
) -> frozenset[str | None]:
    if experiment_review_active(agent_id):
        return frozenset()
    subjects: set[str | None] = {agent_id}
    normalized_agent_id = str(agent_id or "").strip()
    if not normalized_agent_id:
        subjects.add(None)
        return frozenset(subjects)
    # A core agent's id is its role. The operator can rename an agent and its
    # role text changes with the shipped defaults, so neither may decide which
    # tools a core agent keeps (a renamed "Strat Dev" lost register_strategy).
    if normalized_agent_id in _CANONICAL_AGENT_ROLES:
        subjects.add(f"role:{normalized_agent_id}")
    try:
        with nullcontext(connection) if connection is not None else get_db() as conn:
            row = conn.execute("SELECT name, role FROM agents WHERE id = ?", (normalized_agent_id,)).fetchone()
    except Exception:
        if connection is not None:
            raise
        row = None
    if row:
        for token in _role_tokens_from_text(row["name"]):
            subjects.add(f"role:{token}")
        for token in _role_tokens_from_text(row["role"]):
            subjects.add(f"role:{token}")
    # Phase 4 / P4-T05: MCP server grants — explicit per-agent only.
    # The `*` wildcard is never added here; ``mcp:<server>`` subjects must
    # be granted by row in ``agent_mcp_grants``.
    try:
        with nullcontext(connection) if connection is not None else get_db() as conn:
            grants = conn.execute(
                "SELECT server_name FROM agent_mcp_grants WHERE agent_id = ?",
                (normalized_agent_id,),
            ).fetchall()
            for grant in grants:
                server = str(grant["server_name"] or "").strip()
                if server:
                    subjects.add(f"mcp:{server}")
    except Exception:
        if connection is not None:
            raise
    return frozenset(subjects)


# ---------------------------------------------------------------------------
# Decorator
# ---------------------------------------------------------------------------

def register_tool(
    name: str,
    description: str,
    input_schema: dict,
    *,
    permissions: set[str] | None = None,
    is_async: bool = False,
    run_in_thread: bool = True,
    category: str = "general",
) -> Callable:
    """Decorator that registers a tool handler in the global registry.

    Preserve the original signature and calling convention for internal use.
    Even an internal call under the scoped reviewer cannot invoke a tool.

    ``category`` (Phase 5 / P5-T05) drives per-context filtering. Common
    values: ``general`` (default), ``research``, ``exchange``, ``destructive``,
    ``mcp``. Per-context overrides reference category via ``category:<name>``.
    """
    perms = frozenset(permissions) if permissions else frozenset({"*"})

    def decorator(fn: Callable) -> Callable:
        if inspect.iscoroutinefunction(fn):
            @wraps(fn)
            async def guarded(*args: Any, **kwargs: Any) -> Any:
                if experiment_review_active():
                    return _REVIEW_DENIAL
                return await fn(*args, **kwargs)
        else:
            @wraps(fn)
            def guarded(*args: Any, **kwargs: Any) -> Any:
                if experiment_review_active():
                    return _REVIEW_DENIAL
                return fn(*args, **kwargs)

        adapter = _build_adapter(guarded, is_async=is_async, run_in_thread=run_in_thread)

        _REGISTRY[name] = ToolDef(
            name=name,
            description=description,
            input_schema=input_schema,
            handler=adapter,
            permissions=perms,
            category=str(category or "general"),
        )
        return guarded

    return decorator


# ---------------------------------------------------------------------------
# Adapter builder (maps dict → function args automatically)
# ---------------------------------------------------------------------------

def _build_adapter(
    fn: Callable,
    *,
    is_async: bool,
    run_in_thread: bool,
) -> Callable[[dict], Any]:
    """Return an ``async def adapter(params: dict) -> str`` that calls *fn*."""
    sig = inspect.signature(fn)
    params_list = list(sig.parameters.values())

    # Detect signature shape
    takes_single_dict = (
        len(params_list) == 1
        and params_list[0].name in ("params", "payload", "tool_input", "tool_payload")
    )
    takes_no_args = len(params_list) == 0

    # Choose the right calling convention + threading wrapper
    if is_async:
        if takes_single_dict:
            async def _a(p: dict) -> str:
                return await fn(p)
        elif takes_no_args:
            async def _a(p: dict) -> str:
                return await fn()
        else:
            async def _a(p: dict) -> str:
                return await fn(**_extract_kwargs(sig, p))
    elif run_in_thread:
        def dispatch(*args: Any, **kwargs: Any) -> str:
            # The thread pool may have queued this call before a cancellation
            # or grant change. Check again where the handler actually starts.
            if current_claim.get():
                with get_db() as conn:
                    require_active_tool_grant(conn)
            return fn(*args, **kwargs)

        if takes_single_dict:
            async def _a(p: dict) -> str:
                return await asyncio.to_thread(dispatch, p)
        elif takes_no_args:
            async def _a(p: dict) -> str:
                return await asyncio.to_thread(dispatch)
        else:
            async def _a(p: dict) -> str:
                kw = _extract_kwargs(sig, p)
                return await asyncio.to_thread(dispatch, **kw)
    else:
        # Sync handler called in-loop (no thread). Rare — only if explicitly
        # marked ``run_in_thread=False, is_async=False``.
        if takes_single_dict:
            async def _a(p: dict) -> str:
                return fn(p)
        elif takes_no_args:
            async def _a(p: dict) -> str:
                return fn()
        else:
            async def _a(p: dict) -> str:
                return fn(**_extract_kwargs(sig, p))

    return _a


def _extract_kwargs(sig: inspect.Signature, params: dict) -> dict:
    """Extract keyword arguments from *params* based on *sig*."""
    kwargs: dict[str, Any] = {}
    for pname, param in sig.parameters.items():
        if pname in params:
            kwargs[pname] = params[pname]
        # else: use the function's default (or let TypeError bubble if required)
    return kwargs


# ---------------------------------------------------------------------------
# Public query / dispatch API
# ---------------------------------------------------------------------------

def _load_toolset_overrides(
    agent_id: str | None, context: str, *, connection: sqlite3.Connection | None = None,
) -> dict[str, bool]:
    """Return ``{rule_key: enabled}`` map for (agent_id, context).

    Rule keys can be exact tool names, ``mcp:<server>``, or ``category:<cat>``.
    """
    if not agent_id or experiment_review_active(agent_id, context):
        return {}
    out: dict[str, bool] = {}
    try:
        with nullcontext(connection) if connection is not None else get_db() as conn:
            rows = conn.execute(
                "SELECT tool_name, enabled FROM agent_toolset_overrides "
                "WHERE agent_id = ? AND context = ?",
                (str(agent_id), str(context)),
            ).fetchall()
        for row in rows:
            key = str(row["tool_name"] or "").strip()
            if key:
                out[key] = bool(int(row["enabled"]))
    except Exception:
        if connection is not None:
            raise
        return {}
    return out


def _mcp_server_of(tool: ToolDef) -> str | None:
    """The MCP server that registered *tool*, or None if it isn't stamped.

    ``mcp_client.register_server_tools`` puts ``mcp:<server>`` in every MCP
    ToolDef's ``permissions`` (that entry is also how per-agent grants are
    checked), so the server is recorded EXACTLY rather than having to be guessed
    back out of the tool name.
    """
    for perm in tool.permissions or frozenset():
        if not isinstance(perm, str) or not perm.startswith("mcp:"):
            continue
        server = perm[len("mcp:"):].strip()
        if server and server != "*":
            return server
    return None


def _mcp_server_override_key(tool: ToolDef, overrides: dict[str, bool]) -> str | None:
    """Return the ``mcp:<server>`` rule key that governs *tool*, or None.

    AI-05 (audit 2026-07-25): MCP tools are registered as ``mcp_<server>_<tool>``
    (``mcp_client._mcp_tool_name``) but this resolver used to recover the server
    by splitting the name on ``__`` — a separator the registrar never emits. The
    split therefore yielded the WHOLE ``<server>_<tool>`` string, no
    ``mcp:<server>`` rule ever matched, and an operator's per-server disable was
    silently inert (only the ``mcp:*`` wildcard ever fired).

    The first fix for that prefix-matched the rule keys against the tool NAME,
    which is fail-OPEN: ``mcp_<server>_<tool>`` is genuinely ambiguous (server
    names may contain underscores), so with ``{'mcp:*': False, 'mcp:jira': True}``
    the tool ``mcp_jira_prod_create_issue`` — server ``jira_prod`` — matched the
    ``jira`` rule and re-enabled a DIFFERENT server's whole tool surface. Read the
    server off the ToolDef instead: it is recorded, not inferable.

    ToolDefs that carry no ``mcp:<server>`` stamp (hand-built ones; nothing in
    the app registers MCP tools any other way) fall back to a prefix scan that
    honours DENY rules only. Ambiguity there can no longer grant access — at
    worst an operator's disable is applied to a neighbouring server, and an
    enable falls through to ``mcp:*`` / category / the context default.
    """
    server = _mcp_server_of(tool)
    if server is not None:
        key = f"mcp:{server}"
        return key if key in overrides else None

    for candidate in sorted(overrides, key=len, reverse=True):
        if not candidate.startswith("mcp:") or overrides[candidate]:
            continue
        candidate_server = candidate[len("mcp:"):]
        if not candidate_server or candidate_server == "*":
            continue
        if tool.name.startswith(f"mcp_{candidate_server}_"):
            return candidate
    return None


def _resolve_tool_enabled(
    tool: ToolDef,
    overrides: dict[str, bool],
    context: str,
) -> bool:
    """Override-resolution order: exact name > mcp:<server> > category:<cat> > default."""
    if tool.name == guidance.TOOL and not guidance.enabled(context):
        return False
    if is_experiment_review(None, context):
        return False
    if tool.name in overrides:
        return overrides[tool.name]

    if tool.name.startswith("mcp_"):
        # Allow either ``mcp:<server>`` or ``mcp:*`` rules (AI-05).
        server_key = _mcp_server_override_key(tool, overrides)
        if server_key is not None:
            return overrides[server_key]
        if "mcp:*" in overrides:
            return overrides["mcp:*"]

    cat_key = f"category:{tool.category}"
    if cat_key in overrides:
        return overrides[cat_key]

    # Default: deny if context's default-deny set lists this category.
    deny_set = _CONTEXT_DEFAULT_DENY.get(context, frozenset())
    if tool.category in deny_set:
        return False
    return True


def get_tools_for_agent(
    agent_id: str | None,
    context: str | None = None,
) -> list[dict]:
    """Return Anthropic-format tool definitions available to *agent_id*.

    Phase 5 / P5-T05: ``context`` filters via ``agent_toolset_overrides``
    when one of ``scheduled|interactive|recovery|research``. ``None`` (default)
    keeps the legacy permission-only behavior.
    """
    if experiment_review_active(agent_id, context):
        return []
    scoped_names = None
    if ref := _current_task_display_id_var.get():
        from forven.strategy_creation import challenge_tools

        with get_db() as conn:
            scoped_names = challenge_tools(conn, ref)
    result: list[dict] = []
    subjects = _permission_subjects(agent_id)
    overrides: dict[str, bool] = {}
    use_context = context in VALID_CONTEXTS
    if use_context:
        overrides = _load_toolset_overrides(agent_id, context or "")
    for tool in _REGISTRY.values():
        if scoped_names is not None and tool.name not in scoped_names:
            continue
        if "*" not in tool.permissions and not any(
            subject in tool.permissions for subject in subjects
        ):
            continue
        if (use_context or tool.name == guidance.TOOL) and not _resolve_tool_enabled(tool, overrides, context or ""):
            continue
        result.append({
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema,
        })
    return result


def filter_tools_for_context(
    tools: list[dict],
    agent_id: str | None,
    context: str | None,
) -> list[dict]:
    """Drop tools whose category is denied in *context* (Phase 5 / P5-T05).

    Operates on an existing list of Anthropic-format tool dicts (``{name,
    description, input_schema}``) — used by callers that build a static tool
    union (e.g. the Brain executor) rather than going through
    ``get_tools_for_agent``. Applies the same override-resolution as
    ``_resolve_tool_enabled`` (exact > mcp > category > context default-deny).

    No-op when *context* is None or not one of ``VALID_CONTEXTS``. Tool names
    not present in the registry are kept (fail open on unknown names).
    """
    if experiment_review_active(agent_id, context):
        return []
    if context not in VALID_CONTEXTS:
        return [entry for entry in tools if entry.get("name") != guidance.TOOL]
    overrides = _load_toolset_overrides(agent_id, context or "")
    out: list[dict] = []
    for entry in tools:
        tool = _REGISTRY.get(entry.get("name"))
        if tool is None or _resolve_tool_enabled(tool, overrides, context or ""):
            out.append(entry)
    return out


def compute_effective_toolset(
    agent_id: str | None,
    context: str,
) -> list[dict]:
    """Return ``[{name, category, enabled, source}]`` for every tool the
    agent has BASE permission for, with the per-context override applied.

    ``source`` is ``"override:<rule_key>"`` when an override fired,
    ``"default-deny"`` when context default-deny applied,
    or ``"default-allow"`` otherwise. Used by the toolset-matrix UI preview.
    """
    if context not in VALID_CONTEXTS or experiment_review_active(agent_id, context):
        return []
    subjects = _permission_subjects(agent_id)
    overrides = _load_toolset_overrides(agent_id, context)
    deny_set = _CONTEXT_DEFAULT_DENY.get(context, frozenset())
    out: list[dict] = []
    for tool in _REGISTRY.values():
        if "*" not in tool.permissions and not any(
            subject in tool.permissions for subject in subjects
        ):
            continue

        # Determine the matching rule + result.
        source = "default-allow"
        enabled = True
        if tool.name == guidance.TOOL and not guidance.enabled(context):
            enabled = False
            source = "default-deny"
        elif tool.name in overrides:
            enabled = overrides[tool.name]
            source = f"override:tool:{tool.name}"
        elif tool.name.startswith("mcp_"):
            # AI-05: same server resolution as _resolve_tool_enabled — the matrix
            # preview must show exactly what the runtime filter will do.
            server_key = _mcp_server_override_key(tool, overrides)
            if server_key is not None:
                enabled = overrides[server_key]
                source = f"override:{server_key}"
            elif "mcp:*" in overrides:
                enabled = overrides["mcp:*"]
                source = "override:mcp:*"
            elif f"category:{tool.category}" in overrides:
                enabled = overrides[f"category:{tool.category}"]
                source = f"override:category:{tool.category}"
            elif tool.category in deny_set:
                enabled = False
                source = "default-deny"
        elif f"category:{tool.category}" in overrides:
            enabled = overrides[f"category:{tool.category}"]
            source = f"override:category:{tool.category}"
        elif tool.category in deny_set:
            enabled = False
            source = "default-deny"

        out.append({
            "name": tool.name,
            "category": tool.category,
            "enabled": enabled,
            "source": source,
        })
    out.sort(key=lambda x: (x["category"], x["name"]))
    return out


def list_tool_categories() -> list[str]:
    """Return distinct tool categories registered in the global registry."""
    cats = sorted({tool.category for tool in _REGISTRY.values()})
    return cats


def set_tool_category(tool_name: str, category: str) -> bool:
    """Re-categorize a registered tool. Returns True if the tool exists."""
    tool = _REGISTRY.get(tool_name)
    if tool is None:
        return False
    tool.category = str(category or "general")
    return True


# Phase 5 / P5-T05: post-registration categorization patterns.
# Names matching one of these prefixes get the listed category. Applied by
# ``apply_default_categorization`` which is called once at app startup
# (after all @register_tool decorators have run).
_DEFAULT_CATEGORY_PATTERNS: list[tuple[str, str]] = [
    # MCP tools (registered via mcp_router) — already namespaced.
    ("mcp_", "mcp"),
    # Research / external-source ingest.
    ("discover_", "research"),
    ("inspect_", "research"),
    ("ingest_url", "research"),
    ("research_", "research"),
    # Exchange / market data. The agent order/position tools were deleted
    # outright (agents have NO order path); only market-data tools remain.
    # The generic prefixes match nothing today but fail-safe future tools.
    ("fetch_exchange_data", "exchange"),
    ("get_local_ohlcv", "exchange"),
    ("exchange_", "exchange"),
    ("get_market_data", "exchange"),
    ("get_ohlcv", "exchange"),
    ("get_ticker", "exchange"),
    # Codegen: arbitrary-code-execution / raw-code-write / strategy-registration
    # tools (audit 2026-06-22 H4; extended 2026-06-28 P1.1). Denied in
    # research/scheduled/recovery so an untrusted-content-driven agent cannot reach
    # an arbitrary-Python primitive. register_strategy / *_register_strategy_file
    # take a raw `code`/file argument that is imported IN-PROCESS, so they ARE
    # codegen. The autonomous develop_candidate flow runs in the 'develop' context
    # (which does NOT deny codegen), so tagging them here closes the
    # research/scheduled/recovery registration hole without breaking authoring.
    ("run_code", "codegen"),
    ("deepdive_write_strategy_code", "codegen"),
    ("register_strategy", "codegen"),
    ("forven_register_strategy_file", "codegen"),
    ("assistant_register_strategy_file", "codegen"),
    # Catastrophic: tools with NO legitimate autonomous use. factory_reset
    # wipes the entire pipeline DB (strategies, trades, settings, logs) — it
    # must only ever run from an operator-interactive context. Kept separate
    # from 'destructive' because archive_/transition_stage ARE legitimate in
    # autonomous cycles.
    ("factory_reset", "catastrophic"),
    # Destructive / lifecycle-altering (the generic prefixes match nothing
    # today but are kept for forward-compat).
    ("archive_", "destructive"),
    ("delete_", "destructive"),
    ("transition_stage", "destructive"),
    ("kill_", "destructive"),
]


def apply_default_categorization() -> int:
    """Walk the registry and assign categories from the prefix table.

    Returns the count of tools updated. Idempotent — running twice is fine.
    Tools whose @register_tool already specified a non-'general' category
    are left alone.
    """
    updated = 0
    for tool in _REGISTRY.values():
        if tool.category != "general":
            continue
        for prefix, cat in _DEFAULT_CATEGORY_PATTERNS:
            if tool.name.startswith(prefix):
                tool.category = cat
                updated += 1
                break
    return updated


def _persist_truncation(
    *,
    tool_name: str,
    task_display_id: str | None,
    agent_id: str | None,
    original_bytes: int,
    truncated_bytes: int,
    original_lines: int,
    truncated_lines: int,
    redaction_count: int,
    cap_fired: str,
    full_output: str,
) -> int | None:
    """Insert a tool_truncations row with gzip-compressed full output.

    Returns the inserted row's id, or None if the write fails (the cap-fired
    output still flows back to the agent — persistence failure is non-fatal).
    """
    try:
        compressed = gzip.compress(full_output.encode("utf-8"), compresslevel=6)
        with get_db() as conn:
            cur = conn.execute(
                """
                INSERT INTO tool_truncations (
                    task_display_id, agent_id, tool_name,
                    original_bytes, truncated_bytes,
                    original_lines, truncated_lines,
                    redaction_count, cap_fired, full_output
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_display_id,
                    agent_id,
                    tool_name,
                    int(original_bytes),
                    int(truncated_bytes),
                    int(original_lines),
                    int(truncated_lines),
                    int(redaction_count),
                    cap_fired,
                    compressed,
                ),
            )
            return int(cur.lastrowid) if cur.lastrowid else None
    except Exception as exc:
        log.warning("tool_truncations persist failed: %s", exc)
        return None


def _process_tool_output(
    raw_output: Any,
    *,
    tool_name: str,
    task_display_id: str | None,
    agent_id: str | None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
) -> str:
    """Redact secrets, then apply byte/line/per-line caps. Persist full output
    if any cap fired and append a footer pointing at the persisted row.

    Order is significant: redact FIRST so that any secret bytes near the end
    of a 100KB output are scrubbed in the persisted full_output too — not
    just the visible portion.
    """
    text = raw_output if isinstance(raw_output, str) else str(raw_output)

    # Step 1: redact (always — even if no truncation happens).
    redacted, redaction_count = redact(text)

    original_bytes = len(redacted.encode("utf-8"))
    raw_lines = redacted.split("\n")
    original_lines_count = len(raw_lines)
    chars_cap_fired = any(len(line) > max_chars_per_line for line in raw_lines)

    # Step 2: per-line truncation.
    if chars_cap_fired:
        capped_lines = [
            (line[:max_chars_per_line] + TRUNCATION_LINE_MARKER)
            if len(line) > max_chars_per_line
            else line
            for line in raw_lines
        ]
    else:
        capped_lines = raw_lines

    # Step 3: line-count cap.
    lines_cap_fired = original_lines_count > max_lines
    if lines_cap_fired:
        capped_lines = capped_lines[:max_lines]

    candidate = "\n".join(capped_lines)
    candidate_bytes = candidate.encode("utf-8")

    # Step 4: total byte cap.
    bytes_cap_fired = len(candidate_bytes) > max_bytes
    if bytes_cap_fired:
        candidate = candidate_bytes[:max_bytes].decode("utf-8", errors="ignore")
        candidate_bytes_len = len(candidate.encode("utf-8"))
    else:
        candidate_bytes_len = len(candidate_bytes)

    cap_fired_flags: list[str] = []
    if bytes_cap_fired:
        cap_fired_flags.append("bytes")
    if lines_cap_fired:
        cap_fired_flags.append("lines")
    if chars_cap_fired:
        cap_fired_flags.append("chars_per_line")

    if cap_fired_flags:
        truncation_id = _persist_truncation(
            tool_name=tool_name,
            task_display_id=task_display_id,
            agent_id=agent_id,
            original_bytes=original_bytes,
            truncated_bytes=candidate_bytes_len,
            original_lines=original_lines_count,
            truncated_lines=len(candidate.split("\n")),
            redaction_count=redaction_count,
            cap_fired=",".join(cap_fired_flags),
            full_output=redacted,
        )
        ref = (
            f"tool_truncations.id={truncation_id}"
            if truncation_id is not None
            else "persistence_failed"
        )
        footer = (
            f"\n\n---\n[output truncated: {','.join(cap_fired_flags)} cap fired; "
            f"{original_bytes} bytes \u2192 {candidate_bytes_len} bytes; "
            f"full output stored as {ref}]"
        )
        return candidate + footer

    return candidate


# Retired tool names still dispatched, so prompts, memories and transcripts that
# name them keep working. They are not listed to agents.
_TOOL_ALIASES: dict[str, str] = {
    # Same catalog; list_local_datasets now shows the dataset ids too.
    "forven_list_datasets": "list_local_datasets",
}


def canonical_tool_name(name: str) -> str:
    """Use the same registered name for a request's offered set and for dispatch."""
    return name if name in _REGISTRY else _TOOL_ALIASES.get(name, name)


# Made-up tool names models reach for when they want to run code. Agents have no
# shell; run_code (sandboxed Python) is the nearest real tool.
_SHELL_LIKE_TOOL_WORDS = ("bash", "shell", "cmd", "command", "exec", "python", "terminal")


def _unknown_tool_message(tool_name: str, agent_id: str | None, context: str | None) -> str:
    """'Unknown tool' plus the closest tools this agent can actually call, so a
    misnamed call costs the agent one short round instead of a confused one."""
    import difflib

    try:
        available = [t["name"] for t in get_tools_for_agent(agent_id, context=context)]
    except Exception:
        available = []
    suggestions = difflib.get_close_matches(str(tool_name or ""), available, n=3, cutoff=0.5)
    lowered = str(tool_name or "").lower()
    if "run_code" in available and "run_code" not in suggestions and any(
        word in lowered for word in _SHELL_LIKE_TOOL_WORDS
    ):
        suggestions.insert(0, "run_code")
    if not suggestions:
        return f"Unknown tool: {tool_name}. Use only the tools listed in your tool list."
    return f"Unknown tool: {tool_name}. Did you mean: {', '.join(suggestions)}?"


def _grant_denial(tool: ToolDef, conn: sqlite3.Connection | None) -> str:
    """Check the live role, MCP grant and context controls at each use."""
    if experiment_review_active():
        return _REVIEW_DENIAL
    agent_id = _current_agent_id_var.get()
    context = _current_tools_context_var.get()
    if tool.name == guidance.TOOL and not guidance.enabled(context):
        return "Research guidance is unavailable."
    claim = current_claim.get()
    if claim is not None:
        if not conn or claim.agent_id != agent_id or context not in VALID_CONTEXTS:
            raise IncompleteTask("The active tool grant no longer matches the queue claim.")
        require_claim(conn, claim.task_id, dispatch=True)
    subjects = _permission_subjects(agent_id, connection=conn)
    if "*" not in tool.permissions and not subjects.intersection(tool.permissions):
        roles = ", ".join(sorted(p for p in tool.permissions if p is not None))
        return f"Permission denied: only {roles} can use '{tool.name}'"
    if context in VALID_CONTEXTS and not _resolve_tool_enabled(
        tool, _load_toolset_overrides(agent_id, context, connection=conn), context,
    ):
        return f"Tool '{tool.name}' (category '{tool.category}') is disabled in the '{context}' context."
    return ""


def require_active_tool_grant(conn: sqlite3.Connection) -> None:
    """A nested provider must not spend against a revoked or replaced tool."""
    if experiment_review_active():
        raise BillingHold(_REVIEW_DENIAL)
    name = current_tool.get()
    if name:
        tool = _REGISTRY.get(name)
        if tool is None or _grant_denial(tool, conn):
            raise BillingHold(f"Tool '{name}' is no longer authorized for this request.")


def _may_mutate(name: str) -> bool:
    """Unclassified tools (including external MCP handlers) need a durable boundary."""
    from forven.agents.tool_definitions import CHAT_AUTO_READONLY_TOOL_NAMES

    return name != guidance.TOOL and name not in CHAT_AUTO_READONLY_TOOL_NAMES


async def _dispatch_tool(tool: ToolDef, payload: dict) -> str:
    """A queued coroutine may start after its caller has lost the grant."""
    from forven.async_utils import contain_process_exit

    if experiment_review_active():
        return _REVIEW_DENIAL
    if current_claim.get():
        with get_db() as conn:
            require_active_tool_grant(conn)
    return await contain_process_exit(tool.handler(payload))


async def execute_tool(tool_name: str, tool_input: dict) -> str:
    """Dispatch a tool call — replaces the old elif chain in runner.py.

    Handles permission gating, heartbeat logging, execution, duration
    tracking, and audit logging.
    """
    # Refuse before decoding aliases, logging argument previews or looking up MCP.
    if experiment_review_active():
        return _REVIEW_DENIAL
    tool_payload = tool_input if isinstance(tool_input, dict) else {}
    current_agent_id = _current_agent_id_var.get()
    current_task_display_id = _current_task_display_id_var.get()
    if current_task_display_id:
        # Old callers can set a task context without a queue claim. Refuse
        # before logging any input or resolving an external tool handler.
        with get_db() as conn:
            if agent_task_is_mission(conn, current_task_display_id):
                return "Permission denied: directed comparisons can only run through Missions."
            from forven.strategy_creation import challenge_tools

            permitted = challenge_tools(conn, current_task_display_id)
            if permitted is not None and canonical_tool_name(tool_name) not in permitted:
                return "Permission denied: this discovery task permits only the frozen comparison and its registration."
    started = time.monotonic()
    result = ""
    state = current_execution.get()
    record_effect = False
    deferred = False
    hold = False

    try:
        # ── Heartbeat ──
        agent_source = f"agent:{current_agent_id or 'unknown'}"
        heartbeat_message = f"Using tool: {tool_name}..."
        # Append a preview of the first string argument for debugging.
        for v in tool_payload.values():
            if isinstance(v, str) and v.strip():
                heartbeat_message = f"{heartbeat_message} {v.replace(chr(10), ' ').strip()[:180]}"
                break
        try:
            from forven.db import log_activity
            log_activity("heartbeat", agent_source, heartbeat_message)
        except Exception:
            pass

        # ── Lookup ──
        tool = _REGISTRY.get(canonical_tool_name(tool_name))
        if not tool:
            result = _unknown_tool_message(tool_name, current_agent_id, _current_tools_context_var.get())
        else:
            with get_db() if current_claim.get() else nullcontext(None) as conn:
                result = _grant_denial(tool, conn)
            if not result:
                record_effect = bool(state and current_claim.get() and _may_mutate(tool.name))
                prior = state.begin_effect(tool.name, tool_payload) if record_effect else None
                if prior is not None:
                    record_effect = False
                    result = prior
                else:
                    active = current_tool.set(tool.name)
                    try:
                        result = await asyncio.wait_for(_dispatch_tool(tool, tool_payload), timeout=120)
                    except asyncio.TimeoutError:
                        # Cancelling a to_thread await cannot stop a write in progress.
                        result = f"Tool '{tool_name}' timed out after 120s"
                        hold = record_effect
                    finally:
                        current_tool.reset(active)

    except ClaimLost:
        raise
    except Exception as e:
        result = f"Tool error: {e}"
        hold = record_effect or isinstance(e, (BillingHold, IncompleteTask))
        # This handler reads a cached artifact, makes one model request,
        # then records gaps. No write precedes reservation. A refusal in
        # any other handler cannot prove that its earlier work was harmless.
        deferred = (
            isinstance(e, BudgetNotReserved) and record_effect
            and tool.name == "extrapolate_strategy_spec_from_artifact"
        )
        if deferred:
            result = f"No model request or gap write occurred. {e}"

    # ── Redact + truncate (Hermes-inspired Phase 0) ──
    # Applied to whatever string `result` ended up as — including error
    # paths, permission denials, and successful tool returns. Errors are
    # the most likely vector for accidental secret leakage (stack traces
    # quoting env vars), so redaction is unconditional.
    try:
        result = _process_tool_output(
            result,
            tool_name=tool_name,
            task_display_id=current_task_display_id,
            agent_id=current_agent_id,
            # A gap receipt is a single bounded JSON object with a verified fingerprint.
            max_chars_per_line=DEFAULT_MAX_BYTES if tool_name == "inspect_gap_evidence" else DEFAULT_MAX_CHARS_PER_LINE,
        )
    except Exception as exc:
        log.warning("tool output post-processing failed for %s: %s", tool_name, exc)

    # ── Audit log ──
    duration_ms = int((time.monotonic() - started) * 1000)
    if current_task_display_id:
        try:
            from forven.db import log_tool_call
            log_tool_call(
                current_task_display_id,
                current_agent_id,
                tool_name,
                tool_payload,
                str(result)[:500],
                duration_ms,
            )
        except Exception as exc:
            log.debug("Task tool audit log skipped for %s: %s", current_task_display_id, exc)

    if deferred:
        raise ToolDeferred(str(result))
    if hold:
        raise IncompleteTask(f"{result}. Review the tool outcome before retrying.")
    if record_effect:
        state.finish_effect(str(result))
    return result
