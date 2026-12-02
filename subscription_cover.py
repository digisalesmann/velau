"""
Subscription cover: free time when the bot gives a paying user a bad period.

  Quiet Month Cover (monthly plan): the strategy found no trade setups during
  the paid month and the account held no positions -> 15 free days.

  Red Year Cover (yearly plan): the bot's own trades on the account closed
  the paid year with a net loss -> 90 free days.

Not a profit guarantee: it never pays money, only extends access, and only
under the conditions below. Chosen from the 2011-2026 backtest
(scratchpad guarantee_cost.py, 2026-12-02): quiet months ~19-31% of months,
losing plan years ~26%. Cost of the policy ~9-13% of monthly revenue and
~6% of yearly revenue. A losing-month cover for the monthly plan was
rejected: 38-43% of months are red for this strategy, too expensive.

Conditions (so it can't be gamed and the cost stays bounded):
  - paid monthly/yearly plans only (not lifetime, not admin grants), for
    paid periods starting on or after COVER_START
  - decided once per paid period; free time never earns more free time
    (the extension isn't a new paid period)
  - quiet month: a real (not demo) Deriv account with at least
    MIN_BALANCE, bot switched on, checked when the month ends
  - red year: for at least COVERAGE of the year's trade signals the bot was
    on, trading a real account with at least MIN_BALANCE at the default
    risk, and no position was closed by hand (in the app, or on Deriv:
    core.trend_strategy.closed_by)
  - the result is measured from the bot's own positions, so deposits and
    withdrawals don't change it
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import database as db
from position_sizing import DEFAULT_RISK_PCT

logger = logging.getLogger("SubscriptionCover")

QUIET_MONTH_DAYS = 15
RED_YEAR_DAYS = 90
MIN_BALANCE = 300.0
COVERAGE = 0.90
# Paid periods that started before the cover was announced aren't covered.
COVER_START = datetime(2026, 12, 3)
PLAN_DAYS = {"monthly": 30, "yearly": 365}
GRACE_DAYS = 3                 # still decide periods that ended while the server was down
CHECK_EVERY_SECONDS = 15 * 60


def _epoch(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def _naive(v) -> datetime:
    if isinstance(v, str):
        v = datetime.fromisoformat(v.replace(" ", "T"))
    if v.tzinfo is not None:
        v = v.astimezone(timezone.utc).replace(tzinfo=None)
    return v


def period_of(sub: dict) -> tuple[datetime, datetime]:
    """The paid period: the plan's length from when it was approved. (Not
    from expires_at back: a cover extension can move expires_at, and the
    free days must not count as paid time.)"""
    days = timedelta(days=PLAN_DAYS[sub["plan"]])
    if sub.get("reviewed_at"):
        start = _naive(sub["reviewed_at"])
        return start, start + days
    end = _naive(sub["expires_at"])
    return end - days, end


# ── Decisions (pure, tested in tests/test_subscription_cover.py) ──────────────

def quiet_month(signal_bars: list[int], positions: list[dict],
                account: dict | None) -> tuple[bool, str]:
    """account: {'connected', 'bot_enabled', 'is_virtual', 'balance'} at the
    end of the month, or None if the Deriv account couldn't be read."""
    if signal_bars:
        return False, f"not quiet: {len(signal_bars)} trade signal(s) in the month"
    if positions:
        return False, "not quiet: the account held positions during the month"
    if account is None or not account.get("connected"):
        return False, "no Deriv account connected"
    if not account.get("bot_enabled"):
        return False, "bot switched off"
    if account.get("is_virtual"):
        return False, "demo account"
    if float(account.get("balance") or 0) < MIN_BALANCE:
        return False, f"balance below ${MIN_BALANCE:.0f}"
    return True, "no trade setups during the month"


def _snapshot_ok(s: dict | None) -> bool:
    return (s is not None and not s.get("is_virtual")
            and float(s.get("balance") or 0) >= MIN_BALANCE
            and float(s.get("risk_pct") or 0) <= DEFAULT_RISK_PCT + 1e-9)


