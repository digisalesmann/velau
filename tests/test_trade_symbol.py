# Trade results are labelled with the instrument actually traded (gold), and
# the one-time relabel only touches results from after the switch to gold.

import os
import uuid

os.environ.pop("DATABASE_URL", None)

import database as db
from core.strategy_engine import XAUMasterStrategy


def _row(cid, user):
    return db.fetchone("SELECT symbol FROM trade_results WHERE contract_id = ? AND username = ?", (cid, user))


def test_new_results_are_gold(monkeypatch):
    u = f"sym-{uuid.uuid4().hex[:8]}"
    cid = uuid.uuid4().hex
    XAUMasterStrategy.save_trade_result(None, cid, True, 12.5, username=u)
    assert _row(cid, u)["symbol"] == "frxXAUUSD"


def test_relabel_only_after_gold_switch():
    u = f"sym-{uuid.uuid4().hex[:8]}"
    old, new = uuid.uuid4().hex, uuid.uuid4().hex
    db.execute("INSERT INTO trade_results (contract_id, won, pnl, symbol, username, timestamp) "
               "VALUES (?, ?, 1.0, '1HZ100V', ?, '2026-04-01 10:00:00')", (old, True, u))
    db.execute("INSERT INTO trade_results (contract_id, won, pnl, symbol, username, timestamp) "
               "VALUES (?, ?, 1.0, '1HZ100V', ?, '2026-11-25 12:18:00')", (new, True, u))
    with db.get_conn() as (conn, cur):
        db._relabel_gold_trade_results(cur, db._ph())
        db._relabel_gold_trade_results(cur, db._ph())          # idempotent
    assert _row(old, u)["symbol"] == "1HZ100V"                   # genuine Volatility 100 demo
    assert _row(new, u)["symbol"] == "frxXAUUSD"
