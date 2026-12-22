"""
core/touch_lab.py — research only: does Deriv's One Touch pricing make the
trend bot's breakout signals more profitable than Multipliers?

The Dec 2026 backtest (memory: project_one_touch_lead_2026-12) found that a
ONETOUCH bought at each BUY/SELL signal, with the barrier +8% away for 14 or
28 days, beat the live Multiplier strategy. Two things it could not check:
whether Deriv's payouts at signal time look like the 16 Dec 2026 quotes it
assumed, and whether real contracts settle as the history says. This module
measures both, without touching anyone's money:

1. Quote log. At every new BUY/SELL signal (and once a weekday at noon UTC)
   it asks Deriv's public, no-login endpoint for ONETOUCH prices on a grid of
   barriers and durations and stores them (touch_lab_quotes).
2. Demo forward test. If TOUCH_LAB_DEMO_TOKEN is set, it buys the candidate
   contracts on that token's DEMO account and records how they settle
   (touch_lab_trades). It verifies the connected account is a demo account
   before every buy and refuses otherwise: a token without a demo account
   would otherwise fall back to real money (brokers/deriv_ws.py).

Everything runs as background tasks with its own connections and catches
every error, so it can never delay or break the live bot's cycle.
"""
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone

import database as db

logger = logging.getLogger("TouchLab")

PUBLIC_WS = "wss://api.derivws.com/trading/v1/options/ws/public"
SYMBOL = "frxXAUUSD"
QUOTE_GRID = [(d, p) for d in (7, 14, 28) for p in (0.02, 0.03, 0.05, 0.08)]
TRADE_GRID = [(14, 0.08), (28, 0.08), (14, 0.05), (28, 0.05)]   # bought on demo at each signal
STAKE = float(os.getenv("TOUCH_LAB_STAKE", "10"))
PENDING_GIVE_UP = 3 * 86400        # a signal the market was closed for is retried this long
CHECK_EVERY = 1800                 # settlement / pending checks, seconds
DAILY_QUOTE_HOUR = 12              # UTC, weekdays

_tasks: set = set()
_last_check = 0.0
_last_daily = None


def _demo_token() -> str | None:
    return (os.getenv("TOUCH_LAB_DEMO_TOKEN") or "").strip() or None


def _spawn(coro):
    """Run in the background; keep a reference so it isn't garbage-collected."""
    try:
        t = asyncio.get_running_loop().create_task(coro)
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    except Exception as e:
        logger.warning(f"Touch lab could not start a task: {e}")


def barrier_for(spot: float, side: int, pct: float) -> float:
    """Absolute barrier pct away in the signal's direction (Deriv requires
    absolute barriers for contracts over 24 hours)."""
    return round(spot * (1 + pct), 2) if side > 0 else round(spot / (1 + pct), 2)


# ── Hooks called from the trend strategy (never raise) ────────────────────────

def on_signal(bar_epoch: int, side: int, price: float):
    """A new BUY (+1) or SELL (-1) signal bar. Recorded once; quotes and demo
    buys run in the background."""
    try:
        if db.touch_lab_add_signal(int(bar_epoch), int(side), float(price)):
            logger.info(f"🧪 Touch lab: signal {bar_epoch} side={side} recorded")
            _spawn(_process_signal(int(bar_epoch)))
    except Exception as e:
        logger.warning(f"Touch lab on_signal failed: {e}")


def tick():
    """Called every bot cycle: settle demo contracts, retry pending signals,
    take the weekday noon quote snapshot. Cheap unless something is due."""
    global _last_check, _last_daily
    try:
        now = time.time()
        today = datetime.now(timezone.utc)
        if (today.weekday() < 5 and today.hour == DAILY_QUOTE_HOUR and _last_daily != today.date()):
            _last_daily = today.date()
            _spawn(_log_quotes(None, 1, None))
        if now - _last_check >= CHECK_EVERY:
            _last_check = now
            _spawn(_housekeeping())
    except Exception as e:
        logger.warning(f"Touch lab tick failed: {e}")


# ── Work ───────────────────────────────────────────────────────────────────────

async def _process_signal(bar_epoch: int):
    try:
        sig = db.touch_lab_get_signal(bar_epoch)
        if not sig:
            return
        if not sig.get("quoted_at"):
            spot = await _log_quotes(bar_epoch, int(sig["side"]), float(sig["signal_price"]))
            if spot is not None:
                db.touch_lab_mark(bar_epoch, "quoted_at")
        sig = db.touch_lab_get_signal(bar_epoch)
        if sig.get("quoted_at") and not sig.get("traded_at") and _demo_token():
            if await _buy_demo(bar_epoch, int(sig["side"])):
                db.touch_lab_mark(bar_epoch, "traded_at")
    except Exception as e:
        logger.warning(f"Touch lab: signal {bar_epoch} not processed yet: {e}")
        db.touch_lab_note(bar_epoch, str(e)[:200])


