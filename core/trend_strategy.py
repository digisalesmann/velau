"""
core/trend_strategy.py — 4H trend-following on XAU/USD via Deriv Multipliers.

Replaces the 15-minute Rise/Fall confluence strategy, which lost money in 10
of the 11 years 2016-2026 when backtested on 10+ years of 1-minute history,
and lost 25.7% of everything it staked across 103 demo trades in Jul-Aug 2026.

The rules here are exactly the ones validated in backtest/trend_candidate.py
(run with --regime), and tests/test_trend_parity.py replays these functions
over the same history to confirm they take the same trades:

  8 independent sleeves: 4 long + 4 short, lookback 20/55 bars x stop 2/3 ATR
  (short sleeves mirror the long rules below: breakdown below the lowest
  low, stacked-DOWN averages, stop above price trailed down)
  Entry   a completed 4H candle closes above the highest high of the previous
          `lookback` candles, AND on the previous day's daily close the moving
          averages are stacked: close > 50-day SMA > 200-day SMA (regime
          filter; trades only when gold's short and long-term trends are up).
  Stop    stop_mult x ATR(14) below entry (capped at 0.75% of price, the
          widest Deriv Multipliers allow with a safety margin), then trailed
          the same distance below each completed 4H close; it only moves up.
  Exit    price trades at or below the trailing stop, or 360 bars (60 days).
  Size    a signal risks 1% of the balance (capped at $500,
          position_sizing.trend_risk_amount), split across its side's 4
          sleeves, each as a dollar stop_loss on a Multiplier with no
          take-profit. New trades stop for the day once realised losses
          reach 3% of the day's opening balance (TREND_MAX_DAILY_LOSS_PCT).

Backtest 2011-2026 (Deriv Multiplier commission, no swap: Deriv states gold
Multipliers carry no overnight fees; stops capped at 0.75%), R = per-trade
risk, from backtest/regime_filters.py:
  bull years +8.8R/yr   sideways years +1.5R/yr   bear years 0.0R/yr
  average +5.0R/yr, worst drawdown 11.3R, 4 losing years of 16
The stacked-average filter replaced "close > 200-day SMA" alone, which had
the same total return but a 21.9R worst drawdown, 7 losing years, and lost
money in sideways (-0.3R/yr) and bear (-1.0R/yr) years. Win rate is only
~30-55%: profits come from a few long trends, so losing streaks are normal.

Deriv's stop_loss is a fixed dollar loss and can't trail into profit, so the
bot enforces the trailing stop itself every cycle (selling at market) and
keeps Deriv's stop_loss at the initial stop as a server-side backstop for
when the bot is down. Open positions live in the trend_positions table, not
in memory, because they run for days or weeks across Render restarts.
"""
import asyncio
import logging
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import database as db
from practice import effective_balance
from brokers.deriv_trading_service import DerivTradingService
from position_sizing import (trend_risk_amount, plan_multiplier_trade,
                             effective_risk_pct, effective_daily_loss_pct)

logger = logging.getLogger("TrendStrategy")

SYMBOL          = "frxXAUUSD"
GRAN_4H         = 14400
GRAN_1D         = 86400
# Long sleeves ("L") buy breakouts in a stacked-up market; short sleeves ("S")
# are the exact mirror, selling breakdowns in a stacked-down market (added
# 2026-10-19, backtest/short_side.py). Each side's 4 sleeves risk 1/4 of the
# per-trade amount each, as backtested.
# Partial profit (added 2026-12-28): the two tighter-stop sleeves (2 x ATR)
# also carry a Deriv take-profit at TAKE_PROFIT_R x their risk; the 3 x ATR
# sleeves keep riding the trend on the trailing stop alone. In the 2011-2026
# backtest at equal drawdown this was +8.7%/yr vs +7.9% and no worse in any of
# 2011-15, 2016-20 and 2021-26; break-even stops, earlier targets and
# trailing from the best price were rejected (memory: return research).
TAKE_PROFIT_R = 2.0
SLEEVES = [
    {"id": f"{p}{lb}x{int(sm)}", "lookback": lb, "stop_mult": sm, "side": side,
     "take_profit_r": TAKE_PROFIT_R if sm == 2.0 else None}
    for p, side in (("L", 1), ("S", -1))
    for lb in (20, 55)
    for sm in (2.0, 3.0)
]
SLEEVES_PER_SIDE = 4


