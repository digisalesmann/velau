import os
import re
import time
import json
import uuid
import base64
import logging
import asyncio
import traceback
from datetime import datetime, date, timedelta, timezone
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Depends
from fastapi.responses import Response
from pydantic import BaseModel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
    force=True,
)
logger = logging.getLogger("Main")

from user_models import User, router as users_router, get_current_user
from rate_limit import twofa_limiter
from news.news_pipeline import get_news_and_sentiment
from core.strategy_engine import XAUMasterStrategy, get_session_status
from position_sizing import (MIN_TREND_BALANCE, RECOMMENDED_TREND_BALANCE, effective_risk_pct,
                             effective_daily_loss_pct)
import database as db
import deriv_cache
from core import notifications as notif
import storage
import coingecko
import fx_rates

trading_bot = XAUMasterStrategy()
bot_task: Optional[asyncio.Task] = None

# Short-TTL cache for expensive Deriv-derived display data — balance/history
# only, never anything trade-execution related. See deriv_cache.py.
DASHBOARD_CACHE_TTL = 30
HISTORY_CACHE_TTL   = 30


async def _bot_runner(delay: int = 10):
    logger.info(f"⏳ Bot starts in {delay}s...")
    await asyncio.sleep(delay)
    if not db.get_global_bot_enabled():
        trading_bot.is_running = False
        logger.info("🤖 Bot startup skipped — globally paused (persisted state).")
        return
    logger.info("🤖 Bot loop starting now")
    try:
        await trading_bot.start_bot_loop()
    except asyncio.CancelledError:
        logger.info("Bot task cancelled cleanly")
    except Exception as e:
        logger.error(f"Bot loop fatal error: {e}")
        traceback.print_exc()


async def _db_keepalive():
    """Open a few pooled DB connections at startup so the first users after a
    deploy don't each wait on a new connection, then ping the database every
    12 hours so Supabase never pauses."""
    try:
        await asyncio.gather(*(asyncio.to_thread(db.fetchone, "SELECT 1") for _ in range(4)))
        logger.info("💓 DB pool warmed")
    except Exception as e:
        logger.warning(f"💓 DB pool warm-up failed: {e}")
    while True:
        await asyncio.sleep(12 * 3600)
        try:
            (await asyncio.to_thread(db.fetchone, "SELECT 1"))
            logger.info("💓 DB keep-alive ping OK")
        except Exception as e:
            logger.warning(f"💓 DB keep-alive failed: {e}")


async def _server_keepalive():
    """
    Ping this server's own root endpoint every 10 minutes so Render's
    free tier never spins down due to inactivity.
    """
    import aiohttp
    url = os.getenv("APP_BASE_URL", "https://velau.onrender.com") + "/"
    await asyncio.sleep(60)          # let startup finish first
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    logger.debug(f"🏓 Self-ping {r.status}")
        except Exception as e:
            logger.debug(f"🏓 Self-ping failed: {e}")
        await asyncio.sleep(10 * 60)


def _memory_snapshot() -> str:
    """One-line memory diagnostic. The server has been OOM-killed at Render's
    512 MB about every 1-2 days since at least 2026-09-04 (memory climbs
    ~10-15 MB/hour, only while Deriv sessions succeed). This separates a
    Python-object leak (object counts / top types grow) from glibc heap
    fragmentation (process RSS grows while malloc's in-use bytes stay flat,
    which MALLOC_ARENA_MAX targets)."""
    import gc, collections, threading, ctypes
    import deriv_cache
    from brokers import deriv_ws
    status = {}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                k, _, v = line.partition(":")
                if k in ("VmRSS", "VmHWM", "Threads"):
                    status[k] = v.strip()
    except OSError:
        pass
    heap = ""
    try:
        class _MallInfo2(ctypes.Structure):
            _fields_ = [(n, ctypes.c_size_t) for n in (
                "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks",
                "fsmblks", "uordblks", "fordblks", "keepcost")]
        libc = ctypes.CDLL("libc.so.6")
        libc.mallinfo2.restype = _MallInfo2
        mi = libc.mallinfo2()
        mb = lambda n: f"{n / 1048576:.0f}MB"
        heap = (f"heap_in_use={mb(mi.uordblks)} heap_free={mb(mi.fordblks)} "
                f"heap_arena={mb(mi.arena)} mmap={mb(mi.hblkhd)}")
    except Exception as e:
        heap = f"mallinfo unavailable ({e})"
    objs = gc.get_objects()
    top = collections.Counter(type(o).__name__ for o in objs).most_common(10)
    del objs
    try:
        tasks = len(asyncio.all_tasks())
        loop_kind = type(asyncio.get_running_loop()).__module__.split(".")[0]
    except RuntimeError:
        tasks, loop_kind = -1, "?"
    return (
        f"🧠 MEM loop={loop_kind} rss={status.get('VmRSS')} peak={status.get('VmHWM')} "
        f"threads={status.get('Threads')}/{threading.active_count()} tasks={tasks} "
        f"{heap} gc_counts={gc.get_count()} objects={sum(c for _, c in top)}+ "
        f"caches=deriv:{len(deriv_cache._store)} locks:{len(deriv_cache._locks)} "
        f"accounts:{len(deriv_ws._accounts_cache)} top={top}"
    )


async def _memory_diagnostics(interval: int = 3 * 3600):
    """Early warning: one memory line every 3 hours. The uvloop + SSL leak
    (fixed 2026-10-24, e486567) was invisible until this was logged; if
    RSS or heap_in_use starts climbing between lines again, start here."""
    await asyncio.sleep(120)
    while True:
        try:
            logger.info(_memory_snapshot())
        except Exception as e:
            logger.warning(f"🧠 MEM snapshot failed: {e}")
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot_task
    logger.info("🚀 FastAPI startup — queueing bot")
    # asyncio.to_thread's default pool is sized from the CPU count (about 5
    # threads on this instance), too few for concurrent DB reads.
    from concurrent.futures import ThreadPoolExecutor
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=32))
    bot_task = asyncio.create_task(_bot_runner(delay=10))
    asyncio.create_task(_db_keepalive())
    asyncio.create_task(_server_keepalive())
    asyncio.create_task(_memory_diagnostics())
    from subscription_cover import cover_loop
    asyncio.create_task(cover_loop())
    yield
    logger.info("🛑 FastAPI shutdown — stopping bot")
    trading_bot.is_running = False
    if bot_task:
        bot_task.cancel()
        try:
            await bot_task
        except asyncio.CancelledError:
            pass


app = FastAPI(lifespan=lifespan)
app.include_router(users_router)
from support import router as support_router
app.include_router(support_router)
import partners
app.include_router(partners.router)
import pricing_admin
app.include_router(pricing_admin.router)
import analytics
app.include_router(analytics.router)


@app.middleware("http")
async def _log_slow_requests(request, call_next):
    """Log any request slower than 1s, so slowness shows up in the logs."""
    import time as _time
    t0 = _time.perf_counter()
    response = await call_next(request)
    ms = (_time.perf_counter() - t0) * 1000
    if ms > 1000:
        logger.warning(f"🐢 {request.method} {request.url.path} {response.status_code} {ms:.0f}ms")
    return response

@app.middleware("http")
async def _renew_session(request, call_next):
    """Slide the session: hand back a fresh token on successful authenticated
    requests once the current one is a few hours old. The app stores it."""
    response = await call_next(request)
    auth = request.headers.get("authorization", "")
    if response.status_code < 400 and auth[:7].lower() == "bearer ":
        from user_models import renewed_token
        new = renewed_token(auth[7:].strip())
        if new:
            response.headers["X-Refreshed-Token"] = new
    return response

from public_pages import router as public_router
app.include_router(public_router)

from fastapi.staticfiles import StaticFiles
# Serves static/velau-logo.png at /static/velau-logo.png — used as a stable,
# publicly hosted logo URL for outbound emails (SendGrid, etc.), since email
# clients need a real HTTPS image URL, not a bundled app asset.
app.mount("/static", StaticFiles(directory="static"), name="static")


# ── Models ─────────────────────────────────────────────────────────────────────
class NewsResponse(BaseModel):
    articles: list
    sentiment: dict

class DashboardResponse(BaseModel):
    username:            str
    bot_status:          str
    balance:             float
    currency:            str = "USD"
    account_id:          Optional[str] = None
    win_rate:            float = 0.0
    trades_today:        int = 0
    total_trades:        int = 0
    daily_pnl:           float = 0.0
    daily_pnl_percent:   float = 0.0
    market_bias:         str = "Neutral"
    circuit_broken:      bool = False
    consecutive_losses:  int = 0
    trade_in_progress:   bool = False
    in_session:          bool = True
    session_hours:       str = ""
    mins_to_session:     int = 0    # minutes until the market reopens (0 when open)
    deriv_connected:     bool = False
    display_name:        Optional[str] = None
    avatar_url:           Optional[str] = None
    global_bot_enabled:  bool = True
    user_bot_enabled:    bool = True
    is_admin:            bool = False
    subscription_active: bool = False
    risk_pct:            float = 1.0    # the user's risk per signal, % (Settings > Risk)
    daily_loss_pct:      float = 3.0
    practice_active:     bool = False   # balance is the demo practice balance
    min_balance:         float = MIN_TREND_BALANCE
    recommended_balance: float = RECOMMENDED_TREND_BALANCE

class DisplayNameRequest(BaseModel):
    display_name: str

class AvatarUploadRequest(BaseModel):
    image_base64: str
    content_type: str = "image/jpeg"

class TradeModeRequest(BaseModel):
    mode: str  # "demo" or "real"

class SurveyRequest(BaseModel):
    trading_experience: str
    risk_tolerance: str
    capital_range: str

class TickRequest(BaseModel):
    symbol: str = "frxXAUUSD"

class TradeRequest(BaseModel):
    contract_type: Optional[str] = None
    amount:        Optional[float] = None
    duration:      Optional[int] = None
    symbol:        str = "frxXAUUSD"
    action:        Optional[str] = "buy"

class FCMTokenRequest(BaseModel):
    token: str

class DerivConnectRequest(BaseModel):
    api_token: str

class SubscriptionCreateRequest(BaseModel):
    plan: str  # a plan key from /subscription/plans (Admin > Plans)
    payment_method_id: int

class SubmitProofRequest(BaseModel):
    payment_id: str
    reference: str = ""                  # optional transfer reference/ID
    image_base64: Optional[str] = None   # payment screenshot, required
    content_type: str = "image/jpeg"

class CandleRequest(BaseModel):
    symbol:      str = "frxXAUUSD"
    count:       int = 120
    granularity: int = 300


# ── Helpers ────────────────────────────────────────────────────────────────────
def _get_user_deriv_context(username: str) -> tuple[str, str]:
    """
    Get this user's own connected Deriv token and their demo/real preference.
    Raises 400 with 'no_deriv_account' if they haven't connected one —
    deliberately no server-level fallback: these endpoints (including
    /trade) must never let one user act on another account's money.
    """
    me = db.get_user(username) or {}
    token = me.get("deriv_token")
    if not token:
        raise HTTPException(status_code=400, detail="no_deriv_account")
    return token, (me.get("trade_account_type") or "real")


