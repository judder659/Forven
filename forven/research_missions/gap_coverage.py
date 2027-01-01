"""Check independent feed requirements against one closed target grid."""

from __future__ import annotations

import json
import re
import sqlite3


REFERENCE = re.compile(
    r"coverage:([A-Z0-9]{1,18}/USDT(?:,[A-Z0-9]{1,18}/USDT){0,2})@([1-9]\d{0,3}[mhd])"
)


class IncompleteCoverage(ValueError):
    def __init__(self, checks: list[dict], missing: list[str]) -> None:
        self.checks = checks
        self.missing = missing
        failures = [c["reason"] for c in checks if "reason" in c]
        super().__init__(
            "Incomplete combined coverage. " + " ".join(dict.fromkeys(failures))[:450]
        )


def partitions(row: sqlite3.Row, streams: dict[str, set[str]]) -> dict[str, list[str]]:
    requested = {str(f).strip().lower() for f in json.loads(row["missing_fields"])}
    parts = {
        stream: sorted(fields & requested)
        for stream, fields in streams.items()
        if fields & requested
    }
    unknown = requested.difference(*streams.values())
    if unknown:
        parts["unsupported"] = sorted(unknown)
    return parts


def combined(parts: dict[str, list[str]], pairs: list[str] | None = None) -> bool:
    if pairs is not None and len(pairs) != len(set(pairs)):
        return False
    return len(parts) > 1 or (len(pairs or []) > 1 and set(parts) in ({"ohlcv"}, {"oi"}))


def local_question(row: sqlite3.Row, proof: dict, text: str) -> bool:
    """Narrow only a standalone, dated request for measured local coverage."""
    value = proof.get("evidence")
    if not isinstance(value, dict) or not proof["source"].startswith(
        ("series:", "aligned:", "coverage:")
    ):
        return False
    if re.search(
        r"\b(?:execution|executed|routing|routed|consumed|matched run|run manifest|input identity|"
        r"historical use|actually used|publication time|published at|provenance|exchange|venue|"
        r"live|paper|hyperliquid|bybit|okx|coinbase|binance|deribit|spot|perpetual|strategy code|"
        r"reproduce|replicate|orders?|fills?|s\d{4,}|bt_\w+)\b",
        text,
        re.I,
    ):
        return False
    if value.get("window") not in {
        "requested inclusive dates",
        "requested bar count",
        "linked result window",
    }:
        return False
    markets = set(re.findall(r"\b[A-Z0-9]{1,18}/USDT\b", text.upper()))
    frames = set(re.findall(r"\b[1-9]\d{0,3}[mhdw]\b", text))
    pairs = set(proof["source"].split(":")[-1].partition("@")[0].split(","))
    fields = {str(f).lower() for f in json.loads(row["missing_fields"])}
    return bool(
        fields
        and fields == set(value.get("fields", []))
        and markets == pairs
        and frames == {value.get("timeframe")}
    )


def measurements(proof: dict) -> list[dict]:
    """Display observed fields separately from the AI's verdict on the entire request."""
    checks = []
    for part in (proof, *proof.get("additional", [])):
        value = part.get("evidence")
        if not isinstance(value, dict):
            continue
        if part["source"].startswith("coverage:"):
            checks.extend(value.get("checks", []))
        elif part["source"].startswith(("series:", "aligned:")) and value.get("fields"):
            checks.append(
                {
                    "source": part["source"],
                    "fields": value["fields"],
                    "window": value.get("window"),
                    "first": value.get("first_open") or value.get("first"),
                    "end": value.get("end_exclusive"),
                }
            )
    return checks