def sleeve_side(sleeve_id: str) -> int:
    """+1 long, -1 short. Derived from the id so trend_positions needs no column."""
    return -1 if sleeve_id.startswith("S") else 1
ATR_PERIOD      = 14
REGIME_SMA_DAYS = 200
REGIME_FAST_SMA_DAYS = 50
MAX_HOLD_BARS   = 360   # 60 days of 4H bars, matching the backtest's time exit
# Deriv's smallest gold multiplier for real accounts is x100 (a demo buy on
# 2026-10-19 rejected x50, though the public quote endpoint accepts it), and
# x100 stops out after ~1% of price. Stops (initial and trailing) are capped
# at 0.75% of price, which keeps the stake ~1.29x the risk, above the 1.25x
# floor in plan_multiplier_trade. Backtested with this cap
# (backtest/trend_candidate.py --regime --stop-limit=cap:0.0075):
# 2011-15 bear -1.0R/yr, 2016-22 +4.8, 2023-24 +3.3, 2025-26 +22.0R/yr.
MAX_STOP_PCT    = 0.0075
# A trend system with a 30-54% win rate routinely strings together 3+ losses,
# so the confluence strategy's 3-loss daily circuit breaker would keep pausing
# it and skipping the very entries the backtest depended on. Drawdown-based
# protection (MAX_DAILY_DRAWDOWN_PCT) still applies unchanged.
TREND_MAX_CONSECUTIVE_LOSSES = 8
# Daily loss limit: once realised losses reach this % of the day's opening
# balance, no new trend trades open until midnight UTC (open positions keep
# being managed). In backtest/risk_rules.py the strategy's worst day was
# -2.1% at 1% risk, so this never triggered in 2011-2026: it's a safety net
# for abnormal days (crisis gaps through stops, a broker glitch, a bug).
TREND_MAX_DAILY_LOSS_PCT = 3.0


# ── Pure signal logic (shared with tests/test_trend_parity.py) ─────────────────
def atr(df: pd.DataFrame, n: int = ATR_PERIOD) -> np.ndarray:
    """Wilder ATR, identical to backtest/edge_research.atr."""
    h, l, c = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
    pc = np.roll(c, 1); pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    return pd.Series(tr).ewm(alpha=1 / n, adjust=False).mean().to_numpy()


def stop_distance(atr_values: np.ndarray, closes: np.ndarray, stop_mult: float) -> np.ndarray:
    """stop_mult x ATR, capped at MAX_STOP_PCT of price (see MAX_STOP_PCT)."""
    return np.minimum(stop_mult * atr_values, MAX_STOP_PCT * closes)


def closed_bars(df: pd.DataFrame, gran: int, now_epoch: int) -> pd.DataFrame:
    """Drop the still-forming candle: a bar is complete once epoch + gran <= now."""
    return df[df["epoch"] + gran <= now_epoch].reset_index(drop=True)


def entry_signal(h4_closed: pd.DataFrame, lookback: int, side: int = 1) -> bool:
    """Long: last completed 4H close above the highest high of the `lookback`
    bars before it. Short: close below the lowest low of those bars."""
    if len(h4_closed) < lookback + 1:
        return False
    close = float(h4_closed["close"].iloc[-1])
    if side > 0:
        return close > float(h4_closed["high"].to_numpy()[-1 - lookback:-1].max())
    return close < float(h4_closed["low"].to_numpy()[-1 - lookback:-1].min())


