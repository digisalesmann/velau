# Behaviour tests for core/trend_strategy.TrendTrader's live cycle, with
# Deriv, the database and the clock faked out.

import asyncio
import types

import numpy as np
import pandas as pd

import pytest

import core.trend_strategy as ts

H4, D1 = ts.GRAN_4H, ts.GRAN_1D


@pytest.fixture(autouse=True)
def _restore_patched_modules():
    """FakeDB.install() and _setup() replace functions on the real database
    module and on trend_strategy. Put them back after each test, so later
    test files (test_close_trade, test_subscription_cover) get the real ones."""
    saved_db = dict(vars(ts.db))
    saved_ts = {k: getattr(ts, k) for k in ("DerivTradingService", "time")}
    yield
    for k, v in saved_db.items():
        setattr(ts.db, k, v)
    for k, v in saved_ts.items():
        setattr(ts, k, v)
T0 = 1_780_000_000 - 1_780_000_000 % D1   # a UTC midnight


def _h4_frame(n=200, breakout=True, spot=None, breakdown=False):
    """Gently rising 4H bars; the last closed bar breaks above every prior
    high when `breakout`, or below every prior low when `breakdown`. A
    forming bar follows it, closing at `spot`."""
    rng = np.random.default_rng(1)
    close = 4000 + np.cumsum(rng.normal(0.3, 4, n))
    high, low = close + 3, close - 3
    if breakout:
        close[-1] = high[:-1].max() + 10
        high[-1] = close[-1] + 1
    if breakdown:
        close[-1] = low[:-1].min() - 10
        low[-1] = close[-1] - 1
    ep = T0 + np.arange(n) * H4
    df = pd.DataFrame({"epoch": ep, "open": close - 1, "high": high, "low": low, "close": close})
    forming = {"epoch": ep[-1] + H4, "open": close[-1], "high": close[-1],
               "low": close[-1], "close": close[-1] if spot is None else spot}
    return pd.concat([df, pd.DataFrame([forming])], ignore_index=True)


def _d1_frame(uptrend=True, end_epoch=None):
    days = 260
    ep = (end_epoch - end_epoch % D1) - np.arange(days, 0, -1) * D1
    close = np.linspace(3000, 4000, days) if uptrend else np.linspace(5000, 3500, days)
    return pd.DataFrame({"epoch": ep, "open": close, "high": close + 5, "low": close - 5, "close": close})


class FakeDeriv:
    orders, sold, pocs = [], [], {}

    def __init__(self, *a, **kw):
        pass

    async def authenticate(self):
        pass

    async def close(self):
        pass

    async def get_candles(self, symbol, count, granularity, end="latest"):
        if end != "latest":
            return []
        df = FakeDeriv.h4 if granularity == H4 else FakeDeriv.d1
        return df.to_dict("records")

    async def get_account_info(self):
        return {"balance": 1000.0}

    async def place_order(self, contract_type, amount, multiplier=None, stop_loss=None, take_profit=None, **kw):
        cid = f"C{len(FakeDeriv.orders) + 1}"
        FakeDeriv.orders.append({"type": contract_type, "stake": amount, "multiplier": multiplier,
                                 "stop_loss": stop_loss, "take_profit": take_profit, "cid": cid})
        return {"buy": {"contract_id": cid, "purchase_time": 0}}

    async def get_contract(self, cid):
        return FakeDeriv.pocs.get(cid, {"status": "open", "is_sold": 0, "profit": "0"})

    async def sell_contract(self, cid):
        FakeDeriv.sold.append(cid)
        FakeDeriv.pocs[cid] = {"status": "sold", "is_sold": 1, "profit": "-3.10"}
        return {"sold_for": 1.0}


