import json
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel
from forven.api_domains import data as data_domain
from forven.api_security import require_operator_access
from forven.backtesting import register_backtesting_strategy
from forven.db import get_db

router = APIRouter(tags=["backtesting"], dependencies=[Depends(require_operator_access)])


# =============================================================================
# Datasets Endpoints
# =============================================================================

@router.get("/api/backtesting/datasets")
def get_backtesting_datasets(symbol: str = "", timeframe: str = ""):
    """List available backtesting datasets."""
    datasets = data_domain.get_datasets_stub()
    
    # Apply filters
    if symbol:
        symbol_filter = str(symbol).strip().upper()
        datasets = [
            d for d in datasets
            if symbol_filter in str(d.get("symbol", "")).upper()
        ]
    if timeframe:
        datasets = [d for d in datasets if d.get("timeframe", "").strip() == timeframe.strip()]
    
    return {"datasets": datasets}


@router.get("/api/backtesting/datasets/{symbol}/{timeframe}")
def get_backtesting_dataset_detail(symbol: str, timeframe: str):
    """Get detailed info about a specific dataset."""
    return data_domain.get_dataset_detail_stub(symbol, timeframe)


@router.delete("/api/backtesting/datasets/{symbol}/{timeframe}")
def delete_backtesting_dataset(symbol: str, timeframe: str):
    """Delete a dataset."""
    return data_domain.delete_dataset_stub(symbol, timeframe)


# =============================================================================
# Strategies Endpoints
# =============================================================================

@router.post("/api/backtesting/strategies")
def create_backtesting_strategy(
    name: str | None = Query(default=None),
    type: str = Query(default="backtest"),
    symbol: str = Query(default=""),
    timeframe: str = Query(default="1h"),
    hypothesis_id: str | None = Query(default=None),
    body: dict[str, Any] | None = Body(default=None),
):
    """Create a new backtesting strategy container (canonical Sxxxxx ID)."""
    data = body if isinstance(body, dict) else {}
    return register_backtesting_strategy(
        data, name=name, symbol=symbol, timeframe=timeframe, hypothesis_id=hypothesis_id,
    )


@router.get("/api/backtesting/strategies")
def list_backtesting_strategies():
    """List all backtesting strategies."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM strategies WHERE status IN ('gauntlet', 'backtesting', 'testing') ORDER BY updated_at DESC"
        ).fetchall()
    
    strategies = []
    for row in rows:
        strategies.append({
            "id": row["id"],
            "name": row["name"],
            "type": row["type"],
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "params": json.loads(row["params"]) if row["params"] else {},
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    
    return {"strategies": strategies}


@router.get("/api/backtesting/strategies/{strategy_id}")
def get_backtesting_strategy(strategy_id: str):
    """Get detail of a specific backtesting strategy."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()
    
    if not row:
        raise HTTPException(status_code=404, detail=f"Strategy not found: {strategy_id}")
    
    return {
        "id": row["id"],
        "name": row["name"],
        "type": row["type"],
        "symbol": row["symbol"],
        "timeframe": row["timeframe"],
        "params": json.loads(row["params"]) if row["params"] else {},
        "status": row["status"],
        "stage": row["stage"],
        "owner": row["owner"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@router.delete("/api/backtesting/strategies/{strategy_id}")
def delete_backtesting_strategy(strategy_id: str):
    """Delete a backtesting strategy."""
    with get_db() as conn:
        # Check if strategy exists
        row = conn.execute(
            "SELECT id FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail=f"Strategy not found: {strategy_id}")

        # Delete the strategy
        conn.execute(
            "DELETE FROM strategies WHERE id = ?",
            (strategy_id,),
        )

    return {"ok": True, "strategy_id": strategy_id, "deleted": True}


class BatchDeleteRequest(BaseModel):
    strategy_ids: list[str]


@router.post("/api/backtesting/strategies/batch-delete")
def batch_delete_strategies(req: BatchDeleteRequest):
    """Delete multiple strategies in a single transaction to avoid SQLite lock contention."""
    if not req.strategy_ids:
        return {"ok": True, "deleted": [], "not_found": []}

    with get_db() as conn:
        placeholders = ",".join("?" for _ in req.strategy_ids)
        existing = conn.execute(
            f"SELECT id FROM strategies WHERE id IN ({placeholders})",
            req.strategy_ids,
        ).fetchall()
        existing_ids = {row["id"] for row in existing}
        not_found = [sid for sid in req.strategy_ids if sid not in existing_ids]

        if existing_ids:
            placeholders = ",".join("?" for _ in existing_ids)
            conn.execute(
                f"DELETE FROM strategies WHERE id IN ({placeholders})",
                list(existing_ids),
            )

    return {"ok": True, "deleted": list(existing_ids), "not_found": not_found}