def regime(daily: pd.DataFrame, bar_epoch: int) -> int:
    """As of the 4H bar's day, the previous daily close's moving averages:
    +1 stacked up (close > SMA50 > SMA200), -1 stacked down (close < SMA50 <
    SMA200), 0 neither (mixed: no new trades on either side)."""
    day_start = bar_epoch - bar_epoch % GRAN_1D
    prior = daily[daily["epoch"] < day_start]
    if len(prior) < REGIME_SMA_DAYS:
        return 0
    closes = prior["close"].to_numpy()
    close = float(closes[-1])
    sma_fast = float(closes[-REGIME_FAST_SMA_DAYS:].mean())
    sma_slow = float(closes[-REGIME_SMA_DAYS:].mean())
    if close > sma_fast > sma_slow:
        return 1
    if close < sma_fast < sma_slow:
        return -1
    return 0


def regime_detail(daily: pd.DataFrame, bar_epoch: int) -> dict | None:
    """The numbers behind regime(): previous daily close and its 50/200-day
    averages, as of the 4H bar's day."""
    day_start = bar_epoch - bar_epoch % GRAN_1D
    prior = daily[daily["epoch"] < day_start]
    if len(prior) < REGIME_SMA_DAYS:
        return None
    closes = prior["close"].to_numpy()
    return {
        "regime":      regime(daily, bar_epoch),
        "daily_close": round(float(closes[-1]), 2),
        "sma50":       round(float(closes[-REGIME_FAST_SMA_DAYS:].mean()), 2),
        "sma200":      round(float(closes[-REGIME_SMA_DAYS:].mean()), 2),
    }


def _levels(highs: np.ndarray, lows: np.ndarray) -> dict:
    """Breakout (highest high) and breakdown (lowest low) levels over the
    last 20 and 55 bars of the given window."""
    return {
        f"{k}{n}": round(float(fn(a[-n:])), 2)
        for n in (20, 55)
        for k, fn, a in (("high", np.max, highs), ("low", np.min, lows))
    }


def describe_bar(h4_closed: pd.DataFrame, daily: pd.DataFrame, bar_epoch: int) -> dict | None:
    """Everything the strategy looked at when it judged one completed 4H bar:
    the close, the levels it was compared against (the bars before it), the
    regime and its averages, ATR, and where the stops would sit. None if the
    bar isn't in the data or there isn't enough history before it."""
    idx = h4_closed.index[h4_closed["epoch"] == bar_epoch]
    if len(idx) == 0:
        return None
    i = int(idx[0])
    if i < max(s["lookback"] for s in SLEEVES):
        return None
    close = float(h4_closed["close"].iloc[i])
    a = float(atr(h4_closed)[i])
    reg = regime_detail(daily, bar_epoch)
    side = reg["regime"] if reg else 0
    stops = {}
    if side:
        for sm in sorted({s["stop_mult"] for s in SLEEVES}):
            d = min(sm * a, MAX_STOP_PCT * close)
            stops[f"{int(sm)}x"] = round(close - side * d, 2)
    return {
        "bar_epoch":       bar_epoch,
        "bar_close_epoch": bar_epoch + GRAN_4H,
        "close":           round(close, 2),
        "atr":             round(a, 2),
        "atr_pct":         round(a / close * 100, 3),
        **(reg or {"regime": 0}),
        "levels":          _levels(h4_closed["high"].to_numpy()[:i], h4_closed["low"].to_numpy()[:i]),
        "stops":           stops,
    }


def market_snapshot(h4_closed: pd.DataFrame, daily: pd.DataFrame, spot: float, now: int) -> dict:
    """What the strategy is waiting for right now. The next decision is made
    when the forming 4H bar closes; its close is compared with the levels of
    the completed bars before it, under that day's regime."""
    last = int(h4_closed["epoch"].iloc[-1])
    forming = last + GRAN_4H
    reg = regime_detail(daily, forming) or {"regime": 0}
    levels = _levels(h4_closed["high"].to_numpy(), h4_closed["low"].to_numpy())
    a = float(atr(h4_closed)[-1])

    def dist(level: float) -> float:
        return round((level - spot) / spot * 100, 2)

    side = reg["regime"]
    trigger = None
    if side > 0:
        trigger = {"side": "BUY", "level": levels["high20"], "distance_pct": dist(levels["high20"]),
                   "level_55": levels["high55"], "distance_55_pct": dist(levels["high55"])}
    elif side < 0:
        trigger = {"side": "SELL", "level": levels["low20"], "distance_pct": dist(levels["low20"]),
                   "level_55": levels["low55"], "distance_55_pct": dist(levels["low55"])}
    return {
        "spot":            round(spot, 2),
        "as_of":           now,
        "next_close_epoch": forming + GRAN_4H,
        "atr":             round(a, 2),
        "atr_pct":         round(a / spot * 100, 3),
        **reg,
        "levels":          levels,
        "trigger":         trigger,
    }