class FakeDB:
    def __init__(self):
        self.rows = {}
        self.opening = {}
        self.latest_signal = None
        self.executed = {}
        self.skips = {}

    def install(self):
        ts.db.get_open_trend_positions = lambda u=None: [r for r in self.rows.values()
                                                         if r["status"] == "open" and (u is None or r["username"] == u)]
        ts.db.insert_trend_position = self.insert
        ts.db.close_trend_position = self.close
        ts.db.set_trend_trail = lambda cid, u, t: self.rows[cid].__setitem__("trail_stop", t)
        ts.db.get_last_trend_exit = lambda u, s: max([r["closed_at"] for r in self.rows.values()
                                                      if r["username"] == u and r["sleeve"] == s
                                                      and r["status"] == "closed"], default=None)
        ts.db.maybe_set_opening_balance = lambda u, b: self.opening.setdefault(u, b)
        ts.db.get_latest_trend_signal = lambda: self.latest_signal
        ts.db.update_signal_executed = lambda sid, ex: self.executed.__setitem__(sid, ex)
        ts.db.record_trend_entry_skip = lambda u, bar, reason, detail, at: \
            self.skips.__setitem__((u, bar), reason)
        self.snapshots = {}
        ts.db.record_trend_account_snapshot = lambda u, bar, virt, bal, risk, at: \
            self.snapshots.__setitem__((u, bar), (virt, bal, risk))

    def insert(self, cid, u, sleeve, bar, entry, sm, init, risk, stake, mult, opened):
        self.rows[cid] = dict(contract_id=cid, username=u, sleeve=sleeve, entry_bar_epoch=bar,
                              entry_price=entry, stop_mult=sm, initial_stop=init, trail_stop=None,
                              risk=risk, stake=stake, multiplier=mult, status="open", opened_at=opened)

    def close(self, cid, u, closed_at, pnl, reason):
        if self.rows[cid]["status"] != "open":
            return False
        self.rows[cid].update(status="closed", closed_at=closed_at, pnl=pnl, exit_reason=reason)
        return True


class FakeStrategy:
    def __init__(self):
        self.signals, self.settled = [], []

    def save_signal(self, *a, **kw):
        self.signals.append(a)
        return len(self.signals)                     # row id

    async def _settle_contract(self, cid, profit, username, max_losses, max_daily_pct=None):
        self.settled.append((cid, profit, username))
        self.daily_limits = getattr(self, "daily_limits", []) + [max_daily_pct]


USER = {"username": "alice", "deriv_token": "tok", "trade_account_type": "demo",
        "bot_enabled": True, "circuit_broken": False}


def _setup(h4, uptrend=True):
    FakeDeriv.orders, FakeDeriv.sold, FakeDeriv.pocs = [], [], {}
    FakeDeriv.h4 = h4
    now = int(h4["epoch"].iloc[-1]) + 600          # 10 min into the forming bar
    FakeDeriv.d1 = _d1_frame(uptrend, now)
    ts.DerivTradingService = FakeDeriv
    ts.time = types.SimpleNamespace(time=lambda: now)
    db = FakeDB(); db.install()
    strat = FakeStrategy()
    return ts.TrendTrader(strat), strat, db


def test_breakout_in_uptrend_opens_all_sleeves():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    sleeve_risk = round(1000.0 * 0.01 / ts.SLEEVES_PER_SIDE, 2)       # 1% of the $1,000 balance
    assert len(FakeDeriv.orders) == ts.SLEEVES_PER_SIDE
    for o in FakeDeriv.orders:
        assert o["type"] == "MULTUP"
        assert o["stop_loss"] == sleeve_risk
    # The 2 x ATR sleeves (in SLEEVES order) carry a take-profit at 2R; 3 x ATR ride the trail.
    tps = [o["take_profit"] for o in FakeDeriv.orders]
    longs = [s for s in ts.SLEEVES if s["side"] > 0]
    assert tps == [round(sleeve_risk * ts.TAKE_PROFIT_R, 2) if s["stop_mult"] == 2.0 else None for s in longs]
    assert len(db.rows) == ts.SLEEVES_PER_SIDE
    assert strat.signals[0][0] == "BUY"


