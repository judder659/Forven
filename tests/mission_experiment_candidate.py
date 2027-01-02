"""An already existing developer registration, seeded only in a disposable SQLite profile."""

import json
import sqlite3

from forven.research_missions import experiments


def seed_candidate(
    conn: sqlite3.Connection, *, strategy_id: str = "S00012", cutoff: str = "2025-01-01T00:00:00+00:00",
) -> str:
    origin = f"T{strategy_id[1:]}"
    idea = f"H{strategy_id[1:]}"
    conn.execute(
        """INSERT INTO hypotheses (id,title,market_thesis,mechanism,target_assets,target_timeframes,lane,source_type)
           VALUES (?,'Volume','Pullback','Activity','["BTC/USDT"]','["4h"]','research','test')""", (idea,),
    )
    conn.execute(
        """INSERT INTO strategies (id,name,type,runtime_type,symbol,timeframe,params,owner,status,stage,
                                   origin_task_id,origin_agent_id,hypothesis_id,created_at,updated_at)
           VALUES (?,'Rule','rule_engine','rule_engine','BTC/USDT','4h',?,'simulation-agent','quick_screen',
                   'quick_screen',?,'strategy-developer',?,'2025-02-01T00:00:00Z','2025-02-01T00:00:00Z')""",
        (strategy_id, json.dumps(experiments._rules()[0]), origin, idea),
    )
    task = conn.execute(
        """INSERT INTO agent_tasks (display_id,agent_id,type,status,source,strategy_id,input_data,created_at)
           VALUES (?,'strategy-developer','develop_candidate','done','user',?,'{}','2025-01-31T00:00:00Z')""",
        (origin, strategy_id),
    ).lastrowid
    conn.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES (?,?,'2025-02-01T00:00:00Z')",
        (f"forven:creation_selection_end:{task}", json.dumps(cutoff)),
    )
    return strategy_id
