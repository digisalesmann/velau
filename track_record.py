"""The public track record: what the trend strategy has done, live and in
the backtest, for people deciding whether to subscribe.

Shown by GET /track-record (web page), GET /track-record.json (the app's
Track Record screen) and nothing else. Rules, so it stays honest:

  - Every live signal since the strategy went live is included, winners and
    losers. The only positions left out are ones a user closed by hand
    (exit_reason 'manual' from the app, 'deriv_manual' on Deriv), because the
    bot didn't decide those exits.
  - Results are per signal, as a % of an account at the default 1% risk:
    a signal's R is the sum of its positions' P&L over the sum of their risk,
    across every account that took it, so no account's balance or identity
    shows. Live and backtest use the same unit, so they can sit side by side.
  - The backtest (track_record_backtest.py, made by
    scripts/gen_track_record.py) is always labelled as simulated, and its
    losing months and years are shown as they are.
"""
import time
from collections import defaultdict
from datetime import datetime, timezone

import database as db
import track_record_backtest as bt

LIVE_FROM = "2026-10-19"   # first live 4H trend signal (core/trend_strategy.py)
LIVE_FROM_EPOCH = int(datetime(2026, 10, 19, tzinfo=timezone.utc).timestamp())
RISK_PCT = 1.0             # live default risk per signal, as in the backtest
USER_CLOSED = ("manual", "deriv_manual")
CACHE_TTL = 600

_cache: dict = {"at": 0.0, "data": None}


def _month(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m")


def _day(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def _stats(monthly: dict[str, float]) -> dict:
    """Compounded totals from monthly % returns, in month order."""
    eq, peak, worst_dd, curve = 1.0, 1.0, 0.0, []
    years: dict[str, float] = defaultdict(lambda: 1.0)
    for m, r in monthly.items():
        eq *= 1 + r / 100
        peak = max(peak, eq)
        worst_dd = max(worst_dd, 1 - eq / peak)
        years[m[:4]] *= 1 + r / 100
        curve.append({"m": m, "v": round((eq - 1) * 100, 2)})
    n = len(monthly)
    yearly = {y: round((v - 1) * 100, 1) for y, v in years.items()}
    return {
        "total_pct": round((eq - 1) * 100, 1),
        "per_year_pct": round((eq ** (12 / n) - 1) * 100, 1) if n else 0.0,
        "worst_drop_pct": round(-worst_dd * 100, 1),
        "months": n,
        "losing_months": sum(r < 0 for r in monthly.values()),
        "yearly": yearly,
        "losing_years": sum(v < 0 for v in yearly.values()),
        "best_month_pct": round(max(monthly.values()), 1) if monthly else 0.0,
        "worst_month_pct": round(min(monthly.values()), 1) if monthly else 0.0,
        "curve": curve,
    }


def _signals(rows: list[dict]) -> list[dict]:
    """Closed bot positions grouped into signals (same 4H bar, same side)."""
    groups: dict[tuple, dict] = {}
    for p in rows:
        if p.get("status") != "closed" or p.get("pnl") is None or (p.get("exit_reason") in USER_CLOSED):
            continue
        risk = float(p.get("risk") or 0)
        if risk <= 0:
            continue
        side = "short" if str(p["sleeve"]).startswith("S") else "long"
        g = groups.setdefault((int(p["entry_bar_epoch"]), side),
                              {"pnl": 0.0, "risk": 0.0, "closed": 0, "open_at": int(p["entry_bar_epoch"])})
        g["pnl"] += float(p["pnl"])
        g["risk"] += risk
        g["closed"] = max(g["closed"], int(p["closed_at"] or 0))
    out = []
    for (bar, side), g in groups.items():
        r = g["pnl"] / g["risk"]
        out.append({"opened": _day(bar), "closed": _day(g["closed"]), "closed_epoch": g["closed"],
                    "side": side, "result_pct": round(r * RISK_PCT, 2)})
    return sorted(out, key=lambda s: s["closed_epoch"])


def _live(rows: list[dict], open_rows: list[dict]) -> dict:
    sigs = _signals(rows)
    monthly: dict[str, float] = {}
    eq_by_month: dict[str, float] = {}
    eq, peak, worst = 1.0, 1.0, 0.0
    for s in sigs:                       # compounded in the order they closed
        eq *= 1 + s["result_pct"] / 100
        peak = max(peak, eq)
        worst = max(worst, 1 - eq / peak)   # signal by signal, not month to month
        eq_by_month[_month(s["closed_epoch"])] = eq
    prev = 1.0
    if sigs:
        first, last = _month(LIVE_FROM_EPOCH), _month(int(time.time()))
        y, mo = int(first[:4]), int(first[5:])
        while f"{y:04d}-{mo:02d}" <= last:
            m = f"{y:04d}-{mo:02d}"
            end = eq_by_month.get(m, prev)
            monthly[m] = round((end / prev - 1) * 100, 2)
            prev = end
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    wins = [s for s in sigs if s["result_pct"] > 0]
    losses = [s for s in sigs if s["result_pct"] <= 0]
    open_signals = {(int(p["entry_bar_epoch"]), str(p["sleeve"])[:1]) for p in open_rows}
    return {
        "from": LIVE_FROM,
        "signals": len(sigs),
        "wins": len(wins),
        "avg_win_pct": round(sum(s["result_pct"] for s in wins) / len(wins), 2) if wins else 0.0,
        "avg_loss_pct": round(sum(s["result_pct"] for s in losses) / len(losses), 2) if losses else 0.0,
        "open_signals": len(open_signals),
        "monthly": monthly,
        "recent": [{k: v for k, v in s.items() if k != "closed_epoch"} for s in reversed(sigs[-20:])],
        # Every closed signal, oldest first: the website's monthly reports group these by closing month.
        "history": [{k: v for k, v in s.items() if k != "closed_epoch"} for s in sigs],
        **({k: v for k, v in _stats(monthly).items() if k not in ("yearly", "losing_years", "per_year_pct")} if monthly else {}),
        "worst_drop_pct": round(-worst * 100, 2) + 0.0,
    }


def _backtest() -> dict:
    s = _stats(bt.BACKTEST_MONTHLY)
    return {
        "from": bt.BACKTEST_FROM,
        "to": bt.BACKTEST_TO,
        "risk_pct": bt.BACKTEST_RISK_PCT,
        "trades": bt.BACKTEST_TRADES,
        "win_rate_pct": round(bt.BACKTEST_WINS / bt.BACKTEST_TRADES * 100, 1),
        **s,
        "worst_drop_pct": bt.BACKTEST_WORST_DROP_PCT,
    }


def build(rows: list[dict] | None = None, open_rows: list[dict] | None = None) -> dict:
    if rows is None:
        rows = db.fetchall("SELECT sleeve, entry_bar_epoch, risk, pnl, status, closed_at, exit_reason "
                           "FROM trend_positions WHERE status = 'closed' AND entry_bar_epoch >= ?",
                           (LIVE_FROM_EPOCH,))
    if open_rows is None:
        open_rows = db.fetchall("SELECT sleeve, entry_bar_epoch FROM trend_positions WHERE status = 'open'")
    return {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "risk_pct": RISK_PCT,
        "live": _live(rows, open_rows),
        "backtest": _backtest(),
    }


def get() -> dict:
    """Cached for CACHE_TTL: it's public and doesn't change between trades."""
    if _cache["data"] is None or time.time() - _cache["at"] > CACHE_TTL:
        _cache["data"] = build()
        _cache["at"] = time.time()
    return _cache["data"]