def regime_up(daily: pd.DataFrame, bar_epoch: int) -> bool:
    return regime(daily, bar_epoch) == 1


def trailing_stop(h4_closed: pd.DataFrame, entry_bar_epoch: int, initial_stop: float,
                  stop_mult: float, stored_trail: float | None = None, side: int = 1) -> float:
    """Long: initial stop raised to (close - distance) of every completed bar
    after entry, never lowered. Short: lowered to (close + distance), never
    raised. Never looser than a previously stored value either."""
    c = h4_closed["close"].to_numpy()
    dist = stop_distance(atr(h4_closed), c, stop_mult)
    after = (h4_closed["epoch"] > entry_bar_epoch).to_numpy()
    tighter = max if side > 0 else min
    stop = tighter(initial_stop, stored_trail if stored_trail is not None else initial_stop)
    if after.any():
        trail = (c[after] - dist[after]).max() if side > 0 else (c[after] + dist[after]).min()
        stop = tighter(stop, float(trail))
    return stop


def bars_held(h4_closed: pd.DataFrame, entry_bar_epoch: int) -> int:
    return int((h4_closed["epoch"] > entry_bar_epoch).sum())


# ── Live trading ───────────────────────────────────────────────────────────────
async def _fetch(service: DerivTradingService, gran: int, batches: int) -> pd.DataFrame:
    """Recent candles, stitching `batches` requests back in time (Deriv caps
    each ticks_history response well below what 60-day trails need)."""
    raw, end = [], "latest"
    for _ in range(batches):
        chunk = await service.get_candles(SYMBOL, count=1000, granularity=gran, end=end)
        if not chunk:
            break
        raw = chunk + raw
        end = int(chunk[0]["epoch"]) - gran
    df = pd.DataFrame(raw)
    if df.empty:
        return df
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    df["epoch"] = df["epoch"].astype(int)
    return df.drop_duplicates("epoch").sort_values("epoch").reset_index(drop=True)


# ── Why a signal opened nothing for an account (display only) ─────────────────
# Most important first: if any sleeve was blocked by the balance, that's what
# the user needs to know, even when other sleeves were already open.
_SKIP_PRIORITY = ("low_balance", "stop_too_wide", "error", "stopped_this_bar", "in_trade")


def _entry_block(u: dict) -> str | None:
    """Why this account may not open new trades at all, or None if it may."""
    if not u.get("has_access", True):
        return "no_subscription"
    if not u.get("bot_enabled", True):
        return "paused"
    if u.get("circuit_broken", False):
        return "loss_limit"
    return None


def _main_reason(skipped: list[str]) -> str:
    for r in _SKIP_PRIORITY:
        if r in skipped:
            return r
    return skipped[0]


def _note_skip(username: str, bar_epoch: int, reason: str | None, detail: str | None, now: int):
    """Records why a BUY/SELL bar opened nothing for this account. Never
    raises: it runs on the trading path and must not affect it."""
    if not reason:
        return
    try:
        db.record_trend_entry_skip(username, bar_epoch, reason, detail, now)
    except Exception as e:
        logger.warning(f"Trend: could not record skip reason for {username}: {e}")