def test_same_bar_never_entered_twice():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    trader2 = ts.TrendTrader(strat)                  # simulated restart: memory gone, DB kept
    asyncio.run(trader2.run_cycle(FakeDeriv(), [USER]))
    assert len(FakeDeriv.orders) == ts.SLEEVES_PER_SIDE


def test_downtrend_regime_blocks_entries():
    trader, strat, db = _setup(_h4_frame(), uptrend=False)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert FakeDeriv.orders == []
    assert strat.signals[0][0] == "NEUTRAL"


def test_trailing_stop_exit_sells_and_settles():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    # Price collapses below every sleeve's stop on the next cycle.
    FakeDeriv.h4 = _h4_frame(spot=3000.0)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert sorted(FakeDeriv.sold) == sorted(r["contract_id"] for r in db.rows.values())
    assert all(r["status"] == "closed" and r["exit_reason"] == "trailing_stop" for r in db.rows.values())
    assert len(strat.settled) == ts.SLEEVES_PER_SIDE and all(p < 0 for _, p, _ in strat.settled)


def test_deriv_side_close_is_recorded_without_selling():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    cid = next(iter(db.rows))
    FakeDeriv.pocs[cid] = {"status": None, "is_sold": 1, "profit": "-6.25",
                           "audit_details": {"contract_end": [{"name": "Exit Spot"}]}}
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert cid not in FakeDeriv.sold
    assert db.rows[cid]["exit_reason"] == "deriv_stop" and (cid, -6.25, "alice") in strat.settled


def test_paused_user_still_gets_exits_managed():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    paused = {**USER, "bot_enabled": False}
    FakeDeriv.h4 = _h4_frame(spot=3000.0)
    asyncio.run(trader.run_cycle(FakeDeriv(), [paused]))
    assert len(FakeDeriv.sold) == ts.SLEEVES_PER_SIDE


def test_breakdown_in_downtrend_opens_short_sleeves():
    trader, strat, db = _setup(_h4_frame(breakout=False, breakdown=True), uptrend=False)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert len(FakeDeriv.orders) == ts.SLEEVES_PER_SIDE
    assert all(o["type"] == "MULTDOWN" for o in FakeDeriv.orders)
    assert sum(o["take_profit"] is not None for o in FakeDeriv.orders) == 2
    assert all(r["sleeve"].startswith("S") for r in db.rows.values())
    # A short's stop sits ABOVE entry.
    assert all(r["initial_stop"] > r["entry_price"] for r in db.rows.values())
    assert strat.signals[0][0] == "SELL"


def test_breakdown_in_uptrend_is_ignored():
    trader, strat, db = _setup(_h4_frame(breakout=False, breakdown=True), uptrend=True)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert FakeDeriv.orders == []


def test_short_trailing_stop_exit_when_price_rises():
    trader, strat, db = _setup(_h4_frame(breakout=False, breakdown=True), uptrend=False)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    FakeDeriv.h4 = _h4_frame(breakout=False, breakdown=True, spot=6000.0)   # price jumps up
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert sorted(FakeDeriv.sold) == sorted(r["contract_id"] for r in db.rows.values())
    assert all(r["exit_reason"] == "trailing_stop" for r in db.rows.values())


def test_short_not_stopped_while_price_keeps_falling():
    trader, strat, db = _setup(_h4_frame(breakout=False, breakdown=True), uptrend=False)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    FakeDeriv.h4 = _h4_frame(breakout=False, breakdown=True, spot=3500.0)   # falls further
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert FakeDeriv.sold == []
    assert all(r["status"] == "open" for r in db.rows.values())


def test_exit_only_day_still_stamps_opening_balance_and_uses_3pct_limit():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))          # entries on "day 1"
    db.opening.clear()                                         # midnight reset
    FakeDeriv.h4 = _h4_frame(spot=3000.0)                      # day 2: exits only
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert db.opening.get("alice") == 1000.0, "daily loss limit needs the opening balance"
    assert strat.daily_limits and all(p == ts.TREND_MAX_DAILY_LOSS_PCT == 3.0 for p in strat.daily_limits)