# ── Endpoints ──────────────────────────────────────────────────────────────────

@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    # HEAD support matters here: uptime monitors (UptimeRobot's default HTTP(s)
    # monitor, among others) send HEAD requests, not GET, to keep checks cheap.
    # A GET-only route 405s every HEAD check, making the monitor falsely
    # report "down" regardless of whether the server is actually healthy.
    return {
        "status":      "ok",
        "bot_running": trading_bot.is_running,
        "in_session":  trading_bot._in_trading_session(),
    }

@app.post("/notifications/register")
def register_fcm(req: FCMTokenRequest, user=Depends(get_current_user)):
    notif.register_token(req.token, username=user.username)
    return {"status": "registered"}

@app.post("/notifications/unregister")
def unregister_fcm(req: FCMTokenRequest, user=Depends(get_current_user)):
    notif.unregister_token(req.token, username=user.username)
    return {"status": "unregistered"}


def _require_subscription(user=Depends(get_current_user)):
    """Premium features: active subscription or admin. 402 otherwise, with
    X-Subscription-Required so the app shows its upgrade sheet."""
    if not db.user_has_access(user.username):
        raise HTTPException(
            status_code=402,
            detail="An active subscription is required for this feature.",
            headers={"X-Subscription-Required": "1"},
        )
    return user


# ── Deriv connection management ────────────────────────────────────────────────

@app.post("/deriv/connect")
async def connect_deriv(
    req: DerivConnectRequest,
    user=Depends(_require_subscription)
):
    """
    Connect a user's personal Deriv API token.
    Validates the token by attempting authentication, then stores it.
    """
    from brokers.deriv_trading_service import DerivTradingService
    service = DerivTradingService(token=req.api_token, max_retries=2)
    try:
        await service.authenticate()
        info = await service.get_account_info()
        account_id = info.get("account_id", "")
        balance    = info.get("balance", 0.0)
        currency   = info.get("currency", "USD")

        # Validate it's an Options account (VRTC for demo, CR for real)
        if not account_id:
            raise HTTPException(
                status_code=400,
                detail="Could not read account ID. Check your token."
            )

        # Store token
        (await asyncio.to_thread(db.save_deriv_token, user.username, req.api_token, account_id))
        logger.info(
            f"{user.username} connected Deriv account "
            f"{account_id} (${balance} {currency})"
        )

        return {
            "status":     "connected",
            "account_id": account_id,
            "balance":    balance,
            "currency":   currency,
            "message":    f"Connected to {account_id}",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Token validation failed: {str(e)}"
        )
    finally:
        await service.close()


@app.post("/deriv/disconnect")
def disconnect_deriv(user=Depends(get_current_user)):
    """Remove the user's stored Deriv token."""
    db.save_deriv_token(user.username, "", "")
    return {"status": "disconnected"}


@app.get("/deriv/status")
async def deriv_status(user=Depends(get_current_user)):
    """Check if user has a connected Deriv account."""
    token = (await asyncio.to_thread(db.get_deriv_token, user.username))
    if not token:
        return {"connected": False, "account_id": None, "balance": None}

    me = (await asyncio.to_thread(db.get_user, user.username)) or {}
    from brokers.deriv_trading_service import DerivTradingService
    service = DerivTradingService(
        token=token, account_type=me.get("trade_account_type") or "real", max_retries=2
    )
    try:
        await service.authenticate()
        info = await service.get_account_info()
        from practice import effective_balance
        return {
            "connected":  True,
            "account_id": info.get("account_id"),
            "balance":    effective_balance(me, info.get("account_id"),
                                            float(info.get("balance") or 0), info.get("account_type")),
            "currency":   info.get("currency", "USD"),
            "trade_account_type": me.get("trade_account_type") or "real",
        }
    except Exception as e:
        return {
            "connected": False,
            "error":     str(e),
        }
    finally:
        await service.close()


# ── Bot control ────────────────────────────────────────────────────────────────

def _require_admin(user=Depends(get_current_user)):
    if not db.is_admin(user.username):
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


def _user_trade_open(username: str) -> bool:
    """Whether this user has a position open. Trend positions are per user and
    last days; the engine's _trade_in_progress flag only covers the old
    15-minute strategy."""
    from core.strategy_engine import TRADING_STRATEGY
    if TRADING_STRATEGY == "trend_4h":
        return bool(db.get_open_trend_positions(username))
    return trading_bot._trade_in_progress


@app.get("/bot/status")
def get_bot_status(user=Depends(get_current_user)):
    me   = db.get_user(user.username) or {}
    risk = db.get_user_risk_state(user.username)
    return {
        "is_running":         trading_bot.is_running,
        "global_enabled":     db.get_global_bot_enabled(),
        "user_bot_enabled":   bool(me.get("bot_enabled", True)),
        "circuit_broken":     bool(risk["circuit_broken"]),
        "consecutive_losses": int(risk["consecutive_losses"]),
        "trade_in_progress":  _user_trade_open(user.username),
        "daily_pnl":          float(risk["daily_pnl"]),
        "in_session":         get_session_status()["in_session"],
        "trade_account_type": me.get("trade_account_type") or "real",
    }

@app.post("/bot/my-toggle")
def toggle_my_bot(user=Depends(_require_subscription)):
    me = db.get_user(user.username) or {}
    new_val = not bool(me.get("bot_enabled", True))
    db.set_user_bot_enabled(user.username, new_val)
    return {"user_bot_enabled": new_val}

@app.post("/account/trade-mode")
def set_trade_mode(req: TradeModeRequest, user=Depends(get_current_user)):
    if req.mode not in ("demo", "real"):
        raise HTTPException(status_code=400, detail="mode must be 'demo' or 'real'.")
    db.set_trade_account_type(user.username, req.mode)
    return {"trade_account_type": req.mode}

@app.post("/bot/toggle")
async def toggle_bot(user=Depends(_require_admin)):
    global bot_task
    if trading_bot.is_running:
        trading_bot.is_running = False
        (await asyncio.to_thread(db.set_global_bot_enabled, False, updated_by=user.username))
        if bot_task:
            bot_task.cancel()
        return {"message": "Bot paused (platform-wide)", "is_running": False}
    else:
        (await asyncio.to_thread(db.set_global_bot_enabled, True, updated_by=user.username))
        trading_bot.is_running = True
        bot_task = asyncio.create_task(trading_bot.start_bot_loop())
        return {"message": "Bot started (platform-wide)", "is_running": True}


# ── Dashboard ──────────────────────────────────────────────────────────────────

# Display data from Deriv is served stale-while-revalidate: anything cached
# within DERIV_MAX_STALE is returned at once, and if it's older than the
# fresh TTL a background task refreshes it for the next request. Only a
# user's first load after a restart (or after long inactivity) waits on Deriv.
DERIV_MAX_STALE = 15 * 60
_bg_refreshes: set = set()


async def _swr(cache_key: str, fresh_ttl: float, fetch):
    """Return cached data for cache_key, refreshing it via `fetch` (an async
    callable returning the value) without making the caller wait when
    possible. Raises only if there is no cached value and the fetch fails."""
    cached = deriv_cache.get(cache_key, fresh_ttl)
    if cached is not None:
        return cached
    lock = deriv_cache.lock(cache_key)
    age = deriv_cache.age(cache_key)
    if age is not None and age < DERIV_MAX_STALE:
        if not lock.locked() and not deriv_cache.recently_failed(cache_key):
            async def refresh():
                async with lock:
                    try:
                        deriv_cache.set(cache_key, await fetch())
                    except Exception as e:
                        deriv_cache.mark_failed(cache_key)
                        logger.warning(f"Background refresh failed for {cache_key}: {e}")
            task = asyncio.create_task(refresh())
            _bg_refreshes.add(task)
            task.add_done_callback(_bg_refreshes.discard)
        return deriv_cache.get_stale(cache_key)

    async with lock:
        # A concurrent request may have just fetched this, or just failed to.
        cached = deriv_cache.get(cache_key, fresh_ttl)
        if cached is not None:
            return cached
        stale = deriv_cache.get_stale(cache_key)
        if stale is not None and deriv_cache.recently_failed(cache_key):
            return stale
        try:
            value = await fetch()
            deriv_cache.set(cache_key, value)
            return value
        except Exception:
            deriv_cache.mark_failed(cache_key)
            if stale is not None:
                return stale
            raise


async def _fetch_dashboard_stats(username: str, deriv_token: str, account_type: str, tz_offset: int) -> dict:
    from brokers.deriv_trading_service import DerivTradingService
    # Single attempt, no retry: a retry-with-backoff can take ~30s, longer
    # than the app's own 20s request timeout.
    service = DerivTradingService(token=deriv_token, account_type=account_type, max_retries=1)
    try:
        await service.authenticate()
        account_info = await service.get_account_info()
        history_data = await service.get_statement()       # full closed-trade history
        open_list    = await service.get_open_contracts()
    finally:
        await service.close()
    # Only trades the bot placed: see _bot_trades.
    bot_ids     = await asyncio.to_thread(db.get_bot_contract_ids, username)
    trades_list = _bot_trades(history_data.get("history", []), bot_ids)
    open_list   = [c for c in open_list if str(c.get("contract_id")) in bot_ids]

    balance = account_info.get("balance", 0.0)
    total_trades = len(trades_list)                        # closed trades, all time
    wins = len([t for t in trades_list if float(t.get("pnl", 0)) > 0])

    shift = timedelta(minutes=tz_offset)
    today = (datetime.now(timezone.utc) + shift).date()
    local_day = lambda epoch: (datetime.fromtimestamp(int(epoch), timezone.utc) + shift).date()
    # Today = trades OPENED today, including ones still running
    # (a trend position can stay open for days).
    trades_today = (
        sum(1 for t in trades_list if t.get("time") and local_day(t["time"]) == today)
        + sum(1 for c in open_list if c.get("purchase_time") and local_day(c["purchase_time"]) == today)
    )
    # Today's P&L = trades CLOSED today, whenever they opened.
    daily_pnl = sum(float(t.get("pnl", 0)) for t in trades_list
                    if t.get("sell_time") and local_day(t["sell_time"]) == today)
    return {
        "balance": balance,
        "currency": account_info.get("currency", "USD"),
        "account_id": account_info.get("account_id"),
        "account_type": account_info.get("account_type"),
        "win_rate": round(wins / total_trades * 100, 1) if total_trades > 0 else 0.0,
        "total_trades": total_trades,
        "trades_today": trades_today,
        "daily_pnl": daily_pnl,
        "pnl_percent": (daily_pnl / balance * 100) if balance > 0 else 0.0,
    }


_TREND_NAMES = {1: "Uptrend", -1: "Downtrend", 0: "Mixed"}
_BIAS_TO_TREND = {"bullish": "Uptrend", "bearish": "Downtrend"}


