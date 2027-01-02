"""Fixed research panel. Inputs are already bounded by the shared selection calendar.

No optimization, ranking, activation, or claims about execution capacity. Each
comparison uses the same asset, direction-aware costs and six-bar holding period.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any

import numpy as np
import pandas as pd

from forven.discovery import BAR, BTC_REFERENCE, FIT, REPEAT, PANEL_WARMUP, valid_ohlcv
from forven.strategies.execution_costs import round_trip_drag, trade_drag
from forven.strategies.funding import funding_intervals

KEY = "forven:alpha_studies:v1"
HOLD = 6
RULES = {
    "sector_breadth": "Compare rotation with and without contemporaneous sector confirmation",
    "unwind": "Compare downside shocks with falling versus rising OI after seller pressure and basis recovery",
    "rotation": "Compare lagged two-factor residual direction with BTC relative and trend at common turnover",
    "capacity": "Skip signals with spread above 4 bps or insufficient top depth, charge skipped opportunity",
    "crowding": "Compare cross-venue crowding with single venue and carry, require actual prior settlements",
    "volatility": "Compare a prior implied-volatility filter against realized volatility alone",
}


def residual(y: pd.Series, btc: pd.Series, eth: pd.Series) -> pd.Series:
    """Rolling OLS with intercept. All fitted coefficients precede the return."""

    def cov(a: pd.Series, b: pd.Series) -> pd.Series:
        return a.rolling(120).cov(b).shift()

    xx, zz, xz = cov(btc, btc), cov(eth, eth), cov(btc, eth)
    xy, zy = cov(btc, y), cov(eth, y)
    det = xx * zz - xz * xz
    valid = det.where(det > 1e-8 * xx * zz)
    bx, bz = (xy * zz - zy * xz) / valid, (zy * xx - xy * xz) / valid

    def center(a: pd.Series) -> pd.Series:
        return a - a.rolling(120).mean().shift()

    return center(y) - bx * center(btc) - bz * center(eth)


def readiness(frame: pd.DataFrame, warmup: int = 90, folds: int = 5) -> dict:
    good = valid_ohlcv(frame).astype(int)
    ready = good.rolling(warmup + 1).sum().eq(warmup + 1).iloc[warmup:]
    coverage = [
        float(x.mean()) if len(x) else 0.0
        for x in np.array_split(ready.to_numpy(), folds)
    ]
    return dict(
        warmup=warmup,
        usable=int(ready.sum()),
        fold_coverage=coverage,
        status="ready" if min(coverage) >= 0.8 else "insufficient_history",
    )


def _column(frame: pd.DataFrame, key: str) -> pd.Series:
    if key not in frame:
        return pd.Series(np.nan, index=frame.index)
    return pd.to_numeric(frame[key], errors="coerce").replace([np.inf, -np.inf], np.nan)


def study(
    frames: dict[str, pd.DataFrame],
    end: pd.Timestamp,
    fee: float,
    slip: float,
    *,
    paper: bool = False,
) -> dict[str, Any]:
    if end.tz is None or not all(
        math.isfinite(x) and 0 <= x < 5000 for x in (fee, slip)
    ):
        raise ValueError("invalid_panel")
    # The first observed bar was received after its close. Wait for the next
    # still-future open even if a scan happened to finish exactly on the hour.
    wait = 1 if paper else 0
    index = pd.date_range(
        end - (pd.Timedelta(0) if paper else FIT) - REPEAT - PANEL_WARMUP * BAR,
        end,
        freq=BAR,
        inclusive="left",
    )
    if any(
        f.index.tz is None
        or f.index.max() >= end
        or not f.index.is_unique
        or not f.index.is_monotonic_increasing
        for f in frames.values()
    ):
        raise ValueError("outside_selection")
    panel = {k: f.reindex(index) for k, f in sorted(frames.items())}
    close = pd.DataFrame({k: f.close.where(valid_ohlcv(f)) for k, f in panel.items()})
    sectors = pd.DataFrame(
        {k: f["sector"] for k, f in panel.items() if "sector" in f}, index=index
    ).shift()
    moves = close.pct_change(fill_method=None)
    week = close.pct_change(42, fill_method=None).shift()
    btc, eth = BTC_REFERENCE, "ETH/USDT"
    cost = round_trip_drag(fee, slip, 1.0)
    coverage, results = {}, defaultdict(list)
    gaps = Counter()
    for asset, f in panel.items():
        valid = valid_ohlcv(f).to_numpy()
        charges, observed = funding_intervals(f, 4)
        prices = f.open.to_numpy()
        ret = moves[asset]
        vol = ret.rolling(42).std().shift()
        liquidity = np.log1p((close[asset] * f.volume).rolling(42).mean().shift())
        oi = (
            _column(f, "open_interest")
            .where(lambda s: s > 0)
            .pct_change(fill_method=None)
            .shift()
        )
        sell = _column(f, "taker_buy_sell_ratio").shift()
        basis = _column(f, "basis")
        shock = ret.shift().lt(ret.shift(2).rolling(120).quantile(0.05)) & (
            ret.shift() < 0
        )
        pressure = sell.lt(sell.shift().rolling(120).quantile(0.2)) & (basis.diff() > 0)
        drop = oi.lt(oi.shift().rolling(120).quantile(0.2)) & (oi < 0)
        events = shock & pressure & drop
        coverage[asset] = {
            **readiness(f),
            "shocks": int(shock.sum()),
            "events": int(events.sum()),
            "derivatives_bars": int((oi.notna() & sell.notna() & basis.notna()).sum()),
            "funded_bars": int(observed.sum()),
            "observation_plan": "extended" if events.sum() < 10 else "standard",
        }

        def value(
            i: int, side: int, delay: int = 0
        ) -> tuple[float, float, float, float] | None:
            a = i + 1 + wait + delay
            b = a + HOLD
            if (
                b >= len(f)
                or not valid[a : b + 1].all()
                or not observed[a:b].all()
                or index[a] < end - REPEAT <= index[b]
            ):
                return None
            drag = trade_drag(cost, prices[a], prices[b])
            move = side * (prices[b] / prices[a] - 1)
            funding = -side * float(charges[a:b].sum())
            return move + funding - drag, move + funding - 2 * drag, move, funding

        def pair(
            name: str,
            i: int,
            side: int,
            control: int,
            j: int | None = None,
            delay: int = 0,
        ) -> None:
            a = value(i, side, delay) if side else (0.0,) * 4
            b = value(i if j is None else j, control, delay) if control else (0.0,) * 4
            if a is None or b is None or not all(math.isfinite(x) for x in (*a, *b)):
                gaps[name] += 1
                return
            sample = (
                "paper"
                if paper
                else "repeat"
                if index[i + 1 + delay] >= end - REPEAT
                else "fit"
            )
            results[name, sample].append(
                (asset, index[i].strftime("%G-%V"), np.subtract(a, b) * 10000)
            )

        if btc in panel:
            market = moves[btc].shift()
            features = pd.concat(
                [ret.shift() / vol, vol, market / vol, liquidity], axis=1
            ).to_numpy()
            controls, plain = [], []
            previous = -HOLD
            for i in np.flatnonzero(shock):
                if (
                    i < PANEL_WARMUP
                    or i - previous < HOLD
                    or not np.isfinite(features[i]).all()
                ):
                    continue
                previous = i
                if events.iloc[i]:
                    for name, pool in (("unwind", controls), ("shock_control", plain)):
                        matches = [
                            j
                            for j in pool
                            if HOLD + 2 <= i - j <= 360
                            and index[j].hour == index[i].hour
                            and (index[j] >= end - REPEAT) == (index[i] >= end - REPEAT)
                            and np.all(
                                abs(features[i] - features[j])
                                <= [1.5, vol.iloc[i] * 0.5, 1.5, 1.0]
                            )
                        ]
                        if matches:
                            j = min(
                                matches,
                                key=lambda j: sum(abs(features[i] - features[j])),
                            )
                            pool.remove(j)
                            pair(name, i, 1, 1, j)
                            pair(name + "_delay", i, 1, 1, j, 1)
                        else:
                            gaps[name + "_unmatched"] += 1
                elif pressure.iloc[i] and oi.iloc[i] > 0:
                    controls.append(i)
                if not events.iloc[i]:
                    plain.append(i)

        if asset not in (btc, eth) and btc in panel and eth in panel:
            peers = week.drop(columns=[btc, eth, asset])
            breadth = peers.gt(0).sum(axis=1) / peers.count(axis=1).where(
                peers.count(axis=1) >= 2
            )
            group = pd.Series(np.nan, index=index)
            if asset in sectors:
                same = sectors.reindex(columns=peers.columns).eq(sectors[asset], axis=0)
                subset = peers.where(same & sectors[asset].notna().to_numpy()[:, None])
                group = subset.gt(0).sum(axis=1) / subset.count(axis=1).where(
                    subset.count(axis=1) >= 2
                )
            score = residual(ret, moves[btc], moves[eth]).rolling(42).sum().shift()
            ready = (
                score.notna()
                & week[asset].notna()
                & week[btc].notna()
                & (((score > 0) & (breadth >= 0.6)) | ((score < 0) & (breadth <= 0.4)))
            )
            for i in np.flatnonzero(ready & (index.hour == 20)):
                if i < PANEL_WARMUP:
                    continue
                side = int(np.sign(score.iloc[i]))
                relative = int(np.sign(week[asset].iloc[i] - week[btc].iloc[i]))
                trend = int(np.sign(week[asset].iloc[i]))
                if relative and trend:
                    pair("rotation", i, side, relative)
                    pair("trend_control", i, side, trend)
                    pair("rotation_delay", i, side, relative, delay=1)
                    if np.isfinite(group.iloc[i]):
                        confirmed = (
                            group.iloc[i] >= 0.6 if side > 0 else group.iloc[i] <= 0.4
                        )
                        pair("sector_breadth", i, side if confirmed else 0, side)

        # Optional fields are explicit as-of observations, never indicated funding.
        iv = _column(f, "iv_btc" if asset == btc else "iv_eth").shift()
        high_iv = iv.shift().rolling(120).quantile(0.8)
        high_rv = vol.shift().rolling(120).quantile(0.8)
        for i in np.flatnonzero(week[asset].notna() & (index.hour == 20)):
            if i < PANEL_WARMUP:
                continue
            side = int(np.sign(week[asset].iloc[i]))
            if asset in (btc, eth) and all(
                np.isfinite(x.iloc[i]) for x in (vol, high_rv, iv, high_iv)
            ):
                control = side if vol.iloc[i] < high_rv.iloc[i] else 0
                pair(
                    "volatility",
                    i,
                    control if iv.iloc[i] < high_iv.iloc[i] else 0,
                    control,
                )
            if "venue_received_at" not in f:
                continue
            row = f.iloc[i]
            at = pd.to_datetime(row.venue_received_at, utc=True, errors="coerce")
            if not index[i] <= at <= index[i] + (1 + wait) * BAR:
                continue
            fields = [
                "hl_premium",
                "basis",
                "hl_oi_change_8h",
                "binance_oi_change_8h",
                "hl_settled_8h",
                "binance_settled_8h",
            ]
            if all(
                pd.notna(row.get(k)) and math.isfinite(float(row[k])) for k in fields
            ):
                a, b, c, d, e, g = (float(row[k]) for k in fields)
                carry = -int(np.sign(e - g))
                candidate = carry if (a - b) * carry < 0 and c > d else 0
                pair("crowding", i, candidate, -int(np.sign(a)) if c > 0 else 0)
                pair("carry_control", i, candidate, carry)
                if pd.notna(row.get("liquidation_burst")) and row.liquidation_burst in (
                    0,
                    1,
                ):
                    pair(
                        "liquidation_confirmation",
                        i,
                        candidate if row.liquidation_burst else 0,
                        candidate,
                    )
    comparisons = []
    for (name, sample), rows in sorted(results.items()):
        totals = sum(x for _, _, x in rows)
        assets, weeks = Counter(), Counter()
        for key, week_id, x in rows:
            assets[key] += float(x[0])
            weeks[week_id] += float(x[0])
        comparisons.append(
            dict(
                name=name,
                sample=sample,
                pairs=len(rows),
                weeks=len(weeks),
                assets=len(assets),
                mean_delta_bps=float(totals[0] / len(rows)),
                double_cost_bps=float(totals[1] / len(rows)),
                price_bps=float(totals[2] / len(rows)),
                funding_bps=float(totals[3] / len(rows)),
                leave_asset_out_bps={
                    k: float(totals[0] - v) for k, v in assets.items()
                },
                without_best_week_bps=float(totals[0] - max(weeks.values())),
                status="insufficient"
                if len(weeks) < 10 or len(assets) < 3
                else "requires_forward_replay",
            )
        )
    return dict(
        version=1,
        scope="paper" if paper else "selection_only",
        end_exclusive=end.isoformat(),
        rules=RULES,
        coverage=coverage,
        comparisons=comparisons,
        gaps=dict(gaps),
        fee_bps=fee,
        slippage_bps=slip,
        holding_bars=HOLD,
        pending=sorted(set(RULES) - {r["name"] for r in comparisons}),
    )