def test_trend_risk_amount_is_1pct_capped():
    from position_sizing import trend_risk_amount
    assert trend_risk_amount(8247.18) == 82.47
    assert trend_risk_amount(1000) == 10.0
    assert trend_risk_amount(200000) == 500.0                  # $500 safety cap
    assert trend_risk_amount(0) == 0.0


def test_signal_records_bar_and_is_marked_executed():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    sig = strat.signals[0]
    assert sig[0] == "BUY" and sig[6]["bar_epoch"] == int(FakeDeriv.h4["epoch"].iloc[-2])
    assert db.executed == {1: True}


def test_restart_does_not_save_the_same_bars_signal_again():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    db.latest_signal = (1, strat.signals[0][6]["bar_epoch"])  # what the DB now holds
    restarted = ts.TrendTrader(strat)
    asyncio.run(restarted.run_cycle(FakeDeriv(), [USER]))
    assert len(strat.signals) == 1


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name} passed.")



# ── Per-user risk settings (Settings > Risk) ──────────────────────────────────

def test_user_without_settings_still_risks_1pct():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [{**USER, "risk_pct": None, "daily_loss_pct": None}]))
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(1000 * 0.01 / 4, 2)}


def test_user_risk_pct_sizes_the_positions():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [{**USER, "risk_pct": 2.5}]))
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(1000 * 0.025 / 4, 2)}


def test_high_risk_falls_back_to_2pct_below_500(monkeypatch):
    async def small_balance(self):
        return {"balance": 450.0}
    monkeypatch.setattr(FakeDeriv, "get_account_info", small_balance)
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [{**USER, "risk_pct": 3.0}]))
    assert FakeDeriv.orders, "should still trade, just at 2%"
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(450 * 0.02 / 4, 2)}


def test_invalid_stored_risk_uses_default():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [{**USER, "risk_pct": 9.0}]))
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(1000 * 0.01 / 4, 2)}


def test_user_daily_loss_limit_reaches_settlement():
    trader, strat, db = _setup(_h4_frame())
    u = {**USER, "daily_loss_pct": 3.5}
    asyncio.run(trader.run_cycle(FakeDeriv(), [u]))
    FakeDeriv.h4 = _h4_frame(spot=3000.0)                      # price collapses: exits
    asyncio.run(trader.run_cycle(FakeDeriv(), [u]))
    assert strat.daily_limits and all(p == 3.5 for p in strat.daily_limits)


# ── Demo practice balance ─────────────────────────────────────────────────────

def _with_account(monkeypatch, balance, account_id):
    async def info(self):
        return {"balance": balance, "account_id": account_id}
    monkeypatch.setattr(FakeDeriv, "get_account_info", info)


def test_demo_practice_balance_sizes_demo_trades(monkeypatch):
    _with_account(monkeypatch, 10_000.0, "VRTC123")
    trader, strat, db = _setup(_h4_frame())
    u = {**USER, "practice_balance": 300.0, "practice_anchor": 10_000.0}
    asyncio.run(trader.run_cycle(FakeDeriv(), [u]))
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(300 * 0.01 / 4, 2)}
    assert db.opening.get("alice") == 300.0          # daily limit measured on it too


def test_practice_balance_never_applies_to_a_real_account(monkeypatch):
    # Setting says demo, but the token had no demo account and Deriv
    # connected the REAL one: size on the real balance, not the practice one.
    _with_account(monkeypatch, 812.0, "CR555")
    trader, strat, db = _setup(_h4_frame())
    u = {**USER, "trade_account_type": "demo", "practice_balance": 10_000.0, "practice_anchor": 10_000.0}
    asyncio.run(trader.run_cycle(FakeDeriv(), [u]))
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(812 * 0.01 / 4, 2)}


def test_new_api_demo_account_uses_practice_balance(monkeypatch):
    async def info(self):
        return {"balance": 10_000.0, "account_id": "DOT94957369", "account_type": "demo"}
    monkeypatch.setattr(FakeDeriv, "get_account_info", info)
    trader, strat, db = _setup(_h4_frame())
    u = {**USER, "practice_balance": 300.0, "practice_anchor": 10_000.0}
    asyncio.run(trader.run_cycle(FakeDeriv(), [u]))
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(300 * 0.01 / 4, 2)}