def _holiday_error(r: dict) -> bool:
    return "trading day" in ((r.get("error") or {}).get("message") or "").lower()


async def _public_proposals(requests: list) -> list[dict]:
    """Send proposals one at a time on the public endpoint. Each item is a
    request, or a list of alternatives tried in order while Deriv says the
    expiry isn't a trading day (holidays). Too many errors in a row make
    Deriv close the socket, so stop if the very first item fails for any
    other reason (market closed, bad request)."""
    import websockets
    out = []
    async with websockets.connect(PUBLIC_WS, max_size=2 ** 22, open_timeout=20) as ws:
        for item in requests:
            for req in (item if isinstance(item, list) else [item]):
                await ws.send(json.dumps(req))
                while True:
                    r = json.loads(await asyncio.wait_for(ws.recv(), 20))
                    if r.get("msg_type") == "proposal" or "error" in r:
                        break
                await asyncio.sleep(0.4)
                if not _holiday_error(r):
                    break
            out.append(r)
            if "error" in r and len(out) == 1:
                break
    return out


async def _public_spot() -> float | None:
    """Latest gold price from the public tick feed (no contract, so holidays
    and expiries don't matter)."""
    import websockets
    async with websockets.connect(PUBLIC_WS, max_size=2 ** 20, open_timeout=20) as ws:
        await ws.send(json.dumps({"ticks_history": SYMBOL, "count": 1, "end": "latest", "style": "ticks"}))
        while True:
            r = json.loads(await asyncio.wait_for(ws.recv(), 20))
            if r.get("msg_type") == "history" or "error" in r:
                break
    prices = (r.get("history") or {}).get("prices") or []
    return float(prices[-1]) if prices else None


async def _log_quotes(bar_epoch: int | None, side: int, price: float | None) -> float | None:
    """Store the ONETOUCH price grid. Returns the spot Deriv quoted from, or
    None if nothing could be quoted (e.g. weekend)."""
    label = f"signal {bar_epoch}" if bar_epoch else "daily"
    try:
        base = {"proposal": 1, "amount": STAKE, "basis": "stake", "currency": "USD",
                "underlying_symbol": SYMBOL, "contract_type": "ONETOUCH", "duration_unit": "d"}
        # The barrier is set from the signal price; Deriv quotes from live spot.
        ref = price if price is not None else await _public_spot()
        if not ref:
            logger.warning(f"Touch lab: no gold price for {label} quotes")
            return None
        # A holiday expiry (e.g. 25 Dec, 1 Jan) is pushed to the next trading day (up to 3 days: a holiday Friday rolls to Monday).
        reqs = [[{**base, "duration": d + extra, "barrier": f"{barrier_for(ref, side, p):.2f}"} for extra in (0, 1, 2, 3)]
                for d, p in QUOTE_GRID]
        res = await _public_proposals(reqs)
        spot, rows = None, []
        for (d, p), r in zip(QUOTE_GRID, res):
            if "error" in r:
                rows.append((d, p, None, None, r["error"].get("message", "")[:120]))
                continue
            q = r["proposal"]
            spot = float(q.get("spot") or 0) or spot
            rows.append((d, p, float(q["ask_price"]), float(q["payout"]), None))
        db.touch_lab_save_quotes(bar_epoch, side, ref, spot, rows)
        ok = sum(1 for r in rows if r[2])
        if ok:
            logger.info(f"🧪 Touch lab: logged {ok}/{len(QUOTE_GRID)} quotes ({label})")
        else:
            first = next((r[4] for r in rows if r[4]), "no response")
            logger.warning(f"Touch lab: no quotes for {label}: {first}")
        return spot if ok else None
    except Exception as e:
        logger.warning(f"Touch lab quote logging failed ({label}): {e}")
        return None


async def _demo_service():
    """An authenticated service on the configured token, only if it is a demo
    account. Returns None otherwise (and never trades)."""
    from brokers.deriv_trading_service import DerivTradingService
    from practice import is_virtual
    svc = DerivTradingService(token=_demo_token(), account_type="demo", max_retries=2)
    await svc.authenticate()
    info = await svc.get_account_info()
    if not is_virtual(info.get("account_id"), info.get("account_type")):
        logger.error(f"🚫 Touch lab: TOUCH_LAB_DEMO_TOKEN connected to a non-demo account "
                     f"({info.get('account_type')}); no contracts bought")
        await svc.close()
        return None
    return svc


