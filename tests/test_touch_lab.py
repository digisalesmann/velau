# core/touch_lab.py: research-only One Touch quote logging and demo forward
# test. It must never trade on a non-demo account and never raise into the bot.

import asyncio
import os
import time
import uuid

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
from core import touch_lab as tl
from user_models import create_access_token

client = TestClient(main.app)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    db.execute("DELETE FROM touch_lab_signals"); db.execute("DELETE FROM touch_lab_quotes")
    db.execute("DELETE FROM touch_lab_trades")
    monkeypatch.delenv("TOUCH_LAB_DEMO_TOKEN", raising=False)
    yield


def test_barrier_direction():
    assert tl.barrier_for(4000, 1, 0.08) == 4320.0
    assert tl.barrier_for(4000, -1, 0.08) == round(4000 / 1.08, 2)


def test_signal_recorded_once(monkeypatch):
    spawned = []
    monkeypatch.setattr(tl, "_spawn", lambda coro: (spawned.append(1), coro.close()))
    tl.on_signal(1790000000, 1, 4000.0)
    tl.on_signal(1790000000, 1, 4000.0)            # same bar again (restart)
    assert len(spawned) == 1 and db.touch_lab_get_signal(1790000000)["side"] == 1


def test_hooks_never_raise(monkeypatch):
    monkeypatch.setattr(db, "touch_lab_add_signal", lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    tl.on_signal(1, 1, 1.0)                        # swallowed
    tl.tick()                                      # no running loop: swallowed too


def _fake_quotes(n_ok=12, error_first=False):
    async def fake(reqs):
        if error_first:
            return [{"error": {"message": "This market is presently closed."}}]
        out = []
        for i, r in enumerate(reqs):
            out.append({"proposal": {"ask_price": 10, "payout": 25.0, "spot": 4000.0}} if i < n_ok
                       else {"error": {"message": "nope"}})
        return out
    return fake


def test_quotes_logged_for_signal(monkeypatch):
    monkeypatch.setattr(tl, "_public_proposals", _fake_quotes())
    spot = asyncio.run(tl._log_quotes(1790000000, -1, 4000.0))
    rows = db.touch_lab_recent_quotes(100)
    assert spot == 4000.0 and len(rows) == len(tl.QUOTE_GRID)
    assert all(r["payout"] == 25.0 and r["side"] == -1 for r in rows)


def test_market_closed_means_retry_later(monkeypatch):
    monkeypatch.setattr(tl, "_public_proposals", _fake_quotes(error_first=True))
    db.touch_lab_add_signal(1790000000, 1, 4000.0)
    asyncio.run(tl._process_signal(1790000000))
    sig = db.touch_lab_get_signal(1790000000)
    assert sig["quoted_at"] is None
    assert [s["bar_epoch"] for s in db.touch_lab_unfinished_signals()] == [1790000000]


class FakeWS:
    def __init__(self, holiday=False, fail_on=None):
        self.sent, self.holiday, self.fail_on, self.n = [], holiday, fail_on, 0
    async def send(self, m):
        self.sent.append(m)


class FakeSvc:
    def __init__(self, account_type="demo", holiday=False, fail_on=None, poc=None):
        self.account_type, self.ws, self.closed, self.poc = account_type, FakeWS(holiday, fail_on), False, poc or {}
    async def authenticate(self): pass
    async def get_account_info(self):
        return {"account_id": "VRTC1" if self.account_type == "demo" else "CR1", "account_type": self.account_type}
    async def _wait_for(self, kind, timeout=20.0):
        last = self.ws.sent[-1]
        if kind == "proposal":
            if self.ws.holiday and last["duration"] in (14, 28):
                return {"error": {"message": "The contract must expire on a trading day."}}
            if self.ws.fail_on and last["duration"] == self.ws.fail_on:
                return {"error": {"message": "Barrier too far"}}
            return {"proposal": {"id": f"p{len(self.ws.sent)}", "spot": 4001.0, "payout": 50.0}}
        self.ws.n += 1
        return {"buy": {"contract_id": 1000 + self.ws.n, "buy_price": 10.0, "payout": 50.0}}
    async def get_contract(self, cid):
        return self.poc.get(str(cid), {"is_sold": 0})
    async def close(self): self.closed = True


def _with_service(monkeypatch, svc):
    import brokers.deriv_trading_service as dts
    monkeypatch.setenv("TOUCH_LAB_DEMO_TOKEN", "demo-token")
    monkeypatch.setattr(dts, "DerivTradingService", lambda **kw: svc)


def test_refuses_real_account(monkeypatch):
    svc = FakeSvc(account_type="real")
    _with_service(monkeypatch, svc)
    db.touch_lab_add_signal(1790000000, 1, 4000.0)
    assert asyncio.run(tl._buy_demo(1790000000, 1)) is False
    assert svc.ws.sent == [] and db.touch_lab_trades() == [] and svc.closed


def test_demo_buys_each_candidate_once(monkeypatch):
    svc = FakeSvc()
    _with_service(monkeypatch, svc)
    db.touch_lab_add_signal(1790000000, -1, 4000.0)
    assert asyncio.run(tl._buy_demo(1790000000, -1)) is True
    trades = db.touch_lab_trades()
    assert len(trades) == len(tl.TRADE_GRID)
    assert all(t["barrier"] < 4000 for t in trades)                    # SELL: barrier below
    assert asyncio.run(tl._buy_demo(1790000000, -1)) is True           # nothing bought twice
    assert len(db.touch_lab_trades()) == len(tl.TRADE_GRID)


def test_holiday_expiry_shifts_a_day(monkeypatch):
    svc = FakeSvc(holiday=True)
    _with_service(monkeypatch, svc)
    db.touch_lab_add_signal(1790000000, 1, 4000.0)
    assert asyncio.run(tl._buy_demo(1790000000, 1)) is True
    durations = [m["duration"] for m in svc.ws.sent if "proposal" in m]
    assert 15 in durations and 29 in durations


def test_partial_failure_keeps_the_rest(monkeypatch):
    svc = FakeSvc(fail_on=28)
    _with_service(monkeypatch, svc)
    db.touch_lab_add_signal(1790000000, 1, 4000.0)
    assert asyncio.run(tl._buy_demo(1790000000, 1)) is False
    assert sorted({t["days"] for t in db.touch_lab_trades()}) == [14]
    assert "28d" in db.touch_lab_get_signal(1790000000)["note"]


def test_housekeeping_settles_and_gives_up(monkeypatch):
    svc = FakeSvc(poc={"1001": {"is_sold": 1, "status": "won", "profit": 40.0},
                       "1002": {"is_sold": 1, "status": "lost", "profit": -10.0}})
    _with_service(monkeypatch, svc)
    monkeypatch.setattr(tl, "_public_proposals", _fake_quotes(error_first=True))
    db.touch_lab_save_trade(1790000000, 14, 0.08, "1001", 4320, 4000, 10, 50, 0)
    db.touch_lab_save_trade(1790000000, 28, 0.08, "1002", 4320, 4000, 10, 50, 0)
    db.touch_lab_add_signal(int(time.time()) - 4 * 86400, 1, 4000.0)   # too old to retry
    asyncio.run(tl._housekeeping())
    st = {t["contract_id"]: (t["status"], t["profit"]) for t in db.touch_lab_trades()}
    assert st == {"1001": ("won", 40.0), "1002": ("lost", -10.0)}
    assert db.touch_lab_unfinished_signals() == []
    rep = tl.report()
    s14 = next(r for r in rep["summary"] if r["contract"] == "ONETOUCH 14d 8%")
    assert s14["won"] == 1 and s14["hit_rate"] == 1.0 and s14["avg_payout_x"] == 5.0


def test_admin_endpoint():
    u = f"tl-{uuid.uuid4().hex[:6]}@example.com"; db.create_user(u, "x")
    h = {"Authorization": f"Bearer {create_access_token({'sub': u})}"}
    assert client.get("/admin/touch-lab", headers=h).status_code == 403
    db.set_admin(u, True)
    r = client.get("/admin/touch-lab", headers=h)
    assert r.status_code == 200 and r.json()["demo_enabled"] is False


def test_daily_snapshot_uses_tick_price_and_shifts_holidays(monkeypatch):
    """18 Dec 2026: the snapshot's 7-day probe expired on Christmas and was
    silently dropped. It now takes the price from ticks, and each holiday
    expiry is retried a day or two later."""
    seen = []
    async def spot(): return 3650.0
    async def fake(reqs):
        seen.extend(reqs)
        return [{"proposal": {"ask_price": 10, "payout": 20.0, "spot": 3650.0}} for _ in reqs]
    monkeypatch.setattr(tl, "_public_spot", spot)
    monkeypatch.setattr(tl, "_public_proposals", fake)
    assert asyncio.run(tl._log_quotes(None, 1, None)) == 3650.0
    assert all(isinstance(alts, list) and [a["duration"] for a in alts] == [alts[0]["duration"] + x for x in (0, 1, 2, 3)]
               for alts in seen)
    assert len(db.touch_lab_recent_quotes(100)) == len(tl.QUOTE_GRID)


def test_no_price_is_logged_not_silent(monkeypatch, caplog):
    async def spot(): return None
    monkeypatch.setattr(tl, "_public_spot", spot)
    with caplog.at_level("WARNING"):
        assert asyncio.run(tl._log_quotes(None, 1, None)) is None
    assert "no gold price" in caplog.text