def test_real_labelled_account_ignores_practice_balance(monkeypatch):
    async def info(self):
        return {"balance": 812.0, "account_id": "VRTC999", "account_type": "real"}
    monkeypatch.setattr(FakeDeriv, "get_account_info", info)
    trader, strat, db = _setup(_h4_frame())
    u = {**USER, "practice_balance": 10_000.0, "practice_anchor": 10_000.0}
    asyncio.run(trader.run_cycle(FakeDeriv(), [u]))
    assert {o["stop_loss"] for o in FakeDeriv.orders} == {round(812 * 0.01 / 4, 2)}


# ── Skip reasons (display only) ───────────────────────────────────────────────

def _bar(h4):
    return int(h4["epoch"].iloc[-2])               # last closed bar


def test_no_skip_recorded_when_trades_open():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert db.skips == {}


def test_skip_reason_already_in_trade():
    h4 = _h4_frame()
    trader, strat, db = _setup(h4)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    # The next bar breaks out again while every sleeve is still open.
    nxt = _h4_frame(n=201)
    FakeDeriv.h4 = nxt
    ts.time = types.SimpleNamespace(time=lambda: int(nxt["epoch"].iloc[-1]) + 600)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert len(FakeDeriv.orders) == ts.SLEEVES_PER_SIDE
    assert db.skips == {("alice", _bar(nxt)): "in_trade"}


def test_skip_reason_stopped_this_bar():
    h4 = _h4_frame()
    trader, strat, db = _setup(h4)
    for i, s in enumerate(x for x in ts.SLEEVES if x["side"] > 0):
        db.insert(f"old{i}", "alice", s["id"], _bar(h4) - 10 * H4, 3900, s["stop_mult"], 3800,
                  2.5, 3, 100, 0)
        db.close(f"old{i}", "alice", _bar(h4) + 60, -2.5, "trailing_stop")
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert FakeDeriv.orders == []
    assert db.skips == {("alice", _bar(h4)): "stopped_this_bar"}


def test_skip_reason_no_balance(monkeypatch):
    trader, strat, db = _setup(_h4_frame())
    async def broke(self):
        return {"balance": 0.0}
    monkeypatch.setattr(FakeDeriv, "get_account_info", broke)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert FakeDeriv.orders == []
    assert list(db.skips.values()) == ["no_balance"]


def test_skip_reason_low_balance(monkeypatch):
    trader, strat, db = _setup(_h4_frame())
    async def small(self):
        return {"balance": 40.0}
    monkeypatch.setattr(FakeDeriv, "get_account_info", small)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert FakeDeriv.orders == []
    assert list(db.skips.values()) == ["low_balance"]


def test_skip_reason_for_paused_and_unsubscribed_accounts():
    trader, strat, db = _setup(_h4_frame())
    users = [{**USER, "username": "p", "bot_enabled": False},
             {**USER, "username": "n", "has_access": False},
             {**USER, "username": "c", "circuit_broken": True}]
    asyncio.run(trader.run_cycle(FakeDeriv(), users))
    assert FakeDeriv.orders == []
    assert {u: r for (u, _), r in db.skips.items()} == {
        "p": "paused", "n": "no_subscription", "c": "loss_limit"}


def test_skip_reason_connection_error(monkeypatch):
    trader, strat, db = _setup(_h4_frame())
    async def fail(self):
        raise RuntimeError("token rejected")
    monkeypatch.setattr(FakeDeriv, "authenticate", fail)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert list(db.skips.values()) == ["error"]


def test_recording_failure_never_affects_trading():
    h4 = _h4_frame()
    trader, strat, db = _setup(h4)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    def boom(*a):
        raise RuntimeError("db down")
    ts.db.record_trend_entry_skip = boom
    nxt = _h4_frame(n=201)
    FakeDeriv.h4 = nxt
    ts.time = types.SimpleNamespace(time=lambda: int(nxt["epoch"].iloc[-1]) + 600)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))   # must not raise
    assert len(FakeDeriv.orders) == ts.SLEEVES_PER_SIDE


