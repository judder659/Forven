# SPDX-FileCopyrightText: 2026 Judder <judder@forven.app>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Forven agent CLI — drive the backend from any shell. JSON in, JSON out.

Designed for AI harnesses (Claude Code, Codex) that operate by running shell
commands: every subcommand prints a single JSON document to stdout and exits
0 on success / non-zero on error (message to stderr).

Examples:
    python -m forven.agent health
    python -m forven.agent context --out .tmp/ctx.json      # context is large
    python -m forven.agent list --status paper
    python -m forven.agent readiness --symbol BTC/USDT --timeframe 1h --streams funding,oi
    python -m forven.agent readiness --strategy S02545
    python -m forven.agent register --file /abs/path/strat.py --session ADZ-0001
    python -m forven.agent backtest --strategy S02545 --dataset BTC/USDT-1h --compact
    python -m forven.agent backtest --strategy S02545 --dataset ADA/USDT-1h \
        --trade-mode short_only --params '{"base_horizon":48}' --compact
    python -m forven.agent enqueue --file /abs/path/strat.py --dataset BTC/USDT-1h
    python -m forven.agent promote --strategy S02550 --to gauntlet --from quick_screen
    python -m forven.agent wait-paper --strategies S02545,S02604 --timeout 1800
    python -m forven.agent data-census --stream ohlcv --limit-worst 20
    python -m forven.agent breadth S12276            # frozen rule on 15 coins, sealed data
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
from typing import Any

from forven import __version__
from forven.agent.client import ForvenAgentClient, ForvenAPIError
from forven.agent.promotions import AGENT_TARGETS
from forven.agent.errors import CONNECTION_HINT, TIMEOUT_HINT, http_hint


def _emit(obj: Any) -> int:
    sys.stdout.write(json.dumps(obj, indent=2, default=str) + "\n")
    return int(isinstance(obj, dict) and (obj.get("ok") is False or bool(obj.get("error"))))