def _current_trend(username: str) -> str:
    """The trend the bot trades on: its live daily regime (price vs the 50-
    and 200-day averages). Before the first cycle after a restart, the regime
    saved with the newest signal. This is the one trend shown everywhere;
    news sentiment is a separate thing."""
    snap = getattr(getattr(trading_bot, "_trend", None), "snapshot", None)
    if snap and snap.get("regime") in _TREND_NAMES:
        return _TREND_NAMES[snap["regime"]]
    bias = (db.get_latest_bias(username=username) or "").strip().lower()
    return _BIAS_TO_TREND.get(bias, "Mixed")


@app.get("/dashboard", response_model=DashboardResponse)
async def get_dashboard(user=Depends(get_current_user), tz_offset: int = 0):
    """
    Profile/admin/bot-status data is DB-only and is always returned; only the
    Deriv-dependent fields (balance, trade stats) fall back to defaults if
    Deriv is unreachable and nothing is cached.
    """
    # Independent reads, run concurrently: each is a round trip to the DB.
    (market_bias, deriv_token, profile, risk, is_admin, global_enabled, trade_open, active_sub) = await asyncio.gather(
        asyncio.to_thread(_current_trend, user.username),
        asyncio.to_thread(db.get_deriv_token, user.username),
        asyncio.to_thread(db.get_user, user.username),
        asyncio.to_thread(db.get_user_risk_state, user.username),
        asyncio.to_thread(db.is_admin, user.username),
        asyncio.to_thread(db.get_global_bot_enabled),
        asyncio.to_thread(_user_trade_open, user.username),
        asyncio.to_thread(db.get_active_subscription, user.username),
    )
    profile = profile or {}
    has_access       = bool(is_admin or active_sub)
    user_enabled     = bool(profile.get("bot_enabled", True))
    effective_active = trading_bot.is_running and global_enabled and user_enabled and has_access

    stats = {"balance": 0.0, "currency": "USD", "account_id": None, "win_rate": 0.0,
             "total_trades": 0, "trades_today": 0, "daily_pnl": 0.0, "pnl_percent": 0.0}
    if deriv_token:
        account_type = profile.get("trade_account_type") or "real"
        # tz_offset: the app's UTC offset in minutes, so "today" means the
        # user's own day rather than the server's (UTC).
        tz_offset = max(-720, min(840, int(tz_offset)))
        cache_key = f"dashboard:{user.username}:{account_type}:{tz_offset}"
        try:
            stats = await _swr(cache_key, DASHBOARD_CACHE_TTL, lambda: _fetch_dashboard_stats(
                user.username, deriv_token, account_type, tz_offset))
        except Exception as e:
            logger.warning(f"Dashboard: Deriv fetch failed for {user.username}: {e}")
    balance, currency, account_id = stats["balance"], stats["currency"], stats["account_id"]
    # Demo practice balance (practice.py): what the bot sizes demo trades on.
    from practice import practice_balance
    practice = practice_balance(profile, account_id, float(balance or 0), stats.get("account_type"))
    if practice is not None:
        balance = practice
    win_rate, total_trades = stats["win_rate"], stats["total_trades"]
    trades_today, daily_pnl, pnl_percent = stats["trades_today"], stats["daily_pnl"], stats["pnl_percent"]
    if practice is not None:
        pnl_percent = (daily_pnl / balance * 100) if balance > 0 else 0.0

    session = get_session_status()
    return DashboardResponse(
        username=user.username,
        bot_status="active" if effective_active else "paused",
        balance=balance,
        currency=currency,
        account_id=account_id,
        win_rate=win_rate,
        trades_today=trades_today,
        total_trades=total_trades,
        daily_pnl=round(daily_pnl, 2),
        daily_pnl_percent=round(pnl_percent, 2),
        market_bias=market_bias,
        circuit_broken=bool(risk["circuit_broken"]),
        consecutive_losses=int(risk["consecutive_losses"]),
        trade_in_progress=trade_open,
        in_session=session["in_session"],
        session_hours=session["session_hours"],
        mins_to_session=int(session.get("mins_to_session") or 0),
        deriv_connected=bool(deriv_token),
        display_name=profile.get("display_name"),
        avatar_url=profile.get("avatar_url"),
        global_bot_enabled=global_enabled,
        user_bot_enabled=user_enabled,
        is_admin=is_admin,
        subscription_active=has_access,
        # What the next trade would use. Without a connected balance there's
        # nothing to cap against, so show the user's own setting.
        risk_pct=effective_risk_pct(profile.get("risk_pct"),
                                    balance if deriv_token else float("inf")),
        daily_loss_pct=effective_daily_loss_pct(profile.get("daily_loss_pct")),
        practice_active=practice is not None,
    )


class DeleteAccountRequest(BaseModel):
    confirm: str
    # Fresh Firebase ID token from re-entering the password / Google sign-in.
    firebase_token: Optional[str] = None
    # Required when the account has 2FA turned on.
    totp_code: Optional[str] = None


@app.get("/account/delete/precheck")
def delete_account_precheck(user=Depends(get_current_user)):
    """What the delete screen needs to know before asking for anything."""
    tfa = db.get_totp_data(user.username)
    return {
        "open_trades":         bool(db.get_open_trend_positions(user.username)),
        "tfa_enabled":         bool(tfa and tfa.get("totp_enabled")),
        "subscription_active": db.get_active_subscription(user.username) is not None,
    }


@app.post("/account/delete")
def delete_account(req: DeleteAccountRequest, user=Depends(get_current_user)):
    """Permanently delete the signed-in user's account and data.

    Protected by a step-up check: a sign-in from the last few minutes (password
    or Google, verified through Firebase) and, if 2FA is on, a current
    authenticator code. A stolen or left-open session alone can't delete the
    account."""
    import pyotp
    from rate_limit import delete_account_limiter
    from user_models import verify_recent_signin

    if req.confirm.strip().upper() != "DELETE":
        raise HTTPException(status_code=400, detail='Type DELETE to confirm.')
    delete_account_limiter.check(user.username)
    if db.get_open_trend_positions(user.username):
        raise HTTPException(
            status_code=409,
            detail="You have open trades. Wait for them to close, or close them on Deriv, then try again.",
        )
    verify_recent_signin(req.firebase_token or "", user.username)
    tfa = db.get_totp_data(user.username)
    if tfa and tfa.get("totp_enabled"):
        code = (req.totp_code or "").strip()
        if not code or not pyotp.TOTP(tfa["totp_secret"]).verify(code, valid_window=1):
            raise HTTPException(
                status_code=403,
                detail="That authenticator code isn't right. Try the current one.",
                headers={"X-2FA-Required": "1"},
            )
    db.delete_user_account(user.username)
    # Google sign-in users also have a Firebase account; remove it too.
    try:
        from firebase_admin import auth as fb_auth
        from user_models import _get_firebase_app
        _get_firebase_app()
        fb_auth.delete_user(fb_auth.get_user_by_email(user.username).uid)
    except Exception as e:
        logger.info(f"No Firebase account removed for deleted user: {type(e).__name__}")
    logger.info("🗑️ Account deleted on user request")
    return {"status": "deleted"}


@app.post("/account/display-name")
def set_display_name(req: DisplayNameRequest, user=Depends(get_current_user)):
    name = req.display_name.strip()
    if not name or len(name) > 40:
        raise HTTPException(
            status_code=400,
            detail="Display name must be between 1 and 40 characters.",
        )
    db.update_display_name(user.username, name)
    return {"display_name": name}


@app.post("/account/avatar")
async def upload_avatar(req: AvatarUploadRequest, user=Depends(get_current_user)):
    try:
        image_bytes = base64.b64decode(req.image_base64, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid image data.")

    if len(image_bytes) > 3 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Image must be under 3MB.")

    try:
        # storage.upload_avatar is a blocking `requests` call — offload it so
        # it doesn't stall the single-worker event loop (and every other
        # concurrent request) for the full upload duration.
        avatar_url = await asyncio.to_thread(storage.upload_avatar, user.username, image_bytes, req.content_type)
    except Exception as e:
        logger.warning(f"Avatar upload failed for {user.username}: {e}")
        raise HTTPException(status_code=502, detail="Avatar upload failed. Please try again.")

    # The file path never changes between uploads, so a version tag makes the
    # app fetch the new photo instead of showing its cached copy.
    avatar_url = f"{avatar_url}?v={int(time.time())}"
    (await asyncio.to_thread(db.update_avatar_url, user.username, avatar_url))
    return {"avatar_url": avatar_url}


@app.delete("/account/avatar")
async def remove_avatar(user=Depends(get_current_user)):
    """Back to the illustrated avatar. The stored file is removed too; if that
    fails the photo is still unlinked from the account, which is what counts."""
    (await asyncio.to_thread(db.update_avatar_url, user.username, None))
    try:
        await asyncio.to_thread(storage.delete_avatar, user.username)
    except Exception as e:
        logger.warning(f"Avatar file delete failed for {user.username}: {e}")
    return {"avatar_url": None}


_TRADING_EXPERIENCE = {"new", "some_experience", "experienced"}
_RISK_TOLERANCE = {"conservative", "balanced", "aggressive"}
_CAPITAL_RANGE = {"under_100", "100_1000", "1000_10000", "10000_plus"}

@app.post("/account/survey")
def submit_survey(req: SurveyRequest, user=Depends(get_current_user)):
    """Post-signup risk/suitability questionnaire — informational only, does
    not affect the trading strategy (that's global, not user-configurable)."""
    if req.trading_experience not in _TRADING_EXPERIENCE:
        raise HTTPException(status_code=400, detail="Invalid trading_experience value.")
    if req.risk_tolerance not in _RISK_TOLERANCE:
        raise HTTPException(status_code=400, detail="Invalid risk_tolerance value.")
    if req.capital_range not in _CAPITAL_RANGE:
        raise HTTPException(status_code=400, detail="Invalid capital_range value.")
    db.save_user_survey(user.username, req.trading_experience, req.risk_tolerance, req.capital_range)
    return {
        "trading_experience": req.trading_experience,
        "risk_tolerance": req.risk_tolerance,
        "capital_range": req.capital_range,
    }


@app.get("/open_contracts")
async def get_open_contracts(user=Depends(get_current_user)):
    from brokers.deriv_trading_service import DerivTradingService
    token, account_type = (await asyncio.to_thread(_get_user_deriv_context, user.username))
    service = DerivTradingService(token=token, account_type=account_type, max_retries=1)
    try:
        await service.authenticate()
        # Manual trades can stack on top of (or alongside) an automated one,
        # so this account is no longer guaranteed to have at most one open
        # contract — querying proposal_open_contract without a contract_id
        # silently returns only one of them. portfolio lists every open
        # contract_id; each is then fetched individually for its live
        # price/profit, which portfolio itself doesn't include.
        await service.ws.send({"portfolio": 1})
        portfolio_resp = await service.ws.receive(timeout=20.0)
        if portfolio_resp.get("error"):
            return {"contracts": []}
        contract_ids = [
            c.get("contract_id")
            for c in portfolio_resp.get("portfolio", {}).get("contracts", [])
            if c.get("contract_id")
        ]

        # Trailing stops for the trend strategy's positions live in the DB,
        # not on Deriv (Deriv's stop_loss stays at the initial backstop).
        trails = {
            str(p["contract_id"]): p
            for p in (await asyncio.to_thread(db.get_open_trend_positions, user.username))
        }

        open_list = []
        for cid in contract_ids:
            try:
                await service.ws.send({"proposal_open_contract": 1, "contract_id": cid})
                response = await service.ws.receive(timeout=20.0)
            except Exception:
                continue
            if response.get("error"):
                continue
            c = response.get("proposal_open_contract")
            if not c or c.get("is_expired") or c.get("is_settleable"):
                continue
            pos = trails.get(str(c.get("contract_id"))) or {}
            limits = c.get("limit_order") or {}
            sl, tp = limits.get("stop_loss") or {}, limits.get("take_profit") or {}
            open_list.append({
                # Extra detail for the app's live trade screen.
                "bid_price":          c.get("bid_price"),
                "commission":         c.get("commission"),
                "currency":           c.get("currency", "USD"),
                "purchase_time":      c.get("purchase_time"),
                "transaction_id":     (c.get("transaction_ids") or {}).get("buy"),
                "stop_loss_amount":   sl.get("order_amount"),
                "stop_loss_price":    sl.get("value"),
                "take_profit_amount": tp.get("order_amount"),
                "initial_stop":       pos.get("initial_stop"),
                "sleeve":             pos.get("sleeve"),
                "account_type":       account_type,
                "contract_id":   c.get("contract_id"),
                "symbol":        c.get("underlying_symbol", "frxXAUUSD"),
                "contract_type": c.get("contract_type", ""),
                "buy_price":     c.get("buy_price", 0),
                "current_spot":  c.get("current_spot", 0),
                "profit":        c.get("profit", 0),
                "entry_spot":    c.get("entry_spot", 0),
                "payout":        c.get("payout", 0),
                "date_start":    c.get("date_start"),
                "date_expiry":   c.get("date_expiry"),
                "multiplier":    c.get("multiplier"),
                "trailing_stop": (trails.get(str(c.get("contract_id"))) or {}).get("trail_stop")
                                 or (trails.get(str(c.get("contract_id"))) or {}).get("initial_stop"),
            })
        return {"contracts": open_list}
    except Exception as e:
        return {"contracts": [], "error": str(e)}
    finally:
        await service.close()


@app.get("/news", response_model=NewsResponse)
async def get_news():
    try:
        # Blocking `requests` call under the hood — offload it, same
        # reasoning as the other fixes in this audit.
        articles, sentiment = await asyncio.to_thread(get_news_and_sentiment)
        return NewsResponse(articles=articles, sentiment=sentiment)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"News error: {e}")