def red_year(signal_bars: list[int], snapshots: dict[int, dict],
             positions: list[dict], start_epoch: int, end_epoch: int) -> tuple[bool, str]:
    if not signal_bars:
        return False, "no trade signals in the year"
    ok = sum(_snapshot_ok(snapshots.get(b)) for b in signal_bars)
    if ok < COVERAGE * len(signal_bars):
        return False, (f"conditions met for {ok}/{len(signal_bars)} signals "
                       f"(need {COVERAGE:.0%}: bot on, real account, ${MIN_BALANCE:.0f}+, default risk)")
    closed = [p for p in positions
              if p.get("closed_at") is not None and start_epoch <= int(p["closed_at"]) < end_epoch]
    # Closed by hand, in the app ("manual") or on Deriv ("deriv_manual").
    if any(p.get("exit_reason") in ("manual", "deriv_manual") for p in closed):
        return False, "a trade was closed manually"
    if not closed:
        return False, "no closed trades in the year"
    pnl = round(sum(float(p.get("pnl") or 0) for p in closed), 2)
    if pnl >= 0:
        return False, f"year finished up (${pnl:+.2f})"
    return True, f"year finished down (${pnl:+.2f} over {len(closed)} trades)"


# ── Running it ────────────────────────────────────────────────────────────────

async def _account_state(username: str) -> dict | None:
    """The user's Deriv account right now: real or demo, balance, bot switch."""
    from brokers.deriv_trading_service import DerivTradingService
    from practice import is_virtual
    u = await asyncio.to_thread(db.get_user, username)
    if not u or not u.get("deriv_token"):
        return {"connected": False}
    svc = DerivTradingService(token=u["deriv_token"],
                              account_type=u.get("trade_account_type", "real"), max_retries=1)
    try:
        await svc.authenticate()
        info = await svc.get_account_info()
    except Exception as e:
        logger.warning(f"Cover [{username}]: Deriv account unreadable: {e}")
        return None
    finally:
        await svc.close()
    return {
        "connected":   True,
        "bot_enabled": bool(u.get("bot_enabled", True)),
        "is_virtual":  is_virtual(info.get("account_id"), info.get("account_type")),
        "balance":     float(info.get("balance") or 0),
    }


async def decide(sub: dict) -> tuple[str, int, str]:
    """(kind, days, reason) for one ended paid period."""
    start, end = period_of(sub)
    s_ep, e_ep = _epoch(start), _epoch(end)
    username = sub["username"]
    bars = await asyncio.to_thread(db.get_trade_signal_bars, start, end)
    positions = await asyncio.to_thread(db.get_trend_positions_between, username, s_ep, e_ep)
    if sub["plan"] == "monthly":
        account = None
        if not bars and not positions:          # only worth a Deriv call if it could qualify
            account = await _account_state(username)
        ok, why = quiet_month(bars, positions, account)
        return "quiet_month", QUIET_MONTH_DAYS if ok else 0, why
    snaps = await asyncio.to_thread(db.get_trend_account_snapshots, username, s_ep, e_ep)
    ok, why = red_year(bars, snaps, positions, s_ep, e_ep)
    return "red_year", RED_YEAR_DAYS if ok else 0, why


def _notify(username: str, kind: str, days: int):
    from core import notifications as notif
    if kind == "quiet_month":
        title = f"Quiet Month Cover: {days} free days added"
        body = ("The bot found no trade setups during your month, so we've added "
                f"{days} days to your plan.")
    else:
        title = "Red Year Cover: 3 free months added"
        body = ("Your bot's trades finished your plan year down, so we've added "
                "3 months to your plan.")
    notif.notify_user(username, title, body, {"type": "subscription_cover", "kind": kind})


async def run_once(now: datetime | None = None) -> int:
    """Decides every paid period that has ended and isn't decided yet.
    Returns how many got free time."""
    now = now or datetime.utcnow()
    subs = await asyncio.to_thread(db.get_cover_candidates, now, GRACE_DAYS, COVER_START)
    awarded = 0
    for sub in subs:
        try:
            start, end = period_of(sub)
            if start < COVER_START:
                continue
            kind, days, why = await decide(sub)
            new_exp = await asyncio.to_thread(db.apply_cover_decision, sub, kind, days, why,
                                              start, end, now)
            logger.info(f"🛡  Cover [{sub['username']}] sub {sub['id']} {kind}: "
                        f"{'+' + str(days) + ' days' if new_exp else 'not covered'} ({why})")
            if new_exp:
                awarded += 1
                try:
                    await asyncio.to_thread(_notify, sub["username"], kind, days)
                except Exception as e:
                    logger.warning(f"Cover notification failed for {sub['username']}: {e}")
        except Exception as e:
            logger.error(f"❌ Cover check failed for subscription {sub.get('id')}: {e}")
    return awarded


async def cover_loop():
    await asyncio.sleep(120)                  # let startup finish first
    while True:
        try:
            await run_once()
        except Exception as e:
            logger.error(f"Cover loop error: {e}")
        await asyncio.sleep(CHECK_EVERY_SECONDS)
