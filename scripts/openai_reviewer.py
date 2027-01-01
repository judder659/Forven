"""One isolated, no-retry Forven OpenAI OAuth run on the blinded S6 panel.

Use the ordinary Forven OAuth provider with a fresh, tool-free context for each
synthetic question. No agent worker, platform key or operational endorsement.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
from pathlib import Path
import time

import httpx

from forven import codex_responses, cost_pricing
from forven.research_missions import repository as repo
from scripts import reviewer_qualification as panel

MODEL = "gpt-5.6-luna"
TRANSFER_MODEL = "gpt-6.2-sol"
# The subscription endpoint reports tokens, not fees. Apply the local Forven
# reference estimate without treating it as an invoice or a spending limit.
CEILING = 510_000
REFERENCES = "(ABCD|AB|CD|A|B|C|D)"
FLAGS = ("pairing|timing|breadth|sample|comparator|cost_stress|concentration|matched_pairs|"
         "effective_settings|throughput|confirmation|cost|failures|duplicates|scan_delay|rollback")
NOTES = "prior|relative_loss|reversal|equal_volume|near_limit"


def _items(choices: str, maximum: int) -> dict:
    return {"type": "array", "maxItems": maximum,
            "items": {"type": "string", "pattern": f"^({choices}):{REFERENCES}$"}}


FORMAT = {
    "type": "json_schema", "name": "blinded_review", "strict": True,
    "schema": {
        "type": "object", "additionalProperties": False, "required": ["outcome", "flags", "notes"],
        "properties": {
            "outcome": {"type": "string", "enum": ["supported_in_scope", "contradicted", "inconclusive", "untested"]},
            "flags": _items(FLAGS, 12), "notes": _items(NOTES, 5),
        },
    },
}


class Interrupted(Exception):
    """Sanitized failure. There is no retry, substitute, or inferred receipt."""


def _cost(inputs: int, outputs: int, model: str = MODEL) -> int:
    rate = cost_pricing.resolve_rate("openai", model)
    if not rate:
        raise Interrupted("Unknown reference price.")
    return math.ceil(inputs * rate[0] + outputs * rate[1])


def _effort(model: str) -> str:
    return "low" if model == TRANSFER_MODEL else "none"


def route(*, transfer: bool = False) -> panel.Route:
    model = TRANSFER_MODEL if transfer else MODEL
    return panel.Route(
        author="deterministic-fixture", author_model_sha256="deterministic",
        reviewer="openai-blind-reviewer", provider="openai", model=model, destination="remote",
        model_sha256=repo.digest(["openai-oauth", model]),
        adapter_sha256=repo.digest([hashlib.sha256(path.read_bytes()).hexdigest() for path in
                                    (Path(__file__), Path(codex_responses.__file__))]),
        inference_sha256=repo.digest([codex_responses.CODEX_DEFAULT_BASE_URL, FORMAT, _effort(model), panel.LIMITS]),
        price_sha256=repo.digest([model, "subscription_estimate", cost_pricing.resolve_rate("openai", model)]),
        max_microusd=_cost(panel.LIMITS["input_tokens"], panel.LIMITS["output_tokens"], model),
    )


def _number(value: object, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise Interrupted("Missing or invalid provider usage.")
    return value


def _login() -> str:
    from forven.auth.store import get_profile, get_token

    if ((get_profile("openai") or {}).get("type") != "oauth"
            or codex_responses.codex_base_url() != codex_responses.CODEX_DEFAULT_BASE_URL):
        raise Interrupted("The expected Forven OpenAI OAuth connection is unavailable.")
    token = get_token("openai")
    if not codex_responses.is_openai_oauth_token(token):
        raise Interrupted("Subscription login required.")
    return token


async def _review(messages: list[dict], token: str, model: str = MODEL) -> dict:
    return await codex_responses.call_codex(
        token, model, instructions=messages[0]["content"], messages=[messages[1]], tools=[],
        reasoning_effort=_effort(model), response_schema=FORMAT["schema"], response_schema_name=FORMAT["name"],
    )


def _receipt(req: dict, raw: dict, elapsed: int, model: str = MODEL) -> panel.Receipt:
    usage = raw["usage"]
    inputs, outputs = _number(usage["input_tokens"], 1), _number(usage["output_tokens"])
    if _number(usage["total_tokens"]) != inputs + outputs:
        raise Interrupted("Conflicting usage totals.")
    valid = (raw.get("response_model") == model and not raw["truncated"] and not raw["tool_calls"])
    return panel.Receipt(
        request_sha256=repo.digest(req), route_sha256=req["route_sha256"],
        call_id=raw["response_id"], input_tokens=inputs, output_tokens=outputs, elapsed_ms=elapsed,
        provider_microusd=_cost(inputs, outputs, model), fee_basis="subscription_estimate",
        response=raw["text"] if valid else None,
    )


def _prepare(vault: Path, expected: str, confirmation: bool, margins: bool = False, transfer: bool = False) -> tuple[panel.Route, list[dict], Path, Path]:
    """A fresh journal is mandatory even after a crash or uncertain send."""
    pinned = route(transfer=transfer)
    manifest, _, requests = panel._panel(pinned, confirmation=confirmation, margins=margins, transfer=transfer)
    root = vault / manifest["panel"]
    if (len(requests) != 48 or manifest["max_microusd"] > CEILING or vault.is_symlink()
            or repo.digest(manifest) != expected or root.is_symlink()
            or any((root / name).is_symlink() for name in ("requests", "receipts"))):
        raise Interrupted("Panel or cost contract changed.")
    before = panel.score(vault, pinned, expected, confirmation=confirmation, margins=margins, transfer=transfer)
    if len(before["missing_slots"]) != len(requests):
        raise Interrupted("The qualification already has receipts.")
    attempts = root / "attempts"
    attempts.mkdir(mode=0o700)
    return pinned, requests, root, attempts


async def execute(vault: Path, expected: str, *, confirmation: bool = False, margins: bool = False, transfer: bool = False) -> dict:
    pinned, requests, root, attempts = _prepare(vault, expected, confirmation, margins, transfer)
    used, calls = 0, set()
    for req in requests:
        name = f"{req['slot']:02}.json"
        if (route(transfer=transfer) != pinned or repo.digest(panel._read(root / "requests" / name)) != repo.digest(req)
                or used + pinned.max_microusd > CEILING):
            raise Interrupted("Request, price or adapter changed.")
        limits = req["limits"]
        token = _login()
        panel.write_new(attempts / name, {
            "request_sha256": repo.digest(req), "route_sha256": req["route_sha256"],
            "reserved_estimate_microusd": pinned.max_microusd,
        })
        start = time.monotonic()
        try:
            async with asyncio.timeout(limits["elapsed_ms"] / 1000):
                raw = await _review(req["messages"], token, pinned.model)
            receipt = _receipt(req, raw, math.ceil((time.monotonic() - start) * 1000), pinned.model)
        except Exception as exc:
            # Keep the reservation. Do not log response bodies, URLs, tokens or provider text.
            panel.write_new(attempts / ("interruption-" + name), {
                "slot": req["slot"], "error_class": type(exc).__name__,
                "status": exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None,
                "elapsed_ms": math.ceil((time.monotonic() - start) * 1000),
            })
            raise
        panel.write_new(root / "receipts" / name, receipt.model_dump())
        panel.write_new(attempts / ("usage-" + name), {
            "model": raw.get("response_model"), "receipt_sha256": repo.digest(receipt.model_dump()),
            "input_tokens": receipt.input_tokens, "output_tokens": receipt.output_tokens,
        })
        print(f"Recorded {name[:2]} of {len(requests)}", flush=True)
        used += receipt.provider_microusd
        if (receipt.call_id in calls or receipt.response is None
                or any(getattr(receipt, key) > cap for key, cap in limits.items())):
            raise Interrupted("Incomplete, duplicate, changed or over-budget provider response. Receipt retained.")
        calls.add(receipt.call_id)
    return panel.score(vault, pinned, expected, confirmation=confirmation, margins=margins, transfer=transfer)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "run", "score"))
    parser.add_argument("vault", type=Path)
    parser.add_argument("--expected-freeze")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--transfer", action="store_true", help="Use the seventh panel and GPT-6.2 Sol")
    selection.add_argument("--margins", action="store_true", help="Use the fresh fourth panel with signed measurements")
    selection.add_argument("--confirmation", action="store_true", help="Use the distinct third panel and revised prompt")
    args = parser.parse_args()
    options = dict(confirmation=args.confirmation, margins=args.margins, transfer=args.transfer)
    try:
        pinned = route(transfer=args.transfer)
        if args.action == "freeze":
            print(panel.freeze(args.vault, pinned, **options))
            return
        if not args.expected_freeze:
            parser.error("Provide the separately retained freeze digest.")
        result = (asyncio.run(execute(args.vault, args.expected_freeze, **options)) if args.action == "run"
                  else panel.score(args.vault, pinned, args.expected_freeze, **options))
    except Interrupted as exc:
        parser.exit(2, str(exc) + "\n")
    except httpx.HTTPStatusError as exc:
        parser.exit(2, f"OpenAI OAuth returned HTTP {exc.response.status_code}. Attempt retained, no retry.\n")
    except (RuntimeError, KeyError, IndexError, TypeError, ValueError, AttributeError, TimeoutError, OSError, httpx.HTTPError):
        parser.exit(2, "Qualification interrupted. Inspect the private journal before any further work.\n")
    print(json.dumps(result, indent=2))
    if not result["qualified"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