# The trend strategy's first deploy (commit 99a61d5); signals before this are
# the 15-minute confluence strategy's and keep their own executed flag.
TREND_LAUNCH_EPOCH = int(datetime(2026, 10, 17, 13, 23, tzinfo=timezone.utc).timestamp())
TREND_BAR_SECONDS = 4 * 3600


def _signal_epoch(row) -> int | None:
    ts = row.get("timestamp")
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace(" ", "T"))
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)        # stored as naive UTC
    return int(ts.timestamp())


def _signal_bar(row) -> int | None:
    """The 4H bar a trend-era signal was saved for: from features_json when
    present, else derived from its timestamp (a signal is saved during the
    4H window after its bar closes, so bar = window start - 4h)."""
    try:
        f = json.loads(row.get("features_json") or "{}")
        if "bar_epoch" in f:
            return int(f["bar_epoch"])
    except Exception:
        pass
    t = _signal_epoch(row)
    if t is None or t < TREND_LAUNCH_EPOCH:
        return None
    return t - t % TREND_BAR_SECONDS - TREND_BAR_SECONDS


def _skip_reason(bar: int, side: int, positions_by_bar: dict, skips: dict,
                 joined_at: int | None) -> str | None:
    """Why a BUY/SELL bar opened nothing on this account. The reason the bot
    recorded at the time when there is one; for older bars, worked out from
    the account's own positions. None when it can't be told."""
    rec = skips.get(bar)
    if rec and rec.get("reason"):
        return rec["reason"]
    bar_close = bar + TREND_BAR_SECONDS
    if joined_at is not None and bar_close < joined_at:
        return "before_join"
    from core.trend_strategy import sleeve_side
    same_side = [p for ps in positions_by_bar.values() for p in ps
                 if sleeve_side(p.get("sleeve") or "") == side
                 and int(p.get("entry_bar_epoch") or 0) < bar]
    # Still holding a position from an earlier bar when this one closed.
    if any(p.get("closed_at") is None or int(p["closed_at"]) >= bar_close for p in same_side
           if int(p.get("opened_at") or 0) < bar_close):
        return "in_trade"
    # Stopped out during this bar (or just after, before the bot looked).
    if any(p.get("closed_at") is not None and bar <= int(p["closed_at"]) < bar_close + 1800
           for p in same_side):
        return "stopped_this_bar"
    return None


def _signals_for_user(rows: list[dict], positions_by_bar: dict, limit: int,
                      skips: dict | None = None, joined_at: int | None = None) -> list[dict]:
    """Trend-era signals, per user: one row per 4H bar (restarts used to save
    the same bar more than once), and a BUY/SELL marked executed with the
    number of trades it opened when THIS user's account opened positions
    from that bar, or else why not (skip_reason). Signals are shared by
    everyone, but whether one was executed depends on the account. Older
    (confluence) signals unchanged."""
    out, seen = [], set()
    for r in rows:
        bar = _signal_bar(r)
        if bar is not None:
            if bar in seen:
                continue
            seen.add(bar)
            if r.get("type") in ("BUY", "SELL"):
                opened = positions_by_bar.get(bar, [])
                r = {**r, "executed": bool(opened), "trades_opened": len(opened)}
                if not opened:
                    r["skip_reason"] = _skip_reason(bar, 1 if r["type"] == "BUY" else -1,
                                                    positions_by_bar, skips or {}, joined_at)
        out.append(r)
        if len(out) >= limit:
            break
    return out


def _signal_analysis(sig: dict, trader, positions_by_bar: dict, spot: float | None) -> dict | None:
    """The numbers behind one trend signal for the app's detail screen: the
    bar's close, the breakout/breakdown levels it was judged against, the
    regime averages, ATR and stops (from the candles in memory, falling back
    to what was saved with the signal), the move since, and this user's
    trades from it."""
    from core.trend_strategy import describe_bar
    bar = _signal_bar(sig)
    if bar is None:
        return None
    detail = None
    if trader is not None and trader.h4 is not None and trader.daily is not None:
        try:
            detail = describe_bar(trader.h4, trader.daily, bar)
        except Exception:
            detail = None
    if detail is None:
        try:
            f = json.loads(sig.get("features_json") or "{}")
        except Exception:
            f = {}
        detail = {k: f.get(k) for k in ("levels", "stops", "atr", "atr_pct", "regime",
                                         "sma50", "sma200", "daily_close") if f.get(k) is not None}
        detail.update({"bar_epoch": bar, "bar_close_epoch": bar + 4 * 3600,
                       "close": float(sig.get("price") or 0)})
    close = float(detail.get("close") or sig.get("price") or 0)
    if spot and close:
        detail["move_since_pct"] = round((spot - close) / close * 100, 2)
    positions = positions_by_bar.get(bar, [])
    if positions:
        closed = [p for p in positions if p.get("status") != "open"]
        detail["trades"] = {
            "opened":     len(positions),
            "open":       len(positions) - len(closed),
            "closed":     len(closed),
            "closed_pnl": round(sum(float(p.get("pnl") or 0) for p in closed), 2),
            "stake":      round(sum(float(p.get("stake") or 0) for p in positions), 2),
            "entry":      round(float(positions[0].get("entry_price") or 0), 2),
        }
    return detail