def test_account_snapshot_recorded_for_signal_bars():
    h4 = _h4_frame()
    trader, strat, db = _setup(h4)
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    # FakeDeriv reports no account type or id: treated as not virtual.
    assert db.snapshots == {("alice", _bar(h4)): (False, 1000.0, 1.0)}


def test_snapshot_failure_never_affects_trading():
    trader, strat, db = _setup(_h4_frame())
    def boom(*a):
        raise RuntimeError("db down")
    ts.db.record_trend_account_snapshot = boom
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert len(FakeDeriv.orders) == ts.SLEEVES_PER_SIDE



# ── Who closed it (real proposal_open_contract shapes, 2026-12-02) ───────────

_SL = {"stop_loss": {"order_amount": -21.02, "value": "3897.36"},
       "stop_out": {"order_amount": -27.09, "value": "3905.75"}}


def test_closed_by_deriv_stop_loss():
    # 20343926319: Deriv's stop loss.
    poc = {"status": None, "is_sold": 1, "profit": "-21.03", "exit_spot": "3897.36", "limit_order": _SL,
           "audit_details": {"contract_start": [], "contract_end": [{"name": "Exit Spot"}]}}
    assert ts.closed_by(poc) == "deriv_stop"


def test_closed_by_user_on_deriv():
    # Same shape as 21778877859 (a sell), but not sold by the bot.
    poc = {"status": "sold", "is_sold": 1, "profit": "-19.00", "exit_spot": "3520.18",
           "limit_order": {"stop_loss": {"order_amount": -22.54, "value": "3524.50"}},
           "audit_details": {"contract_start": []}}
    assert ts.closed_by(poc) == "deriv_manual"


def test_closed_by_sold_exactly_at_the_stop_counts_as_deriv():
    poc = {"status": "sold", "exit_spot": "3897.36", "limit_order": _SL, "audit_details": {}}
    assert ts.closed_by(poc) == "deriv_stop"


def test_user_close_on_deriv_is_recorded_and_settled():
    trader, strat, db = _setup(_h4_frame())
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    cid = next(iter(db.rows))
    FakeDeriv.pocs[cid] = {"status": "sold", "is_sold": 1, "profit": "4.10", "exit_spot": "4100",
                           "audit_details": {"contract_start": []}}
    asyncio.run(trader.run_cycle(FakeDeriv(), [USER]))
    assert cid not in FakeDeriv.sold
    assert db.rows[cid]["exit_reason"] == "deriv_manual" and (cid, 4.10, "alice") in strat.settled


def test_closed_by_take_profit():
    """Deriv closed a 2 x ATR sleeve at its take-profit: in profit, with a
    take_profit set, at its level (or without a "sold" status)."""
    poc = {"status": "won", "profit": 30.5, "exit_spot": 3550.0,
           "limit_order": {"take_profit": {"order_amount": 30.0, "value": 3550.0},
                           "stop_loss": {"order_amount": -15.0, "value": 3623.0}}}
    assert ts.closed_by(poc) == "take_profit"
    sold_at_tp = {**poc, "status": "sold"}
    assert ts.closed_by(sold_at_tp) == "take_profit"
    # Sold by the user on Deriv in profit, away from the target: still the user's close.
    by_hand = {**poc, "status": "sold", "exit_spot": 3580.0}
    assert ts.closed_by(by_hand) == "deriv_manual"
    # A take-profit is never claimed on a loss.
    assert ts.closed_by({**poc, "profit": -15.0}) != "take_profit"


def test_take_profit_sleeves():
    assert ts.TAKE_PROFIT_R == 2.0
    assert {s["id"] for s in ts.SLEEVES if s["take_profit_r"]} == {"L20x2", "L55x2", "S20x2", "S55x2"}

