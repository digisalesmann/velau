# Subscription cover (subscription_cover.py): Quiet Month Cover and Red Year
# Cover decisions, and the end-to-end check against a SQLite database.

import asyncio
import os
from datetime import datetime, timedelta, timezone

os.environ.pop("DATABASE_URL", None)

import database as db
import subscription_cover as sc

GOOD = {"connected": True, "bot_enabled": True, "is_virtual": False, "balance": 800.0}


# ── Quiet month ───────────────────────────────────────────────────────────────

def test_quiet_month_qualifies():
    assert sc.quiet_month([], [], GOOD) == (True, "no trade setups during the month")


def test_quiet_month_not_quiet():
    assert sc.quiet_month([123], [], GOOD)[0] is False
    assert sc.quiet_month([], [{"sleeve": "S20x2"}], GOOD)[0] is False


def test_quiet_month_account_conditions():
    assert sc.quiet_month([], [], None)[0] is False                       # unreadable
    assert sc.quiet_month([], [], {"connected": False})[0] is False
    assert sc.quiet_month([], [], {**GOOD, "bot_enabled": False})[0] is False
    assert sc.quiet_month([], [], {**GOOD, "is_virtual": True})[0] is False
    assert sc.quiet_month([], [], {**GOOD, "balance": 299.0})[0] is False
    assert sc.quiet_month([], [], {**GOOD, "balance": 300.0})[0] is True


# ── Red year ──────────────────────────────────────────────────────────────────

S, E = 1_000_000, 1_000_000 + 365 * 86400
BARS = [S + i * 14400 for i in range(1, 21)]
SNAP = {"is_virtual": False, "balance": 900.0, "risk_pct": 1.0}


def _closed(pnl, at=S + 5000, reason="trailing_stop"):
    return {"closed_at": at, "pnl": pnl, "exit_reason": reason}


def test_red_year_qualifies():
    ok, why = sc.red_year(BARS, {b: SNAP for b in BARS}, [_closed(-30), _closed(10)], S, E)
    assert ok and "-20.00" in why


def test_green_year_does_not():
    assert sc.red_year(BARS, {b: SNAP for b in BARS}, [_closed(-30), _closed(40)], S, E)[0] is False


def test_red_year_needs_coverage():
    snaps = {b: SNAP for b in BARS[:17]}                    # 85% < 90%
    assert sc.red_year(BARS, snaps, [_closed(-30)], S, E)[0] is False
    snaps = {b: SNAP for b in BARS[:18]}                    # 90%
    assert sc.red_year(BARS, snaps, [_closed(-30)], S, E)[0] is True


def test_red_year_snapshot_conditions():
    for bad in ({**SNAP, "is_virtual": True}, {**SNAP, "balance": 250.0}, {**SNAP, "risk_pct": 1.5}):
        snaps = {b: bad for b in BARS}
        assert sc.red_year(BARS, snaps, [_closed(-30)], S, E)[0] is False, bad


def test_red_year_manual_close_disqualifies():
    snaps = {b: SNAP for b in BARS}
    assert sc.red_year(BARS, snaps, [_closed(-30), _closed(-1, reason="manual")], S, E)[0] is False


def test_red_year_close_on_deriv_disqualifies():
    snaps = {b: SNAP for b in BARS}
    assert sc.red_year(BARS, snaps, [_closed(-30), _closed(-1, reason="deriv_manual")], S, E)[0] is False
    assert sc.red_year(BARS, snaps, [_closed(-30), _closed(-21, reason="deriv_stop")], S, E)[0] is True


def test_red_year_counts_only_trades_closed_in_the_year():
    snaps = {b: SNAP for b in BARS}
    outside = _closed(-100, at=E + 10)
    assert sc.red_year(BARS, snaps, [outside, _closed(5)], S, E)[0] is False


# ── End to end on SQLite ──────────────────────────────────────────────────────

def _reset():
    db.init_db()
    for t in ("subscriptions", "subscription_cover_awards", "signals", "trend_positions",
              "trend_account_snapshots"):
        db.execute("DELETE FROM signals WHERE reason = 'zz_cover'" if t == "signals"
                   else f"DELETE FROM {t} WHERE username LIKE ?", () if t == "signals" else ("zz_cover%",))


def _sub(user, plan, approved, price=59.96, pid=None):
    days = sc.PLAN_DAYS[plan]
    db.execute(
        "INSERT INTO subscriptions (username, plan, status, payment_id, price_usd, expires_at, reviewed_at) "
        "VALUES (?, ?, 'active', ?, ?, ?, ?)",
        (user, plan, pid or f"zz_{user}_{plan}_{approved:%Y%m%d}", price, approved + timedelta(days=days), approved))
    return db.fetchone("SELECT * FROM subscriptions WHERE payment_id = ?",
                       (pid or f"zz_{user}_{plan}_{approved:%Y%m%d}",))