@app.get("/signals")
def get_signals(user=Depends(_require_subscription)):
    try:
        status = get_session_status()
        rows = db.get_signals(limit=60, username=user.username)
        by_bar = db.get_trend_positions_by_bar(user.username)
        try:
            skips = db.get_trend_entry_skips(user.username)
            joined_at = db.get_user_created_epoch(user.username)
        except Exception as e:                      # reasons are extra detail, never fatal
            logger.warning(f"Signals: skip reasons unavailable: {e}")
            skips, joined_at = {}, None
        trader = getattr(trading_bot, "_trend", None)
        market = getattr(trader, "snapshot", None)
        spot = market.get("spot") if market else None
        signals = _signals_for_user(rows, by_bar, 30, skips, joined_at)
        for s in signals:
            if _signal_bar(s) is not None:
                s["analysis"] = _signal_analysis(s, trader, by_bar, spot)
        return {
            "signals":         signals,
            "market":          market,
            "in_session":      status["in_session"],
            "session_hours":   status["session_hours"],
            "mins_to_session": status["mins_to_session"],
            "bot_running":     trading_bot.is_running,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

HISTORY_LIST_LIMIT = 300


def _bot_trades(trades: list, bot_ids: set[str]) -> list:
    """The account's closed trades that the bot placed with the 4H trend
    strategy (Multipliers). 15-minute Rise/Fall contracts (CALL/PUT) came from
    the confluence strategy, an experiment that was never officially run live
    and was retired 2026-10-17, so they're left out of every stat and list."""
    return [{**t, "strategy": "trend"} for t in trades
            if str(t.get("contract_id")) in bot_ids and t.get("contract_type") == "MULTIPLIER"]


def _with_position_details(trades: list, username: str) -> list:
    """Adds the bot's own record of each trade (trend_positions) for the
    app's trade details: entry price, amount risked, multiplier, side and
    what closed it. Trades without a record are returned unchanged."""
    rows = db.fetchall("SELECT contract_id, sleeve, entry_price, risk, multiplier, exit_reason "
                       "FROM trend_positions WHERE username = ?", (username,))
    by_id = {str(r["contract_id"]): r for r in rows}
    out = []
    for t in trades:
        r = by_id.get(str(t.get("contract_id")))
        if r:
            t = {**t, "entry_price": r["entry_price"], "risk": r["risk"],
                 "multiplier": r["multiplier"], "exit_reason": r["exit_reason"],
                 "side": "short" if str(r["sleeve"]).startswith("S") else "long"}
        out.append(t)
    return out


def _daily_performance(trades: list) -> list:
    """Every bot trade (not just the listed ones) rolled up per UTC close day
    and strategy, for the app's P&L screen: it works out any period's net
    result, equity curve, months, average win vs loss and drop from peak from
    these, so nothing is left out of a period because the list is capped."""
    days: dict[tuple, dict] = {}
    for t in trades:
        ts = int(t.get("sell_time") or t.get("time") or 0)
        if not ts:
            continue
        d = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        pnl = float(t.get("pnl", 0) or 0)
        e = days.setdefault((d, t.get("strategy", "trend")),
                            {"n": 0, "wins": 0, "gross_win": 0.0, "gross_loss": 0.0})
        e["n"] += 1
        if pnl > 0:
            e["wins"] += 1
            e["gross_win"] += pnl
        else:
            e["gross_loss"] += pnl
    return [{"d": d, "s": s, "n": e["n"], "wins": e["wins"],
             "gross_win": round(e["gross_win"], 2), "gross_loss": round(e["gross_loss"], 2)}
            for (d, s), e in sorted(days.items())]


def _history_payload(trades: list) -> dict:
    """The list (most recent HISTORY_LIST_LIMIT) plus an exact all-time
    summary, so the app's Trades / Win Rate / P&L never depend on how much of
    the list it was sent."""
    wins = sum(1 for t in trades if float(t.get("pnl", 0)) > 0)
    return {
        "history": trades[:HISTORY_LIST_LIMIT],
        "daily": _daily_performance(trades),
        "summary": {
            "total_trades": len(trades),
            "wins": wins,
            "win_rate": round(wins / len(trades) * 100, 1) if trades else 0.0,
            "total_pnl": round(sum(float(t.get("pnl", 0)) for t in trades), 2),
        },
    }


async def _fetch_history(username: str, token: str, account_type: str) -> dict:
    from brokers.deriv_trading_service import DerivTradingService
    # Single attempt, no retry: see _fetch_dashboard_stats.
    service = DerivTradingService(token=token, account_type=account_type, max_retries=1)
    try:
        await service.authenticate()
        all_trades = (await service.get_statement()).get("history", [])
    finally:
        await service.close()
    bot_ids = await asyncio.to_thread(db.get_bot_contract_ids, username)
    bot = _bot_trades(all_trades, bot_ids)
    bot = await asyncio.to_thread(_with_position_details, bot, username)
    logger.info(f"History [{username}]: {len(bot)} bot trades of {len(all_trades)} on the account")
    return _history_payload(bot)


@app.get("/dashboard/history")
async def get_history(user=Depends(get_current_user)):
    token, account_type = (await asyncio.to_thread(_get_user_deriv_context, user.username))
    cache_key = f"history:{user.username}:{account_type}"
    try:
        return await _swr(cache_key, HISTORY_CACHE_TTL,
                          lambda: _fetch_history(user.username, token, account_type))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/ticks")
async def subscribe_ticks(req: TickRequest, user=Depends(get_current_user)):
    from brokers.deriv_trading_service import DerivTradingService
    token, account_type = (await asyncio.to_thread(_get_user_deriv_context, user.username))
    service = DerivTradingService(token=token, account_type=account_type, max_retries=2)
    try:
        await service.authenticate()
        return await service.subscribe_ticks(symbol=req.symbol)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await service.close()

@app.post("/candles")
async def get_candles(req: CandleRequest, user=Depends(get_current_user)):
    from brokers.deriv_trading_service import DerivTradingService
    token, account_type = (await asyncio.to_thread(_get_user_deriv_context, user.username))
    service = DerivTradingService(token=token, account_type=account_type, max_retries=2)
    try:
        await service.authenticate()
        raw = await service.get_candles(
            symbol=req.symbol,
            count=min(req.count, 300),
            granularity=req.granularity,
        )
        return {"candles": raw}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await service.close()

class RiskSettingsRequest(BaseModel):
    risk_pct: float
    daily_loss_pct: float
    acknowledged: bool = False   # the user ticked "I understand the risks"


@app.get("/settings/risk")
def get_risk_settings(user=Depends(_require_subscription)):
    """The user's risk settings, the allowed options and the bot defaults."""
    import position_sizing as ps
    s = db.get_user_risk_settings(user.username)
    return {
        "risk_pct":        float(s["risk_pct"]) if s["risk_pct"] is not None else ps.DEFAULT_RISK_PCT,
        "daily_loss_pct":  ps.effective_daily_loss_pct(s["daily_loss_pct"]),
        "is_default":      s["risk_pct"] is None and s["daily_loss_pct"] is None,
        "risk_options":    list(ps.RISK_PCT_OPTIONS),
        "daily_loss_options": list(ps.DAILY_LOSS_PCT_OPTIONS),
        "default_risk_pct":   ps.DEFAULT_RISK_PCT,
        "default_daily_loss_pct": ps.DEFAULT_DAILY_LOSS_PCT,
        "high_risk_threshold_pct": ps.HIGH_RISK_THRESHOLD_PCT,
        "high_risk_min_balance":   ps.HIGH_RISK_MIN_BALANCE,
    }


@app.post("/settings/risk")
async def set_risk_settings(req: RiskSettingsRequest, user=Depends(_require_subscription)):
    """Save the user's risk per signal and daily loss limit. Anything above
    the defaults needs an explicit acknowledgement; above 2% risk also needs a
    balance of at least $500 (checked live, and again on every trade)."""
    import position_sizing as ps
    risk = round(float(req.risk_pct), 2)
    daily = round(float(req.daily_loss_pct), 1)
    if risk not in ps.RISK_PCT_OPTIONS:
        raise HTTPException(status_code=400, detail="Risk per signal must be 1% to 3%, in 0.25% steps.")
    if daily not in ps.DAILY_LOSS_PCT_OPTIONS:
        raise HTTPException(status_code=400, detail="Daily loss limit must be 3.0% to 3.5%, in 0.1% steps.")
    raising = risk > ps.DEFAULT_RISK_PCT or daily > ps.DEFAULT_DAILY_LOSS_PCT
    if raising and not req.acknowledged:
        raise HTTPException(status_code=400, detail="Please confirm you understand the risks first.")
    if risk > ps.HIGH_RISK_THRESHOLD_PCT:
        from brokers.deriv_trading_service import DerivTradingService
        try:
            token, account_type = await asyncio.to_thread(_get_user_deriv_context, user.username)
        except HTTPException:
            raise HTTPException(status_code=400, detail="Connect your Deriv account before choosing more than 2%.")
        svc = DerivTradingService(token=token, account_type=account_type, max_retries=1)
        try:
            await svc.authenticate()
            from practice import effective_balance
            me = await asyncio.to_thread(db.get_user, user.username) or {}
            info = await svc.get_account_info()
            balance = effective_balance(me, info.get("account_id"), float(info.get("balance", 0) or 0),
                                        info.get("account_type"))
        except Exception:
            raise HTTPException(status_code=503, detail="Couldn't check your balance with Deriv. Try again shortly.")
        finally:
            await svc.close()
        if balance < ps.HIGH_RISK_MIN_BALANCE:
            raise HTTPException(
                status_code=400,
                detail=f"Risk above 2% needs a balance of at least ${ps.HIGH_RISK_MIN_BALANCE:,.0f}.",
            )
    # Back to the defaults is stored as "not set", so a future change of the
    # bot default reaches everyone who never chose their own.
    store_risk = None if risk == ps.DEFAULT_RISK_PCT else risk
    store_daily = None if daily == ps.DEFAULT_DAILY_LOSS_PCT else daily
    await asyncio.to_thread(db.set_user_risk_settings, user.username, store_risk, store_daily)
    logger.info(f"⚖️  [{user.username}] risk settings: {risk}% per signal, {daily}% daily limit")
    return {"risk_pct": risk, "daily_loss_pct": daily}


class PracticeBalanceRequest(BaseModel):
    amount: Optional[float] = None   # None = use Deriv's real demo balance


@app.get("/settings/practice-balance")
def get_practice_balance(user=Depends(get_current_user)):
    import practice as pr
    me = db.get_user(user.username) or {}
    return {
        "amount":       me.get("practice_balance"),
        "active":       (me.get("trade_account_type") or "real") == "demo",
        "min":          pr.PRACTICE_MIN,
        "max":          pr.PRACTICE_MAX,
        "presets":      list(pr.PRACTICE_PRESETS),
    }


@app.post("/settings/practice-balance")
async def set_practice_balance(req: PracticeBalanceRequest, user=Depends(get_current_user)):
    """Set (or clear) the demo practice balance. Snapshots the real Deriv demo
    balance now, so later gains and losses carry over (see practice.py)."""
    import practice as pr
    from brokers.deriv_trading_service import DerivTradingService
    if req.amount is None:
        await asyncio.to_thread(db.set_practice_balance, user.username, None, None)
        return {"amount": None}
    amount = round(float(req.amount), 2)
    if not pr.PRACTICE_MIN <= amount <= pr.PRACTICE_MAX:
        raise HTTPException(status_code=400,
                            detail=f"Choose an amount from ${pr.PRACTICE_MIN:,.0f} to ${pr.PRACTICE_MAX:,.0f}.")
    token = await asyncio.to_thread(db.get_deriv_token, user.username)
    if not token:
        raise HTTPException(status_code=400, detail="Connect your Deriv account first.")
    svc = DerivTradingService(token=token, account_type="demo", max_retries=1)
    try:
        await svc.authenticate()
        info = await svc.get_account_info()
    except Exception:
        raise HTTPException(status_code=503, detail="Couldn't reach your Deriv demo account. Try again shortly.")
    finally:
        await svc.close()
    if not pr.is_virtual(info.get("account_id"), info.get("account_type")):
        raise HTTPException(status_code=400, detail="Couldn't find a Deriv demo account on this connection.")
    anchor = float(info.get("balance") or 0)
    await asyncio.to_thread(db.set_practice_balance, user.username, amount, anchor)
    logger.info(f"🧪 [{user.username}] practice balance ${amount:,.2f} (demo anchor ${anchor:,.2f})")
    return {"amount": amount}


class CloseTradeRequest(BaseModel):
    contract_id: str


@app.post("/trade/close")
async def close_trade(req: CloseTradeRequest, user=Depends(get_current_user)):
    """Close one of the user's open trades at market, from the app.

    Works without an active subscription: someone whose plan lapsed must still
    be able to exit. The user's own Deriv token is used, so only contracts on
    their own account can be found or sold. A bot position is recorded and
    settled exactly like a bot exit (daily loss limit, streaks, notification),
    with exit reason 'manual'."""
    from brokers.deriv_trading_service import DerivTradingService
    from core.trend_strategy import TREND_MAX_CONSECUTIVE_LOSSES
    from position_sizing import effective_daily_loss_pct

    cid = re.sub(r"\D", "", req.contract_id or "")
    if not cid:
        raise HTTPException(status_code=400, detail="Invalid contract.")
    token, account_type = await asyncio.to_thread(_get_user_deriv_context, user.username)
    svc = DerivTradingService(token=token, account_type=account_type, max_retries=1)
    try:
        await svc.authenticate()
        try:
            poc = await svc.get_contract(cid)
        except Exception:
            poc = None
        if not poc or not poc.get("contract_id"):
            raise HTTPException(status_code=404, detail="Trade not found on your Deriv account.")
        if poc.get("is_sold") in (1, True, "1") or poc.get("status") in ("won", "lost", "sold"):
            raise HTTPException(status_code=409, detail="This trade has already closed.")
        if not poc.get("is_valid_to_sell", 1):
            raise HTTPException(
                status_code=409,
                detail=poc.get("validation_error") or "Deriv can't close this trade right now. Try again shortly.",
            )
        try:
            await svc.sell_contract(cid)
        except Exception as e:
            msg = str(e)
            if "market is presently closed" in msg.lower() or "MarketIsClosed" in msg:
                raise HTTPException(status_code=409, detail="The gold market is closed. You can close this trade when it reopens.")
            raise HTTPException(status_code=502, detail=f"Deriv didn't close the trade: {msg}")
        poc = await svc.get_contract(cid)
    finally:
        await svc.close()

    profit = float(poc.get("profit", 0) or 0)
    sold_for = poc.get("sell_price") or poc.get("bid_price")
    pos = await asyncio.to_thread(db.get_trend_position, cid, user.username)
    if pos and pos.get("status") == "open":
        claimed = await asyncio.to_thread(db.close_trend_position, cid, user.username,
                                          int(time.time()), profit, "manual")
        if claimed:
            daily_pct = effective_daily_loss_pct(
                (await asyncio.to_thread(db.get_user_risk_settings, user.username))["daily_loss_pct"])
            await trading_bot._settle_contract(cid, profit, user.username,
                                               TREND_MAX_CONSECUTIVE_LOSSES, daily_pct)
    logger.info(f"✋ [{user.username}] closed {cid} manually | pnl={profit:+.2f}")
    return {"closed": True, "contract_id": cid, "profit": round(profit, 2),
            "sold_for": sold_for}


@app.post("/trade")
async def place_trade(req: TradeRequest, user=Depends(_require_subscription)):
    from brokers.deriv_trading_service import DerivTradingService
    from position_sizing import MAX_STAKE

    if not req.contract_type or req.contract_type.upper() not in ("CALL", "PUT"):
        raise HTTPException(status_code=400, detail="Invalid contract_type.")
    if not req.amount or req.amount <= 0:
        raise HTTPException(status_code=400, detail="amount must be positive.")
    if req.amount > MAX_STAKE:
        raise HTTPException(status_code=400, detail=f"Stake cannot exceed ${MAX_STAKE:.2f}.")

    # Manual trades must respect the same circuit breaker the bot enforces
    # on itself — otherwise a tripped user could route around it by hand.
    risk = (await asyncio.to_thread(db.get_user_risk_state, user.username))
    if risk["circuit_broken"]:
        raise HTTPException(
            status_code=403,
            detail="Trading is paused for today after hitting your risk limit. Resumes at midnight UTC.",
        )

    token, account_type = (await asyncio.to_thread(_get_user_deriv_context, user.username))
    service = DerivTradingService(token=token, account_type=account_type, max_retries=2)
    try:
        await service.authenticate()
        result = await service.place_order(
            contract_type=req.contract_type.upper(),
            amount=req.amount, duration=5, symbol=req.symbol,
        )
        # Hand off to the bot's own settlement path so this trade counts
        # toward daily P&L / consecutive-loss tracking exactly like an
        # automated one — monitor opens its own fresh connections per poll.
        contract_id = result.get("buy", {}).get("contract_id")
        if contract_id:
            asyncio.create_task(
                trading_bot._monitor_contract(
                    token, account_type, contract_id, req.amount, user.username
                )
            )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Trade failed: {str(e)}")
    finally:
        await service.close()


# ── Subscription / payments ────────────────────────────────────────────────────

@app.get("/subscription/status")
def get_subscription_status(user=Depends(get_current_user)):
    """Return the user's current subscription status."""
    admin = db.is_admin(user.username)
    if admin:
        return {"active": True, "plan": "admin", "is_admin": True}
    sub = db.get_active_subscription(user.username)
    if sub:
        return {
            "active":     True,
            "plan":       sub["plan"],
            "expires_at": sub.get("expires_at"),
            "is_admin":   False,
            "cover":      _latest_cover_award(user.username),
        }
    return {"active": False, "is_admin": False}


@app.get("/session")
def get_session(user=Depends(get_current_user)):
    """
    Consolidated post-login info: 2FA status + subscription status in one
    round trip instead of two separate requests. The splash-screen biometric
    flow and the login screen both used to fire /2fa/status and
    /subscription/status as two calls (even when parallelized, that's still
    two full request/response round trips) — every extra request adds real
    latency on a cold Render start, where connection setup dominates.
    """
    tfa_data = db.get_totp_data(user.username)
    tfa_enabled = bool(tfa_data and tfa_data.get("totp_enabled"))

    admin = db.is_admin(user.username)
    if admin:
        subscription_active, plan = True, "admin"
    else:
        sub = db.get_active_subscription(user.username)
        subscription_active, plan = bool(sub), (sub["plan"] if sub else None)

    survey_completed = db.get_survey_completed(user.username)

    return {
        "tfa_enabled":         tfa_enabled,
        "subscription_active": subscription_active,
        "plan":                plan,
        "is_admin":            admin,
        "survey_completed":    survey_completed,
    }


@app.get("/subscription/pending")
def get_pending_payment(user=Depends(get_current_user)):
    """Authoritative check for an unresolved order — the mobile dashboard's
    "resume this payment" banner is seeded from this, not only from its own
    local cache, so a cleared app / reinstalled device / a crash before that
    cache was written never leaves a real order with no way back to it."""
    sub = db.get_unresolved_subscription_for_user(user.username)
    if not sub:
        return {"pending": None}

    method = db.get_payment_method(sub["payment_method_id"]) if sub.get("payment_method_id") else None
    if method:
        currency_code = method["crypto_currency"] if method["type"] == "crypto" else method["bank_currency"]
    else:
        currency_code = None

    return {
        "pending": {
            "payment_id":       sub["payment_id"],
            "plan":             sub["plan"],
            "plan_label":       _plan_label(sub["plan"]),
            "plan_period":      _plan_period(sub["plan"]),
            "status":           sub["status"],
            "price_usd":        sub["price_usd"],
            "pay_amount":       sub["pay_amount"],
            "pay_currency":     sub["pay_currency"],
            "currency_code":    currency_code,
            "pay_address":      sub["pay_address"],
            "method_type":      sub["method_type"],
            "instructions":     method.get("instructions") if method else None,
            "bank_name":        method.get("bank_name") if method else None,
            "crypto_currency":  method.get("crypto_currency") if method else None,
            "logo_url":         method.get("logo_url") if method else None,
            "rejection_reason": sub.get("rejection_reason"),
        }
    }


def _plan_label(key: str) -> str:
    import payments
    p = payments.get_plan(key)
    return p["label"] if p else key.replace("_", " ").title()


def _plan_period(key: str) -> str:
    import payments
    p = payments.get_plan(key)
    return (p or {}).get("period") or ""


@app.get("/subscription/plans")
def subscription_plans():
    """Current plan prices, including any running promotion and when it ends.
    Public: the prices aren't secret, and the paywall can load them before the
    token is checked."""
    from payments import plans_payload
    return {**plans_payload(), "cover": _cover_terms()}


def _cover_terms() -> dict:
    """What each plan's cover gives, for the paywall (subscription_cover.py)."""
    import subscription_cover as sc
    return {
        "monthly": {"name": "Quiet Month Cover", "days": sc.QUIET_MONTH_DAYS},
        "yearly":  {"name": "Red Year Cover", "days": sc.RED_YEAR_DAYS},
        "min_balance": sc.MIN_BALANCE,
    }


def _latest_cover_award(username: str) -> dict | None:
    """The user's most recent cover that added free time, for the app."""
    try:
        for a in db.get_cover_awards(username):
            if int(a.get("days") or 0) > 0:
                return {"kind": a["kind"], "days": int(a["days"]),
                        "new_expires_at": a.get("new_expires_at"), "awarded_at": a.get("created_at")}
    except Exception as e:
        logger.warning(f"Cover award lookup failed for {username}: {e}")
    return None


@app.get("/subscription/methods")
def list_payment_methods(plan: Optional[str] = None, user=Depends(get_current_user)):
    """Enabled payment methods for the checkout picker. If `plan` is given,
    bank_transfer methods get a live-converted preview_amount/preview_currency
    so the user can compare methods before committing to one — omitted (not
    an error) when a rate isn't available or no plan was passed."""
    from payments import is_orderable, plan_price_usd

    methods = db.get_payment_methods(enabled_only=True)
    price_usd = plan_price_usd(plan) if plan and is_orderable(plan) else None
    if price_usd is not None:
        for m in methods:
            if m["type"] == "bank_transfer" and m.get("bank_currency"):
                converted = fx_rates.convert_from_usd(price_usd, m["bank_currency"])
                if converted is not None:
                    m["preview_amount"] = converted
                    m["preview_currency"] = m["bank_currency"]
    return {"methods": methods}


def _bank_payment_lines(method: dict) -> str:
    """Bank details for the payer, one "Label: value" line each (the app turns
    every line into its own copyable row), labelled for the method's rail."""
    rail = method.get("bank_rail") or "local"
    one_line = lambda v: ", ".join(p.strip() for p in str(v).splitlines() if p.strip())
    lines = [f'Bank: {method["bank_name"]}']
    if method.get("bank_address") and rail in ("wire", "swift"):
        lines.append(f'Bank Address: {one_line(method["bank_address"])}')
    lines.append(f'{"Beneficiary" if rail in ("wire", "swift") else "Account Name"}: '
                 f'{method["bank_account_name"]}')
    if method.get("beneficiary_address") and rail in ("wire", "swift"):
        lines.append(f'Beneficiary Address: {one_line(method["beneficiary_address"])}')
    if method.get("bank_account_number"):
        lines.append(f'Account Number: {method["bank_account_number"]}')
    if rail == "ach" and method.get("bank_account_type"):
        lines.append(f'Account Type: {str(method["bank_account_type"]).capitalize()}')
    if method.get("bank_routing_number"):
        label = {"ach": "ACH Routing Number", "wire": "Wire Routing Number (ABA)"}.get(
            rail, "Routing Number")
        lines.append(f'{label}: {method["bank_routing_number"]}')
    if method.get("bank_swift"):
        lines.append(f'SWIFT/BIC: {str(method["bank_swift"]).upper()}')
    if method.get("bank_iban"):
        lines.append(f'IBAN: {method["bank_iban"]}')
    return "\n".join(lines)


@app.post("/subscription/create")
def create_subscription(req: SubscriptionCreateRequest,
                              user=Depends(get_current_user)):
    """Create a pending order against an admin-configured payment method.
    No external processor — the user pays externally and submits proof for
    admin review via /subscription/proof."""
    from payments import is_orderable, plan_price_usd

    if not is_orderable(req.plan):
        raise HTTPException(status_code=400, detail="That plan isn't available any more. "
                                                    "Pull down to refresh the plans.")

    if db.get_active_subscription(user.username):
        raise HTTPException(status_code=400, detail="You already have an active subscription.")

    if db.get_pending_subscription_for_user(user.username):
        raise HTTPException(
            status_code=400,
            detail="You already have a payment in progress. Cancel it or wait for review.",
        )

    method = db.get_payment_method(req.payment_method_id)
    if not method:
        raise HTTPException(status_code=404, detail="Payment method not found.")
    if not method["enabled"]:
        raise HTTPException(status_code=400, detail="This payment method is no longer available.")

    price_usd = plan_price_usd(req.plan)
    payment_id = uuid.uuid4().hex

    if method["type"] == "crypto":
        pay_address    = method["crypto_address"] or ""
        pay_currency   = f'{method["crypto_currency"]} ({method["crypto_network"]})'
        pay_amount     = price_usd
        currency_code  = method["crypto_currency"]
    else:  # bank_transfer
        currency_code = method["bank_currency"]
        pay_amount = fx_rates.convert_from_usd(price_usd, currency_code)
        if pay_amount is None:
            raise HTTPException(
                status_code=503,
                detail="Live exchange rate is temporarily unavailable. Please try again shortly.",
            )
        pay_address  = _bank_payment_lines(method)
        rail = method.get("bank_rail") or "local"
        pay_currency = f'{RAIL_LABELS.get(rail, "Bank Transfer")} ({currency_code})'

    db.create_pending_subscription(
        username=user.username,
        plan=req.plan,
        payment_id=payment_id,
        payment_method_id=method["id"],
        method_type=method["type"],
        pay_address=pay_address,
        pay_amount=pay_amount,
        pay_currency=pay_currency,
        price_usd=price_usd,
    )

    return {
        "payment_id":   payment_id,
        "plan":         req.plan,
        "plan_label":   _plan_label(req.plan),
        "plan_period":  _plan_period(req.plan),
        "price_usd":    price_usd,
        "pay_amount":   pay_amount,
        "pay_currency": pay_currency,
        "currency_code": currency_code,
        "pay_address":  pay_address,
        "method_type":  method["type"],
        "instructions": method.get("instructions"),
        "bank_name":    method.get("bank_name"),
        "crypto_currency": method.get("crypto_currency"),
        "logo_url":     method.get("logo_url"),
    }


@app.get("/subscription/poll/{payment_id}")
def poll_payment(payment_id: str, user=Depends(get_current_user)):
    """Client polls this every ~15s while a payment is in progress. Returns
    the order's own status — 'pending'|'pending_review'|'active'|'rejected'|'cancelled'."""
    sub = db.get_subscription_by_payment(payment_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Payment not found.")
    if sub["username"] != user.username and not db.is_admin(user.username):
        raise HTTPException(status_code=403, detail="Not your payment.")

    return {
        "status":           sub["status"],
        "plan":             sub["plan"],
        "expires_at":       sub.get("expires_at"),
        "rejection_reason": sub.get("rejection_reason"),
    }


class CancelPaymentRequest(BaseModel):
    payment_id: str

@app.post("/subscription/cancel")
def cancel_subscription(req: CancelPaymentRequest, user=Depends(get_current_user)):
    """User-initiated cancel of a pending payment they no longer want to complete.
    Deliberately only works while status=='pending' — once proof is submitted
    (status=='pending_review'), only admin approve/reject should resolve it."""
    sub = db.get_subscription_by_payment(req.payment_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Payment not found.")
    if sub["username"] != user.username:
        raise HTTPException(status_code=403, detail="Not your payment.")
    if sub["status"] != "pending":
        raise HTTPException(status_code=400, detail=f"Cannot cancel a {sub['status']} payment.")
    db.cancel_pending_subscription(req.payment_id, user.username)
    return {"ok": True}


@app.post("/subscription/proof")
async def submit_payment_proof(req: SubmitProofRequest, user=Depends(get_current_user)):
    """User submits a payment screenshot (+ optional reference/ID) for admin review."""
    from rate_limit import payment_proof_limiter
    payment_proof_limiter.check(user.username.lower())

    sub = (await asyncio.to_thread(db.get_subscription_by_payment, req.payment_id))
    if not sub:
        raise HTTPException(status_code=404, detail="Payment not found.")
    if sub["username"] != user.username:
        raise HTTPException(status_code=403, detail="Not your payment.")
    if sub["status"] not in ("pending", "rejected"):
        raise HTTPException(status_code=400, detail=f"Cannot submit proof for a {sub['status']} payment.")
    # The screenshot is what an admin actually verifies a transfer against;
    # a typed reference is easy to get wrong and many bank apps don't show one.
    if not req.image_base64:
        raise HTTPException(status_code=400, detail="A screenshot of your payment is required.")

    image_url = None
    if req.image_base64:
        try:
            image_bytes = base64.b64decode(req.image_base64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid image data.")
        if len(image_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Image must be under 5MB.")
        try:
            # Blocking `requests` call — offload it, same reasoning as the
            # avatar upload above.
            image_url = await asyncio.to_thread(storage.upload_payment_proof, req.payment_id, image_bytes, req.content_type)
        except Exception as e:
            logger.warning(f"Proof upload failed for {req.payment_id}: {e}")
            raise HTTPException(status_code=502, detail="Screenshot upload failed. Please try again.")

    (await asyncio.to_thread(db.submit_payment_proof, req.payment_id, req.reference.strip(), image_url))

    # notify_admins sends a blocking FCM push per admin device — offload it
    # too, and don't let a slow/failed push turn a successful proof
    # submission into a 500 for the user.
    try:
        await asyncio.to_thread(
            notif.notify_admins,
            "New Payment Submitted for Review",
            f"{user.username} | {sub['plan'].capitalize()} Plan | ${sub['price_usd']:.2f}",
            {"type": "payment_review", "payment_id": req.payment_id},
        )
    except Exception as e:
        logger.warning(f"notify_admins failed for payment {req.payment_id}: {e}")

    return {"status": "pending_review"}


@app.get("/subscription/proof_image/{payment_id}")
async def get_payment_proof_image(payment_id: str, user=Depends(get_current_user)):
    """Authorized proxy for a proof screenshot — the storage bucket is private."""
    sub = (await asyncio.to_thread(db.get_subscription_by_payment, payment_id))
    if not sub:
        raise HTTPException(status_code=404, detail="Payment not found.")
    if sub["username"] != user.username and not (await asyncio.to_thread(db.is_admin, user.username)):
        raise HTTPException(status_code=403, detail="Not your payment.")
    if not sub.get("proof_image_url"):
        raise HTTPException(status_code=404, detail="No screenshot was submitted for this payment.")

    try:
        image_bytes, content_type = await asyncio.to_thread(storage.get_payment_proof_bytes, sub["proof_image_url"])
    except Exception as e:
        logger.warning(f"Proof retrieval failed for {payment_id}: {e}")
        raise HTTPException(status_code=502, detail="Could not retrieve screenshot.")

    return Response(content=image_bytes, media_type=content_type)


# ── Admin endpoints ────────────────────────────────────────────────────────────

class AdminGrantRequest(BaseModel):
    username: str
    plan:     str  # monthly | yearly | lifetime

class AdminRevokeRequest(BaseModel):
    sub_id: int

class AdminSetAdminRequest(BaseModel):
    username: str
    value:    bool

class AdminPaymentMethodRequest(BaseModel):
    type:  str  # "crypto" | "bank_transfer"
    label: str
    enabled: bool = True
    sort_order: int = 0
    instructions: Optional[str] = None
    crypto_address:  Optional[str] = None
    crypto_network:  Optional[str] = None
    crypto_currency: Optional[str] = None
    bank_name:           Optional[str] = None
    bank_account_name:   Optional[str] = None
    bank_account_number: Optional[str] = None
    bank_routing_number: Optional[str] = None
    bank_swift:          Optional[str] = None
    bank_iban:           Optional[str] = None
    bank_currency:       Optional[str] = None
    # How a bank method is paid: local | ach | wire | swift (see database.BANK_RAILS)
    bank_rail:           Optional[str] = None
    bank_account_type:   Optional[str] = None   # ACH: checking | savings
    bank_address:        Optional[str] = None   # wire / SWIFT
    beneficiary_address: Optional[str] = None   # wire / SWIFT

class AdminPaymentMethodUpdateRequest(AdminPaymentMethodRequest):
    id: int

class AdminPaymentMethodDeleteRequest(BaseModel):
    id: int

class AdminSubActionRequest(BaseModel):
    sub_id: int

class AdminSubRejectRequest(BaseModel):
    sub_id: int
    reason: str


@app.get("/admin/stats")
def admin_stats(user=Depends(_require_admin)):
    return db.admin_get_stats()


@app.get("/admin/users")
def admin_users(user=Depends(_require_admin)):
    return {"users": db.admin_get_users()}


@app.get("/admin/subscriptions")
def admin_subscriptions(user=Depends(_require_admin)):
    return {"subscriptions": db.admin_get_subscriptions()}


@app.get("/admin/cover-awards")
def admin_cover_awards(user=Depends(_require_admin)):
    """Every cover decision (free time given or not, and why)."""
    return {"awards": db.get_cover_awards()}


@app.get("/admin/touch-lab")
def admin_touch_lab(user=Depends(_require_admin)):
    """Research only: One Touch quotes logged at signals and demo forward-test
    results (core/touch_lab.py)."""
    from core import touch_lab
    return touch_lab.report()


@app.post("/admin/grant")
def admin_grant(req: AdminGrantRequest, user=Depends(_require_admin)):
    from payments import is_orderable
    if not is_orderable(req.plan):
        raise HTTPException(status_code=400, detail="Invalid plan.")
    if not db.get_user(req.username):
        raise HTTPException(status_code=404, detail="User not found.")
    db.admin_grant_subscription(req.username, req.plan)
    logger.info(f"Admin {user.username} granted {req.plan} to {req.username}")
    return {"ok": True}


@app.post("/admin/revoke")
def admin_revoke(req: AdminRevokeRequest, user=Depends(_require_admin)):
    db.admin_revoke_subscription(req.sub_id)
    partners.on_subscription_revoked(req.sub_id)
    logger.info(f"Admin {user.username} revoked subscription {req.sub_id}")
    return {"ok": True}


RAIL_LABELS = {
    "local": "Bank Transfer",
    "ach":   "ACH Transfer",
    "wire":  "Wire Transfer",
    "swift": "International Wire (SWIFT)",
}


def _clean(v: Optional[str]) -> Optional[str]:
    v = (v or "").strip()
    return v or None


def _bank_extras(req: AdminPaymentMethodRequest) -> dict:
    """The rail-specific columns, normalised; all None for crypto."""
    if req.type != "bank_transfer":
        return {"bank_rail": None, "bank_account_type": None,
                "bank_address": None, "beneficiary_address": None}
    return {
        "bank_rail":           (req.bank_rail or "local").strip().lower(),
        "bank_account_type":   (_clean(req.bank_account_type) or "").lower() or None,
        "bank_address":        _clean(req.bank_address),
        "beneficiary_address": _clean(req.beneficiary_address),
    }


def _validate_payment_method_fields(req: AdminPaymentMethodRequest):
    def bad(msg):
        raise HTTPException(status_code=400, detail=msg)

    if req.type not in ("crypto", "bank_transfer"):
        bad("type must be 'crypto' or 'bank_transfer'.")
    if not req.label.strip():
        bad("label is required.")
    if req.type == "crypto":
        if not req.crypto_address or not req.crypto_currency:
            bad("crypto_address and crypto_currency are required.")
        return

    rail = (req.bank_rail or "local").strip().lower()
    if rail not in db.BANK_RAILS:
        bad("bank_rail must be one of: local, ach, wire, swift.")
    if not _clean(req.bank_name) or not _clean(req.bank_account_name):
        bad("Bank name and account name are required.")
    routing = re.sub(r"\s", "", req.bank_routing_number or "")
    swift = re.sub(r"\s", "", req.bank_swift or "").upper()
    currency = (req.bank_currency or "").strip().upper()

    if rail in ("ach", "wire"):
        if currency != "USD":
            bad("ACH and US wire transfers are in USD. Set the currency to USD.")
        if not _clean(req.bank_account_number):
            bad("Account number is required.")
        if not re.fullmatch(r"\d{9}", routing):
            bad("A US routing number (ABA) is 9 digits.")
    if rail == "ach" and (req.bank_account_type or "").strip().lower() not in ("checking", "savings"):
        bad("Choose the account type: checking or savings.")
    if rail in ("wire", "swift"):
        if not _clean(req.bank_address):
            bad("Bank address is required for wire transfers.")
        if not _clean(req.beneficiary_address):
            bad("Beneficiary address is required for wire transfers.")
    if rail == "swift":
        if not currency:
            bad("Currency is required.")
        if not re.fullmatch(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?", swift):
            bad("A SWIFT/BIC code is 8 or 11 letters and numbers.")
        if not _clean(req.bank_account_number) and not _clean(req.bank_iban):
            bad("Add an account number or an IBAN.")
    if rail == "local":
        if not currency:
            bad("Currency is required.")
        if not _clean(req.bank_account_number):
            bad("Account number is required.")


@app.get("/admin/payment_methods")
def admin_list_payment_methods(user=Depends(_require_admin)):
    return {"methods": db.get_payment_methods(enabled_only=False)}


@app.post("/admin/payment_methods/create")
async def admin_create_payment_method(req: AdminPaymentMethodRequest, user=Depends(_require_admin)):
    _validate_payment_method_fields(req)
    # Blocking `requests` call to CoinGecko — offload it so it doesn't stall
    # the single-worker event loop (this was the direct cause of the admin
    # panel timing out right after saving a payment method).
    logo_url = await asyncio.to_thread(coingecko.fetch_logo_url, req.crypto_currency) if req.type == "crypto" else None
    method_id = (await asyncio.to_thread(db.create_payment_method, type=req.type, label=req.label, enabled=req.enabled, sort_order=req.sort_order,
        instructions=req.instructions,
        crypto_address=req.crypto_address, crypto_network=req.crypto_network, crypto_currency=req.crypto_currency,
        bank_name=req.bank_name, bank_account_name=req.bank_account_name, bank_account_number=req.bank_account_number,
        bank_routing_number=req.bank_routing_number, bank_swift=req.bank_swift, bank_iban=req.bank_iban,
        bank_currency=req.bank_currency, logo_url=logo_url,
        **_bank_extras(req)))
    return {"id": method_id}


@app.post("/admin/payment_methods/update")
async def admin_update_payment_method(req: AdminPaymentMethodUpdateRequest, user=Depends(_require_admin)):
    if not (await asyncio.to_thread(db.get_payment_method, req.id)):
        raise HTTPException(status_code=404, detail="Payment method not found.")
    _validate_payment_method_fields(req)
    logo_url = await asyncio.to_thread(coingecko.fetch_logo_url, req.crypto_currency) if req.type == "crypto" else None
    (await asyncio.to_thread(db.update_payment_method, req.id, type=req.type, label=req.label, enabled=req.enabled, sort_order=req.sort_order,
        instructions=req.instructions,
        crypto_address=req.crypto_address, crypto_network=req.crypto_network, crypto_currency=req.crypto_currency,
        bank_name=req.bank_name, bank_account_name=req.bank_account_name, bank_account_number=req.bank_account_number,
        bank_routing_number=req.bank_routing_number, bank_swift=req.bank_swift, bank_iban=req.bank_iban,
        bank_currency=req.bank_currency, logo_url=logo_url,
        **_bank_extras(req)))
    return {"ok": True}


@app.post("/admin/payment_methods/delete")
def admin_delete_payment_method(req: AdminPaymentMethodDeleteRequest, user=Depends(_require_admin)):
    db.delete_payment_method(req.id)
    return {"ok": True}


class AdminCleanupRequest(BaseModel):
    dry_run: bool = True


@app.post("/admin/subscriptions/cleanup")
def admin_cleanup_subscriptions(req: AdminCleanupRequest, user=Depends(_require_admin)):
    """Preview (dry_run) or remove orders that never involved a payment."""
    result = db.cleanup_subscriptions(dry_run=req.dry_run)
    if not req.dry_run:
        logger.info(f"Admin {user.username} cleaned up {result['total']} unpaid orders: {result}")
    return result


@app.post("/admin/subscriptions/approve")
async def admin_approve_subscription(req: AdminSubActionRequest, user=Depends(_require_admin)):
    sub = (await asyncio.to_thread(db.get_subscription_by_id, req.sub_id))
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    if sub["status"] != "pending_review":
        raise HTTPException(status_code=400, detail=f"Cannot approve a {sub['status']} payment.")
    (await asyncio.to_thread(db.admin_approve_subscription, req.sub_id, sub["plan"], user.username))
    logger.info(f"Admin {user.username} approved subscription {req.sub_id} ({sub['username']}, {sub['plan']})")
    # Referral partner commission, if this user was referred. Never raises.
    await asyncio.to_thread(partners.on_subscription_approved, req.sub_id)
    try:
        await asyncio.to_thread(
            notif.notify_user,
            sub["username"], "Subscription Activated",
            f"Your {sub['plan']} subscription is now active. Welcome to Velau.",
            {"type": "subscription_approved"},
        )
    except Exception as e:
        logger.warning(f"notify_user failed for approval of subscription {req.sub_id}: {e}")
    return {"ok": True}


@app.post("/admin/subscriptions/reject")
async def admin_reject_subscription(req: AdminSubRejectRequest, user=Depends(_require_admin)):
    sub = (await asyncio.to_thread(db.get_subscription_by_id, req.sub_id))
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    if sub["status"] != "pending_review":
        raise HTTPException(status_code=400, detail=f"Cannot reject a {sub['status']} payment.")
    if not req.reason.strip():
        raise HTTPException(status_code=400, detail="A rejection reason is required.")
    (await asyncio.to_thread(db.admin_reject_subscription, req.sub_id, user.username, req.reason.strip()))
    logger.info(f"Admin {user.username} rejected subscription {req.sub_id} ({sub['username']}): {req.reason}")
    try:
        await asyncio.to_thread(
            notif.notify_user,
            sub["username"], "Payment Rejected",
            req.reason.strip(),
            {"type": "subscription_rejected"},
        )
    except Exception as e:
        logger.warning(f"notify_user failed for rejection of subscription {req.sub_id}: {e}")
    return {"ok": True}


@app.post("/admin/set_admin")
def admin_set_admin(req: AdminSetAdminRequest, user=Depends(_require_admin)):
    if not db.get_user(req.username):
        raise HTTPException(status_code=404, detail="User not found.")
    db.set_admin(req.username, req.value)
    return {"ok": True}


class AdminResetCircuitBreakerRequest(BaseModel):
    username: str


@app.post("/admin/reset_circuit_breaker")
def admin_reset_circuit_breaker(
    req: AdminResetCircuitBreakerRequest, user=Depends(_require_admin)
):
    if not db.get_user(req.username):
        raise HTTPException(status_code=404, detail="User not found.")
    db.reset_user_circuit_breaker(req.username)
    logger.info(f"Admin {user.username} manually reset circuit breaker for {req.username}")
    return {"ok": True}


# ── 2FA endpoints ──────────────────────────────────────────────────────────────

class TwoFACodeRequest(BaseModel):
    code: str


@app.get("/2fa/status")
def get_2fa_status(user=Depends(get_current_user)):
    data = db.get_totp_data(user.username)
    return {"enabled": bool(data and data.get("totp_enabled"))}


@app.get("/2fa/setup")
def setup_2fa(user=Depends(get_current_user)):
    import pyotp
    data = db.get_totp_data(user.username)
    # Refuse to overwrite an already-active secret — user must disable first
    if data and data.get("totp_enabled"):
        raise HTTPException(
            status_code=400,
            detail="2FA is already enabled. Disable it before setting up a new authenticator."
        )
    secret = pyotp.random_base32()
    db.save_totp_secret(user.username, secret)
    uri = pyotp.TOTP(secret).provisioning_uri(user.username, issuer_name="Velau")
    return {"secret": secret, "uri": uri}


@app.post("/2fa/enable")
def enable_2fa(req: TwoFACodeRequest, user=Depends(get_current_user)):
    import pyotp
    twofa_limiter.check(user.username)
    data = db.get_totp_data(user.username)
    if not data or not data.get("totp_secret"):
        raise HTTPException(status_code=400, detail="Run /2fa/setup first.")
    if not pyotp.TOTP(data["totp_secret"]).verify(req.code, valid_window=1):
        raise HTTPException(status_code=400, detail="Invalid code.")
    twofa_limiter.reset(user.username)
    db.enable_totp(user.username)
    return {"ok": True}


@app.post("/2fa/verify")
def verify_2fa(req: TwoFACodeRequest, user=Depends(get_current_user)):
    import pyotp
    data = db.get_totp_data(user.username)
    if not data or not data.get("totp_enabled"):
        return {"valid": True}
    twofa_limiter.check(user.username)
    valid = pyotp.TOTP(data["totp_secret"]).verify(req.code, valid_window=1)
    if valid:
        twofa_limiter.reset(user.username)
    return {"valid": valid}


@app.post("/2fa/disable")
def disable_2fa(req: TwoFACodeRequest, user=Depends(get_current_user)):
    import pyotp
    twofa_limiter.check(user.username)
    data = db.get_totp_data(user.username)
    if not data or not data.get("totp_secret"):
        raise HTTPException(status_code=400, detail="2FA is not set up.")
    if not pyotp.TOTP(data["totp_secret"]).verify(req.code, valid_window=1):
        raise HTTPException(status_code=400, detail="Invalid code.")
    twofa_limiter.reset(user.username)
    db.disable_totp(user.username)
    return {"ok": True}