def closed_by(poc: dict) -> str:
    """Who closed a contract the bot didn't sell: "take_profit" (Deriv's
    take-profit on a 2 x ATR sleeve), "deriv_stop" (Deriv's stop_loss /
    stop_out) or "deriv_manual" (the user sold it on Deriv).

    From real proposal_open_contract data (2026-12-02, account DOT90277621):
    a Deriv stop-loss close has no "sold" status, an audit_details
    "contract_end" entry, and exit_spot equal to the stop-loss level
    (contracts 20343926319, 20343923259); a sell has status "sold" and no
    contract_end. When unsure, it's "deriv_stop", so a user is never
    wrongly marked as having closed a trade."""
    lo = poc.get("limit_order") or {}
    tp = lo.get("take_profit") or {}
    try:
        # Closed in profit with a take-profit set: the target was reached.
        if tp and float(poc.get("profit") or 0) > 0 and (
                poc.get("status") != "sold"
                or (tp.get("value") is not None and abs(float(poc.get("exit_spot")) - float(tp["value"])) <= 0.05)):
            return "take_profit"
    except (TypeError, ValueError):
        pass
    if poc.get("status") != "sold":
        return "deriv_stop"
    if (poc.get("audit_details") or {}).get("contract_end"):
        return "deriv_stop"
    lo = poc.get("limit_order") or {}
    try:
        exit_spot = float(poc.get("exit_spot"))
        for k in ("stop_loss", "stop_out", "take_profit"):
            lvl = (lo.get(k) or {}).get("value")
            if lvl is not None and abs(exit_spot - float(lvl)) <= 0.05:
                return "deriv_stop"
    except (TypeError, ValueError):
        pass
    return "deriv_manual"


def _note_account(username: str, bar_epoch: int, info: dict, risk_pct: float, now: int):
    """Records the account the bot is trading for this signal (real or demo,
    Deriv balance, risk %), for the yearly plan's Red Year Cover
    (subscription_cover.py). Never raises, like _note_skip."""
    try:
        from practice import is_virtual
        db.record_trend_account_snapshot(
            username, bar_epoch, is_virtual(info.get("account_id"), info.get("account_type")),
            float(info.get("balance", 0.0)), float(risk_pct), now)
    except Exception as e:
        logger.warning(f"Trend: could not record account snapshot for {username}: {e}")