def _run(now, monkeypatch, account=GOOD):
    sent = []
    async def state(u):
        return account
    monkeypatch.setattr(sc, "_account_state", state)
    monkeypatch.setattr(sc, "_notify", lambda u, k, d: sent.append((u, k, d)))
    n = asyncio.run(sc.run_once(now))
    return n, sent


def test_quiet_month_extends_once(monkeypatch):
    _reset()
    approved = datetime(2027, 1, 5, 10, 0)
    sub = _sub("zz_cover1", "monthly", approved)
    now = approved + timedelta(days=30, minutes=5)
    n, sent = _run(now, monkeypatch)
    assert n == 1 and sent == [("zz_cover1", "quiet_month", 15)]
    row = db.fetchone("SELECT expires_at FROM subscriptions WHERE id = ?", (sub["id"],))
    assert sc._naive(row["expires_at"]) == now + timedelta(days=15)
    assert db.get_active_subscription("zz_cover1") is not None
    # Never decided twice, and the free days don't earn more free days.
    n2, _ = _run(now + timedelta(days=15, minutes=5), monkeypatch)
    assert n2 == 0
    assert len(db.get_cover_awards("zz_cover1")) == 1


def test_month_with_a_signal_is_not_covered(monkeypatch):
    _reset()
    approved = datetime(2027, 1, 5, 10, 0)
    _sub("zz_cover2", "monthly", approved)
    bar = int((approved + timedelta(days=3)).replace(tzinfo=timezone.utc).timestamp())
    db.insert_signal("frxXAUUSD", "SELL", 3000, 0, "bearish", "zz_cover", 0,
                     features_json='{"bar_epoch": %d}' % bar)
    db.execute("UPDATE signals SET timestamp = ? WHERE features_json = ?",
               (approved + timedelta(days=3, hours=4), '{"bar_epoch": %d}' % bar))
    n, sent = _run(approved + timedelta(days=30, minutes=5), monkeypatch)
    assert n == 0 and sent == []
    award = db.get_cover_awards("zz_cover2")[0]
    assert award["days"] == 0 and "trade signal" in award["reason"]


def test_extends_the_renewed_subscription(monkeypatch):
    _reset()
    approved = datetime(2027, 1, 5, 10, 0)
    _sub("zz_cover3", "monthly", approved)
    renewed = _sub("zz_cover3", "monthly", approved + timedelta(days=29))
    n, _ = _run(approved + timedelta(days=30, minutes=5), monkeypatch)
    assert n == 1
    row = db.fetchone("SELECT expires_at FROM subscriptions WHERE id = ?", (renewed["id"],))
    assert sc._naive(row["expires_at"]) == approved + timedelta(days=29 + 30 + 15)


def test_old_periods_free_grants_and_lifetime_never_qualify(monkeypatch):
    _reset()
    _sub("zz_cover4", "monthly", datetime(2026, 11, 20))              # before COVER_START
    _sub("zz_cover5", "monthly", datetime(2027, 1, 5), price=0)       # admin grant
    n, sent = _run(datetime(2027, 2, 10), monkeypatch)
    assert n == 0 and sent == []


def test_demo_account_is_not_covered(monkeypatch):
    _reset()
    approved = datetime(2027, 1, 5, 10, 0)
    _sub("zz_cover6", "monthly", approved)
    n, _ = _run(approved + timedelta(days=30, minutes=5), monkeypatch,
                account={**GOOD, "is_virtual": True})
    assert n == 0
    assert db.get_cover_awards("zz_cover6")[0]["reason"] == "demo account"


def test_red_year_end_to_end(monkeypatch):
    _reset()
    approved = datetime(2027, 1, 5, 10, 0)
    _sub("zz_cover7", "yearly", approved, price=679.6)
    s_ep = int(approved.replace(tzinfo=timezone.utc).timestamp())
    for i in range(3):
        bar = s_ep + (i + 1) * 30 * 86400
        db.insert_signal("frxXAUUSD", "SELL", 3000, 0, "bearish", "zz_cover", 0,
                         features_json='{"bar_epoch": %d}' % bar)
        db.execute("UPDATE signals SET timestamp = ? WHERE features_json = ?",
                   (datetime.fromtimestamp(bar + 14400 + 120, timezone.utc).replace(tzinfo=None),
                    '{"bar_epoch": %d}' % bar))
        db.record_trend_account_snapshot("zz_cover7", bar, False, 900.0, 1.0, bar + 14400)
        cid = f"zz7_{i}"
        db.insert_trend_position(cid, "zz_cover7", "S20x2", bar, 3000, 2.0, 3020, 2.25, 3, 100,
                                 bar + 14400)
        db.close_trend_position(cid, "zz_cover7", bar + 3 * 86400, -2.25, "trailing_stop")
    now = approved + timedelta(days=365, minutes=5)
    n, sent = _run(now, monkeypatch)
    assert n == 1 and sent == [("zz_cover7", "red_year", 90)]
    assert sc._naive(db.get_active_subscription("zz_cover7")["expires_at"]) == now + timedelta(days=90)