async def _buy_demo(bar_epoch: int, side: int) -> bool:
    svc = await _demo_service()
    if svc is None:
        return False
    try:
        bought, errors = 0, []
        sig = db.touch_lab_get_signal(bar_epoch)
        for days, pct in TRADE_GRID:
            if db.touch_lab_has_trade(bar_epoch, days, pct):
                bought += 1
                continue
            barrier = barrier_for(float(sig["signal_price"]), side, pct)
            try:
                # Expiry must be a trading day: a holiday pushes it up to 3 days (Friday holiday -> Monday).
                for extra in (0, 1, 2, 3):
                    await svc.ws.send({"proposal": 1, "amount": STAKE, "basis": "stake", "currency": "USD",
                                       "underlying_symbol": SYMBOL, "contract_type": "ONETOUCH",
                                       "duration": days + extra, "duration_unit": "d",
                                       "barrier": f"{barrier:.2f}"})
                    prop = await svc._wait_for("proposal", timeout=20.0)
                    msg = (prop.get("error") or {}).get("message", "")
                    if not prop.get("error") or "trading day" not in msg.lower():
                        break
                if prop.get("error"):
                    raise Exception(f"proposal: {msg}")
                q = prop["proposal"]
                await svc.ws.send({"buy": q["id"], "price": STAKE})
                res = await svc._wait_for("buy", timeout=20.0)
                if res.get("error"):
                    raise Exception(f"buy: {res['error'].get('message')}")
                b = res["buy"]
                db.touch_lab_save_trade(bar_epoch, days, pct, str(b.get("contract_id")), barrier,
                                        float(q.get("spot") or 0), float(b.get("buy_price") or STAKE),
                                        float(b.get("payout") or q.get("payout") or 0),
                                        int(time.time()) + (days + extra) * 86400)
                bought += 1
                logger.info(f"🧪 Touch lab: demo ONETOUCH {days}d {pct:.0%} bought ({b.get('contract_id')})")
            except Exception as e:
                errors.append(f"{days}d {pct:.0%}: {e}")
        if errors:
            db.touch_lab_note(bar_epoch, "; ".join(errors)[:200])
            logger.warning(f"Touch lab: demo buys incomplete for {bar_epoch}: {errors}")
        return bought == len(TRADE_GRID)
    finally:
        await svc.close()


async def _housekeeping():
    """Retry signals the market was closed for; settle open demo contracts."""
    try:
        now = int(time.time())
        for sig in db.touch_lab_unfinished_signals():
            if now - int(sig["bar_epoch"]) > PENDING_GIVE_UP:
                db.touch_lab_mark(int(sig["bar_epoch"]), "gave_up_at")
                continue
            await _process_signal(int(sig["bar_epoch"]))
        open_trades = db.touch_lab_open_trades()
        if not open_trades or not _demo_token():
            return
        svc = await _demo_service()
        if svc is None:
            return
        try:
            for t in open_trades:
                try:
                    poc = await svc.get_contract(t["contract_id"])
                except Exception as e:
                    logger.warning(f"Touch lab: could not read {t['contract_id']}: {e}")
                    continue
                if poc.get("is_sold") or poc.get("status") in ("won", "lost"):
                    profit = float(poc.get("profit") or 0)
                    db.touch_lab_settle(t["id"], "won" if profit > 0 else "lost", profit)
                    logger.info(f"🧪 Touch lab: {t['contract_id']} settled {profit:+.2f}")
        finally:
            await svc.close()
    except Exception as e:
        logger.warning(f"Touch lab housekeeping failed: {e}")


# ── Report (admin) ─────────────────────────────────────────────────────────────

BACKTEST = {  # what the Dec 2026 backtest assumed, for comparison
    (14, 0.08): {"payout": 5.19, "hit": 0.34}, (28, 0.08): {"payout": 2.90, "hit": 0.53},
    (14, 0.05): {"payout": 2.47, "hit": 0.52}, (28, 0.05): {"payout": 1.78, "hit": 0.66},
}


def report() -> dict:
    trades = db.touch_lab_trades()
    by = {}
    for t in trades:
        k = (int(t["days"]), round(float(t["pct"]), 4))
        s = by.setdefault(k, {"bought": 0, "settled": 0, "won": 0, "staked": 0.0, "profit": 0.0, "payouts": []})
        s["bought"] += 1
        s["payouts"].append(float(t["payout"]) / float(t["stake"]) if float(t["stake"] or 0) else 0)
        if t["status"] in ("won", "lost"):
            s["settled"] += 1; s["won"] += t["status"] == "won"
            s["staked"] += float(t["stake"]); s["profit"] += float(t["profit"] or 0)
    summary = []
    for (d, p), s in sorted(by.items()):
        bt = BACKTEST.get((d, p), {})
        summary.append({
            "contract": f"ONETOUCH {d}d {p:.0%}", "bought": s["bought"], "settled": s["settled"],
            "won": s["won"], "hit_rate": round(s["won"] / s["settled"], 3) if s["settled"] else None,
            "avg_payout_x": round(sum(s["payouts"]) / len(s["payouts"]), 2) if s["payouts"] else None,
            "profit_per_1": round(s["profit"] / s["staked"], 3) if s["staked"] else None,
            "backtest_payout_x": bt.get("payout"), "backtest_hit_rate": bt.get("hit"),
        })
    return {"demo_enabled": bool(_demo_token()), "summary": summary,
            "signals": db.touch_lab_signals(), "recent_quotes": db.touch_lab_recent_quotes(60),
            "trades": trades}