class TrendTrader:
    def __init__(self, strategy):
        # The XAUMasterStrategy instance: reused for signal saving and the
        # shared settlement path (trade_results, circuit breaker, notifications).
        self.strategy = strategy
        self._last_bar_evaluated: int | None = None     # entries: in memory on purpose
        # Signals: the bar last recorded and its row id, loaded from the DB on
        # the first cycle so a restart doesn't save the same bar's signal again
        # (every redeploy used to add a duplicate row).
        self._signal_bar: int | None = None
        self._signal_id: int | None = None
        self._signal_loaded = False
        self._placed_this_cycle = 0
        # Latest data, for the app's Signals screen (GET /signals).
        self.h4: pd.DataFrame | None = None
        self.daily: pd.DataFrame | None = None
        self.snapshot: dict | None = None

    async def run_cycle(self, service: DerivTradingService, all_users: list[dict]):
        now = int(time.time())
        h4_all = await _fetch(service, GRAN_4H, batches=2)
        daily  = await _fetch(service, GRAN_1D, batches=1)
        if h4_all.empty or daily.empty:
            logger.warning("Trend: no candle data, skipping cycle")
            return
        h4    = closed_bars(h4_all, GRAN_4H, now)
        daily = closed_bars(daily, GRAN_1D, now)
        if len(h4) < max(s["lookback"] for s in SLEEVES) + ATR_PERIOD + 1:
            logger.warning(f"Trend: only {len(h4)} closed 4H bars, skipping cycle")
            return
        spot     = float(h4_all["close"].iloc[-1])  # latest price, from the forming candle
        bar      = h4.iloc[-1]
        bar_ep   = int(bar["epoch"])
        a_now    = float(atr(h4)[-1])
        trend    = regime(daily, bar_ep)
        new_bar  = bar_ep != self._last_bar_evaluated
        # A sleeve's signal only counts when the market is stacked its way.
        signals  = {s["id"]: trend == s["side"] and entry_signal(h4, s["lookback"], s["side"])
                    for s in SLEEVES}
        logger.info(
            f"📈 Trend | spot={spot:.2f} bar={datetime.fromtimestamp(bar_ep, timezone.utc):%m-%d %H:%M} "
            f"close={bar['close']:.2f} ATR={a_now:.2f} regime={ {1: 'UP', -1: 'DOWN', 0: 'mixed'}[trend] } "
            f"signals={[k for k, v in signals.items() if v] or 'none'}"
        )

        self.h4, self.daily = h4, daily
        try:
            self.snapshot = market_snapshot(h4, daily, spot, now)
        except Exception as e:
            logger.warning(f"Trend: market snapshot failed: {e}")

        if not self._signal_loaded:
            latest = db.get_latest_trend_signal()
            if latest:
                self._signal_id, self._signal_bar = latest
            self._signal_loaded = True

        fired = [k for k, v in signals.items() if v]
        if bar_ep != self._signal_bar:
            features = {"bar_epoch": bar_ep, "regime": trend, "fired": fired, "atr": round(a_now, 2)}
            # Kept with the signal so the app can show the numbers even when
            # the bar has aged out of the candles held in memory.
            try:
                detail = describe_bar(h4, daily, bar_ep)
                if detail:
                    features.update({k: detail[k] for k in
                                     ("levels", "stops", "atr_pct", "sma50", "sma200", "daily_close")
                                     if k in detail})
            except Exception as e:
                logger.warning(f"Trend: describe_bar failed: {e}")
            if fired:
                lookbacks = sorted({s["lookback"] for s in SLEEVES if s["id"] in fired}, reverse=True)
                days = round(lookbacks[0] * 4 / 24)
                if trend > 0:
                    sig_id = self.strategy.save_signal(
                        "BUY", bar["close"], 0, "bullish",
                        f"Gold closed at a {days}-day high on the 4H chart | "
                        f"Gold's 50-day and 200-day averages both point up", None, features)
                else:
                    sig_id = self.strategy.save_signal(
                        "SELL", bar["close"], 0, "bearish",
                        f"Gold closed at a {days}-day low on the 4H chart | "
                        f"Gold's 50-day and 200-day averages both point down", None, features)
            else:
                why = {1: "Uptrend, waiting for a 4H breakout",
                       -1: "Downtrend, waiting for a 4H breakdown",
                       0: "No clear trend, staying in cash"}[trend]
                sig_id = self.strategy.save_signal("NEUTRAL", bar["close"], 0,
                                                   {1: "bullish", -1: "bearish", 0: "neutral"}[trend],
                                                   why, None, features)
            self._signal_bar, self._signal_id = bar_ep, sig_id
            if fired:
                # Research only (core/touch_lab.py): logs Deriv One Touch quotes
                # and, if configured, buys them on a demo account. Runs in the
                # background and never raises into this cycle.
                try:
                    from core import touch_lab
                    touch_lab.on_signal(bar_ep, trend, float(bar["close"]))
                except Exception as e:
                    logger.warning(f"Touch lab hook failed: {e}")

        self._placed_this_cycle = 0
        for u in all_users:
            try:
                await self._run_user(u, h4, spot, bar_ep, a_now, signals, new_bar, now)
            except Exception as e:
                logger.error(f"❌ Trend [{u['username']}] cycle error: {e}")
                if new_bar and any(signals.values()) and _entry_block(u) is None:
                    _note_skip(u["username"], bar_ep, "error", str(e)[:200], now)

        # Record that this bar's BUY/SELL signal produced trades. (/signals also
        # works this out per user from trend_positions; this is the global flag.)
        if fired and self._placed_this_cycle and self._signal_id and self._signal_bar == bar_ep:
            db.update_signal_executed(self._signal_id, True)

        self._last_bar_evaluated = bar_ep
        try:
            from core import touch_lab
            touch_lab.tick()
        except Exception as e:
            logger.warning(f"Touch lab tick failed: {e}")

    async def _run_user(self, u, h4, spot, bar_ep, a_now, signals, new_bar, now):
        username = u["username"]
        positions = db.get_open_trend_positions(username)
        # No subscription: no new entries, but open positions are still managed.
        eligible = (u.get("bot_enabled", True) and not u.get("circuit_broken", False)
                    and u.get("has_access", True))
        want_entries = new_bar and eligible and any(signals.values())
        if new_bar and any(signals.values()) and not eligible:
            _note_skip(username, bar_ep, _entry_block(u), None, now)
        if not positions and not want_entries:
            return

        svc = DerivTradingService(token=u["deriv_token"],
                                  account_type=u.get("trade_account_type", "real"), max_retries=2)
        try:
            await svc.authenticate()
            info = await svc.get_account_info()
            # Demo accounts can use a chosen practice balance (practice.py);
            # real accounts always use the real Deriv balance.
            balance = effective_balance(u, info.get("account_id"),
                                        float(info.get("balance", 0.0)), info.get("account_type"))
            # Stamp the day's opening balance on ANY day the bot touches this
            # account (no-op once set). Trend positions often close days after
            # they open; stamping only on entry days would leave exit-only days
            # without an opening balance, so the daily loss limit could never
            # trip on exactly the days losses get realised.
            db.maybe_set_opening_balance(username, balance)
            open_sleeves = set()
            # This user's own settings (Settings > Risk); defaults when unset.
            risk_pct = effective_risk_pct(u.get("risk_pct"), balance)
            daily_pct = effective_daily_loss_pct(u.get("daily_loss_pct"))
            for p in positions:
                try:
                    closed = await self._manage_position(svc, p, h4, spot, now, daily_pct)
                except Exception as e:
                    # e.g. Deriv rejects a sell while the market is closed:
                    # keep the position, retry next cycle, manage the others.
                    logger.warning(f"⚠️  [{username}] {p['sleeve']} {p['contract_id']}: {e}")
                    closed = False
                if not closed:
                    open_sleeves.add(p["sleeve"])
            if want_entries:
                _note_account(username, bar_ep, info, risk_pct, now)
                await self._enter(svc, username, balance, h4, bar_ep, a_now, signals, open_sleeves, now,
                                  risk_pct)
        finally:
            await svc.close()

    async def _manage_position(self, svc, p, h4, spot, now,
                               daily_loss_pct: float = TREND_MAX_DAILY_LOSS_PCT) -> bool:
        """Returns True if the position is now closed."""
        cid, username = p["contract_id"], p["username"]
        poc = await svc.get_contract(cid)
        sold = poc.get("is_sold") in (1, True, "1") or poc.get("status") in ("won", "lost", "sold")
        # Closed without the bot selling: Deriv's stop (stop_loss backstop or
        # stop-out), or the user sold it on Deriv themselves. Only a label,
        # used by Red Year Cover; settlement is the same either way.
        reason = closed_by(poc)
        if not sold:
            side = sleeve_side(p["sleeve"])
            stored = float(p["trail_stop"]) if p.get("trail_stop") is not None else None
            trail = trailing_stop(h4, int(p["entry_bar_epoch"]), float(p["initial_stop"]),
                                  float(p["stop_mult"]), stored, side)
            if stored is None or (trail > stored if side > 0 else trail < stored):
                db.set_trend_trail(cid, username, trail)
            held = bars_held(h4, int(p["entry_bar_epoch"]))
            if (spot <= trail) if side > 0 else (spot >= trail):
                reason = "trailing_stop"
            elif held >= MAX_HOLD_BARS:
                reason = "max_hold"
            else:
                logger.info(f"👁  [{username}] {p['sleeve']} {cid} open | spot={spot:.2f} trail={trail:.2f} bars={held}")
                return False
            logger.info(f"💸 [{username}] {p['sleeve']} {cid} exit ({reason}) | spot={spot:.2f} trail={trail:.2f}")
            await svc.sell_contract(cid)
            poc = await svc.get_contract(cid)
        profit = float(poc.get("profit", 0) or 0)
        if db.close_trend_position(cid, username, now, profit, reason) is False:
            return True  # already closed manually from the app, and settled there
        await self.strategy._settle_contract(cid, profit, username, TREND_MAX_CONSECUTIVE_LOSSES,
                                             daily_loss_pct)
        return True

    async def _enter(self, svc, username, balance, h4, bar_ep, a_now, signals, open_sleeves, now,
                     risk_pct: float | None = None):
        # Fixed fractional sizing, as backtested: the user's risk % (default
        # 1%) of the current balance per signal (capped, see
        # position_sizing.trend_risk_amount), no recovery step-down and no
        # win-rate caution.
        total_risk = trend_risk_amount(balance, risk_pct)
        sleeve_risk = round(total_risk / SLEEVES_PER_SIDE, 2)
        entry = float(h4["close"].iloc[-1])
        # Why each signalled sleeve opened nothing, for the app (see _note_skip).
        skipped: list[str] = []
        placed = 0
        for s in SLEEVES:
            if not signals[s["id"]]:
                continue
            if s["id"] in open_sleeves:
                skipped.append("in_trade")
                continue
            last_exit = db.get_last_trend_exit(username, s["id"])
            if last_exit is not None and last_exit >= bar_ep:
                skipped.append("stopped_this_bar")
                continue  # exited during this bar; the backtest re-enters from the next bar
            dist = float(stop_distance(np.array([a_now]), np.array([entry]), s["stop_mult"])[0])
            try:
                # Plan with the (capped) stop distance expressed as 1 x "ATR".
                plan = plan_multiplier_trade(sleeve_risk, dist, entry, stop_atr_mult=1.0,
                                             rr=s["take_profit_r"])
            except ValueError as e:
                logger.warning(f"⛔ [{username}] {s['id']} skipped: {e}")
                skipped.append("stop_too_wide" if "too wide" in str(e) else "low_balance")
                continue
            if plan["stake"] > balance:
                logger.warning(f"⛔ [{username}] {s['id']} skipped: stake ${plan['stake']:.2f} > balance ${balance:.2f}")
                skipped.append("low_balance")
                continue
            side = s["side"]
            result = await svc.place_order("MULTUP" if side > 0 else "MULTDOWN", plan["stake"],
                                           multiplier=plan["multiplier"], stop_loss=plan["stop_loss"],
                                           take_profit=plan["take_profit"])
            buy = result.get("buy", {})
            cid = str(buy.get("contract_id"))
            initial_stop = entry - side * dist
            try:
                db.insert_trend_position(cid, username, s["id"], bar_ep, entry, s["stop_mult"],
                                         initial_stop, plan["stop_loss"], plan["stake"],
                                         plan["multiplier"], int(buy.get("purchase_time") or now))
            except Exception as e:
                # The contract exists on Deriv but we can't track it: close it
                # rather than leave an unmanaged position running for weeks.
                logger.error(f"🚨 [{username}] could not record {cid} ({e}), selling it")
                await svc.sell_contract(cid)
                skipped.append("error")
                continue
            open_sleeves.add(s["id"])
            self._placed_this_cycle += 1
            placed += 1
            logger.info(f"✅ [{username}] {s['id']} {'BUY' if side > 0 else 'SELL'} x{plan['multiplier']} stake=${plan['stake']:.2f} "
                        f"risk=${plan['stop_loss']:.2f} stop={initial_stop:.2f} "
                        f"tp={plan['take_profit'] if plan['take_profit'] else 'none'} | contract={cid}")
            try:
                from core import notifications as notif
                await asyncio.to_thread(
                    notif.notify_user, username,
                    f"Trade Placed: Gold {'uptrend (buy)' if side > 0 else 'downtrend (sell)'}",
                    f"XAU/USD  |  Risk ${plan['stop_loss']:.2f}  |  "
                    + (f"Take profit at +${plan['take_profit']:.2f}" if plan["take_profit"]
                       else "Trailing stop, no fixed target"),
                    {"type": "trade_executed", "direction": "CALL" if side > 0 else "PUT"},
                )
            except Exception as e:
                logger.warning(f"Trade-placed notification failed for {username}: {e}")
        if not placed and skipped:
            _note_skip(username, bar_ep, "no_balance" if balance <= 0 else _main_reason(skipped),
                       f"balance={balance:.2f}", now)