def _params(s: str | None) -> dict[str, Any] | None:
    if not s:
        return None
    try:
        parsed = json.loads(s)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Use a JSON object for parameters or ranges. {exc.msg}") from None
    if not isinstance(parsed, dict):
        raise ValueError("Use a JSON object for parameters or ranges.")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="forven-agent", description="Drive the Forven backend over HTTP.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--base-url", default=None, help="backend origin (default env FORVEN_API_URL or http://127.0.0.1:8003)")
    p.add_argument("--api-key", default=None)
    p.add_argument("--operator-key", default=None)
    p.add_argument("--timeout", type=float, default=300.0)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    c = sub.add_parser("context"); c.add_argument("--out", help="write JSON here instead of stdout (it's large)")
    c = sub.add_parser("skills"); c.add_argument("--regime"); c.add_argument("--type"); c.add_argument("--limit", type=int, default=10)
    c = sub.add_parser("sessions"); c.add_argument("--limit", type=int, default=20)
    c = sub.add_parser("session"); c.add_argument("id")
    c = sub.add_parser("create-session"); c.add_argument("--label", default=""); c.add_argument("--actor", default="ai-agent"); c.add_argument("--objective", default="")
    c = sub.add_parser("close-session"); c.add_argument("id")
    c = sub.add_parser("list"); c.add_argument("--status", help="quick_screen|gauntlet|paper|archived|...")
    c = sub.add_parser("strategy"); c.add_argument("id")
    sub.add_parser("pipeline", help="Current stage counts, validation queue and scheduler workers")
    c = sub.add_parser("gate-report", help="Current gate, measured thresholds and next action",
                       description="Show the current gate, measured values and next action. A pending check is not a rejection.")
    c.add_argument("id")
    c = sub.add_parser("readiness", help="data contract: is the data this strategy/idea needs stored, fit and current?")
    c.add_argument("--strategy"); c.add_argument("--symbol"); c.add_argument("--timeframe")
    c.add_argument("--streams", help="comma list: funding,oi,basis,iv,ls_ratio,taker,liquidations")
    c.add_argument("--history-days", type=int); c.add_argument("--strategy-type")
    c.add_argument("--code-file", help="draft strategy .py to scan for the feeds it reads (never executed)")
    c = sub.add_parser("status"); c.add_argument("ids", help="comma-separated strategy ids")
    c = sub.add_parser("runs"); c.add_argument("--limit", type=int, default=20)
    c = sub.add_parser("result"); c.add_argument("id")
    c = sub.add_parser("robustness-result", help="read a submitted validation run")
    c.add_argument("id", help="saved robustness result ID")
    c = sub.add_parser("probation", help="read current probation evidence without changing trading state")
    c.add_argument("id", nargs="?", help="optional strategy ID")
    c = sub.add_parser("register"); c.add_argument("--file", required=True); c.add_argument("--session")
    c = sub.add_parser("backtest", description="Run a manual backtest. Choose an available dataset from forven-agent context.")
    c.add_argument("--strategy", required=True); c.add_argument("--dataset", required=True)
    c.add_argument("--trade-mode"); c.add_argument("--params"); c.add_argument("--leverage", type=float)
    c.add_argument("--timeframe"); c.add_argument("--session"); c.add_argument("--compact", action="store_true")
    c = sub.add_parser("optimize"); c.add_argument("--strategy", required=True); c.add_argument("--dataset", required=True)
    c.add_argument("--n-trials", type=int); c.add_argument("--objective"); c.add_argument("--ranges")
    c = sub.add_parser("verdict"); c.add_argument("--strategy", required=True); c.add_argument("--dataset", required=True); c.add_argument("--tests", help="comma list, e.g. walk_forward,cost_stress")
    c = sub.add_parser("promote", help="Request a non-live lifecycle change through the active gates")
    c.add_argument("--strategy", required=True)
    c.add_argument("--to", required=True, dest="to_status", help="Non-live stage (" + ", ".join(AGENT_TARGETS) + ")")
    c.add_argument("--from", dest="from_status")
    c.add_argument("--reason", default="ai_agent")
    c.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    c = sub.add_parser("enqueue", help="Register a candidate and queue its canonical checks",
                       description="Register a strategy file and queue or reuse its Quick Screen workflow. Read gate-report for the outcome.")
    c.add_argument("--file", required=True); c.add_argument("--dataset", required=True)
    c.add_argument("--session"); c.add_argument("--trade-mode"); c.add_argument("--params")
    c = sub.add_parser("wait-paper", help="Follow an existing candidate to its next decision",
                       description="Stop on paper, rejection or operator review. Pending IDs return timed_out on deadline.")
    c.add_argument("--strategies", required=True, help="Comma-separated strategy IDs")
    c.add_argument("--timeout", dest="wait_timeout", type=float, default=3600.0, help="Total seconds to wait")
    c.add_argument("--interval", type=float, default=90.0, help="Seconds between checks")
    c = sub.add_parser("data-census", help="freshness SLA census of every stored series (GET /api/data/sla)")
    c.add_argument("--stream", help="ohlcv|funding|oi|basis|iv|ls_ratio|taker|liquidations"); c.add_argument("--limit-worst", type=int, default=50)
    c = sub.add_parser("breadth", help="run a strategy's frozen rule on 15 coins over sealed research data")
    c.add_argument("id"); c.add_argument("--refresh", action="store_true"); c.add_argument("--no-wait", action="store_true")
    c.add_argument("--timeout", dest="wait_timeout", type=float, default=1800.0)
    sub.add_parser("paper-pool", help="paper occupancy, limits, queue and the door in force")
    c = sub.add_parser("readmit-candidates", help="recent archives the research paper door would admit (report only)")
    c.add_argument("--days", type=int, default=30); c.add_argument("--limit", type=int, default=100)
    c = sub.add_parser("requeue", help="operator: send archives back through the research paper door")
    c.add_argument("ids", help="comma-separated strategy ids")
    c = sub.add_parser("live-recheck", help="report-only: live strategies against the new live gate")
    c.add_argument("--run", action="store_true", help="re-compute instead of reading the stored report")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "readiness" and not (args.strategy or "").strip() and not (
        (args.symbol or "").strip() and (args.timeframe or "").strip()
    ):
        parser.exit(2, json.dumps({
            "error": "UsageError",
            "message": "readiness needs --strategy, or --symbol and --timeframe",
            "hint": "Run forven-agent readiness --help for the accepted options.",
        }) + "\n")
    fc = ForvenAgentClient(base_url=args.base_url, api_key=args.api_key,
                           operator_key=args.operator_key, timeout=args.timeout)
    try:
        cmd = args.cmd
        if cmd == "health":
            return _emit(fc.health())
        elif cmd == "context":
            ctx = fc.get_context()
            if args.out:
                with open(args.out, "w", encoding="utf-8") as f:
                    json.dump(ctx, f, indent=2, default=str)
                return _emit({"written": args.out, "top_keys": list(ctx.keys()) if isinstance(ctx, dict) else None})
            else:
                return _emit(ctx)
        elif cmd == "skills":
            return _emit(fc.get_quant_skills(regime=args.regime, skill_type=args.type, limit=args.limit))
        elif cmd == "sessions":
            return _emit(fc.list_sessions(limit=args.limit))
        elif cmd == "session":
            return _emit(fc.get_session(args.id))
        elif cmd == "create-session":
            return _emit(fc.create_session(label=args.label, actor=args.actor, objective=args.objective))
        elif cmd == "close-session":
            return _emit(fc.close_session(args.id))
        elif cmd == "list":
            return _emit(fc.list_strategies(status=args.status))
        elif cmd == "strategy":
            return _emit(fc.get_strategy(args.id))
        elif cmd == "pipeline":
            return _emit(fc.get_pipeline_activity())
        elif cmd == "gate-report":
            report = fc.get_gate_report(args.id)
            return _emit(report)
        elif cmd == "readiness":
            code = None
            if args.code_file:
                with open(args.code_file, encoding="utf-8") as f:
                    code = f.read()
            streams = [s.strip() for s in args.streams.split(",") if s.strip()] if args.streams else None
            return _emit(fc.get_data_readiness(args.strategy, symbol=args.symbol, timeframe=args.timeframe, streams=streams,
                                        history_days=args.history_days, strategy_type=args.strategy_type, code=code))
        elif cmd == "status":
            rows = [fc.get_status(s.strip()) for s in args.ids.split(",") if s.strip()]
            _emit(rows)
            return int(any(row.get("error") for row in rows))
        elif cmd == "runs":
            return _emit(fc.get_recent_runs(limit=args.limit))
        elif cmd == "result":
            return _emit(fc.get_result(args.id))
        elif cmd == "robustness-result":
            return _emit(fc.get_robustness_result(args.id))
        elif cmd == "probation":
            return _emit(fc.get_probation(args.id))
        elif cmd == "register":
            return _emit(fc.register_file(args.file, session_id=args.session))
        elif cmd == "backtest":
            return _emit(fc.run_backtest(args.strategy, args.dataset, trade_mode=args.trade_mode,
                                  parameters=_params(args.params), timeframe=args.timeframe,
                                  leverage=args.leverage, session_id=args.session, compact=args.compact))
        elif cmd == "optimize":
            return _emit(fc.run_optimization(args.strategy, args.dataset, parameter_ranges=_params(args.ranges),
                                      objective=args.objective, n_trials=args.n_trials))
        elif cmd == "verdict":
            tests = [t.strip() for t in args.tests.split(",")] if args.tests else None
            return _emit(fc.run_verdict(args.strategy, args.dataset, tests=tests))
        elif cmd == "promote":
            return _emit(fc.promote(args.strategy, args.to_status, from_status=args.from_status,
                             reason=args.reason, force=args.force))
        elif cmd == "enqueue":
            verdict = fc.enqueue_candidate(args.file, args.dataset, session_id=args.session,
                                           trade_mode=args.trade_mode, parameters=_params(args.params))
            return _emit(verdict)
        elif cmd == "data-census":
            return _emit(fc.data_census(stream=args.stream, limit_worst=args.limit_worst))
        elif cmd == "wait-paper":
            ids = [s.strip() for s in args.strategies.split(",") if s.strip()]
            snapshots = fc.wait_for_paper(ids, timeout=args.wait_timeout, interval=args.interval)
            _emit(snapshots)
            return int(any(row.get("error") or row.get("timed_out") for row in snapshots.values()))
        elif cmd == "breadth":
            return _emit(fc.breadth(args.id, refresh=args.refresh, wait=not args.no_wait, timeout=args.wait_timeout))
        elif cmd == "paper-pool":
            return _emit(fc.paper_pool())
        elif cmd == "readmit-candidates":
            return _emit(fc.readmit_candidates(days=args.days, limit=args.limit))
        elif cmd == "requeue":
            return _emit(fc.requeue([s.strip() for s in args.ids.split(",") if s.strip()]))
        elif cmd == "live-recheck":
            return _emit(fc.live_recheck(run=args.run))
        else:
            print(f"unknown command {cmd}", file=sys.stderr)
            return 2
    except ForvenAPIError as e:
        print(json.dumps({"error": "api_error", "status": e.status, "method": e.method,
                          "path": e.path, "body": e.body[:1000], "hint": http_hint(e.status, e.body)}), file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        timeout = isinstance(getattr(exc, "reason", exc), TimeoutError)
        print(json.dumps({"error": type(exc).__name__, "message": str(exc),
                          "hint": TIMEOUT_HINT if timeout else CONNECTION_HINT}), file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - surface any failure as JSON to stderr
        print(json.dumps({"error": type(e).__name__, "message": str(e)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
