"""
database.py — persistent storage layer.

PostgreSQL on Render (DATABASE_URL), SQLite fallback for local dev.

Tables:
  users         — auth credentials + encrypted Deriv token per user
  signals       — strategy signals
  trade_results — trade outcomes per user
"""
import os
import json
import logging
import time
from contextlib import contextmanager

logger = logging.getLogger("Database")

DATABASE_URL  = os.getenv("DATABASE_URL", "")
_USE_POSTGRES = bool(DATABASE_URL)

if _USE_POSTGRES:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import ThreadedConnectionPool
    logger.info("✅ Using PostgreSQL (persistent)")
    import threading
    # Connections are reused across requests: opening one means TCP + TLS +
    # auth from Render (Oregon) to Supabase (Ireland), about a second.
    #
    # minconn must be raised AFTER construction. psycopg2 only keeps a
    # returned connection while fewer than `minconn` are idle, so with the
    # old ThreadedConnectionPool(0, 10) every connection was closed on return
    # and every query paid the full handshake. Passing minconn to the
    # constructor would instead open connections at import time and crash
    # startup if Supabase were briefly unreachable; setting it afterwards
    # keeps lazy connects while still retaining idle ones.
    _POOL_MAX = 10
    _pool = ThreadedConnectionPool(
        0, _POOL_MAX, DATABASE_URL,
        # Detect connections dropped while idle instead of hanging on them.
        keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
        connect_timeout=10,
    )
    _pool.minconn = _POOL_MAX
    # psycopg2 raises "connection pool exhausted" when all are in use; wait
    # for a free one instead.
    _pool_slots = threading.BoundedSemaphore(_POOL_MAX)
    # Connections idle longer than this are checked with a cheap query before
    # use, so a write (e.g. recording a newly opened trade) never lands on a
    # connection the server dropped while it sat idle.
    _PING_AFTER_IDLE = 30.0
    _last_used: dict[int, float] = {}
else:
    import sqlite3
    logger.warning("⚠️  DATABASE_URL not set — falling back to SQLite")



PAYMENT_METHOD_EXTRA_COLUMNS = [
    ("logo_url", "TEXT DEFAULT NULL"),
    ("bank_rail", "TEXT DEFAULT NULL"),
    ("bank_account_type", "TEXT DEFAULT NULL"),
    ("bank_address", "TEXT DEFAULT NULL"),
    ("beneficiary_address", "TEXT DEFAULT NULL"),
]

def _checkout():
    """Get a live pooled connection, replacing any that died while idle."""
    for _ in range(3):
        conn = _pool.getconn()
        if conn.closed:
            _pool.putconn(conn, close=True)
            continue
        if time.monotonic() - _last_used.get(id(conn), 0.0) > _PING_AFTER_IDLE:
            try:
                conn.autocommit = True
                with conn.cursor() as c:
                    c.execute("SELECT 1")
            except Exception:
                _last_used.pop(id(conn), None)
                _pool.putconn(conn, close=True)
                continue
        return conn
    return _pool.getconn()


@contextmanager
def get_conn(autocommit: bool = False):
    """autocommit=True is for single read queries: psycopg2 otherwise wraps
    every statement in BEGIN ... COMMIT, which costs two extra round trips to
    the database (Render in Oregon, Supabase in Ireland: ~140 ms each)."""
    if _USE_POSTGRES:
        _pool_slots.acquire()
        try:
            conn = _checkout()
            conn.autocommit = autocommit
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        except Exception:
            _pool_slots.release()
            raise
    else:
        conn = _sqlite_conn()
        cur  = conn.cursor()
    broken = False
    try:
        yield conn, cur
        conn.commit()
    except Exception as e:
        if _USE_POSTGRES and isinstance(e, (psycopg2.OperationalError, psycopg2.InterfaceError)):
            broken = True  # dead connection: discard it rather than reuse
        else:
            try:
                conn.rollback()
            except Exception:
                broken = True
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass
        if _USE_POSTGRES:
            try:
                dead = broken or bool(conn.closed)
                if dead:
                    _last_used.pop(id(conn), None)
                else:
                    _last_used[id(conn)] = time.monotonic()
                _pool.putconn(conn, close=dead)
            finally:
                _pool_slots.release()
        else:
            conn.close()


def _retry_dead_connection(fn):
    """Reads only: retry once if a pooled connection turned out to be dead
    (dropped by the server while idle). Safe because a read has no effects."""
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            if _USE_POSTGRES and isinstance(e, (psycopg2.OperationalError, psycopg2.InterfaceError)):
                logger.warning(f"DB connection dropped, retrying read: {type(e).__name__}")
                return fn(*args, **kwargs)
            raise
    return wrapper


def _sqlite_conn():
    for path in ["/tmp/users.db", "/var/tmp/users.db",
                 os.path.expanduser("~/users.db")]:
        try:
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            return c
        except Exception:
            continue
    raise RuntimeError("No writable SQLite path")


def _ph():
    return "%s" if _USE_POSTGRES else "?"


def init_db():
    with get_conn() as (conn, cur):
        if _USE_POSTGRES:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    username        TEXT PRIMARY KEY,
                    hashed_password TEXT NOT NULL,
                    deriv_token     TEXT DEFAULT NULL,
                    deriv_account   TEXT DEFAULT NULL,
                    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # Add columns if they don't exist (for existing deployments).
            # Use savepoints so a failed ALTER doesn't abort the transaction.
            for col, defn in [
                ("deriv_token",   "TEXT DEFAULT NULL"),
                ("deriv_account", "TEXT DEFAULT NULL"),
                ("is_admin",      "BOOLEAN DEFAULT FALSE"),
                ("totp_secret",   "TEXT DEFAULT NULL"),
                ("totp_enabled",  "BOOLEAN DEFAULT FALSE"),
                ("display_name",  "TEXT DEFAULT NULL"),
                ("avatar_url",    "TEXT DEFAULT NULL"),
                ("bot_enabled",   "BOOLEAN DEFAULT TRUE"),
                ("trade_account_type", "TEXT DEFAULT 'real'"),
                ("trading_experience",  "TEXT DEFAULT NULL"),
                ("risk_tolerance",      "TEXT DEFAULT NULL"),
                ("capital_range",       "TEXT DEFAULT NULL"),
                ("survey_completed_at", "TIMESTAMP DEFAULT NULL"),
                # Per-user risk settings; NULL means the bot default.
                ("risk_pct",            "REAL DEFAULT NULL"),
                ("daily_loss_pct",      "REAL DEFAULT NULL"),
                ("risk_ack_at",         "TIMESTAMP DEFAULT NULL"),
                # Demo practice balance: the amount chosen, and the real Deriv
                # demo balance at that moment (see practice.py).
                ("practice_balance",    "REAL DEFAULT NULL"),
                ("practice_anchor",     "REAL DEFAULT NULL"),
            ]:
                try:
                    cur.execute("SAVEPOINT add_col")
                    cur.execute(f"ALTER TABLE users ADD COLUMN {col} {defn}")
                    cur.execute("RELEASE SAVEPOINT add_col")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT add_col")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS signals (
                    id               SERIAL PRIMARY KEY,
                    symbol           TEXT,
                    type             TEXT,
                    price            REAL,
                    rsi              REAL,
                    bias             TEXT,
                    reason           TEXT,
                    confluence_score INTEGER DEFAULT 0,
                    username         TEXT DEFAULT NULL,
                    timestamp        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            for col, defn in [
                ("executed",      "BOOLEAN DEFAULT NULL"),
                ("features_json", "TEXT DEFAULT NULL"),
            ]:
                try:
                    cur.execute("SAVEPOINT add_col")
                    cur.execute(f"ALTER TABLE signals ADD COLUMN {col} {defn}")
                    cur.execute("RELEASE SAVEPOINT add_col")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT add_col")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trade_results (
                    id          SERIAL PRIMARY KEY,
                    contract_id TEXT,
                    won         BOOLEAN,
                    pnl         REAL,
                    symbol      TEXT DEFAULT '1HZ100V',
                    username    TEXT DEFAULT NULL,
                    timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(contract_id, username)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id           SERIAL PRIMARY KEY,
                    username     TEXT NOT NULL,
                    plan         TEXT NOT NULL,
                    status       TEXT NOT NULL DEFAULT 'pending',
                    payment_id   TEXT UNIQUE,
                    pay_address  TEXT,
                    pay_amount   REAL,
                    pay_currency TEXT,
                    price_usd    REAL,
                    expires_at   TIMESTAMP,
                    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            for col, defn in [
                ("payment_method_id", "INTEGER DEFAULT NULL"),
                ("method_type",       "TEXT DEFAULT NULL"),
                ("proof_reference",   "TEXT DEFAULT NULL"),
                ("proof_image_url",   "TEXT DEFAULT NULL"),
                ("reviewed_by",       "TEXT DEFAULT NULL"),
                ("reviewed_at",       "TIMESTAMP DEFAULT NULL"),
                ("rejection_reason",  "TEXT DEFAULT NULL"),
            ]:
                try:
                    cur.execute("SAVEPOINT add_col")
                    cur.execute(f"ALTER TABLE subscriptions ADD COLUMN {col} {defn}")
                    cur.execute("RELEASE SAVEPOINT add_col")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT add_col")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS fcm_tokens (
                    token      TEXT PRIMARY KEY,
                    username   TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_control (
                    id             INTEGER PRIMARY KEY CHECK (id = 1),
                    global_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    updated_by     TEXT,
                    updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                INSERT INTO bot_control (id, global_enabled) VALUES (1, TRUE)
                ON CONFLICT (id) DO NOTHING
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_risk_state (
                    username           TEXT PRIMARY KEY,
                    consecutive_losses INTEGER  NOT NULL DEFAULT 0,
                    circuit_broken     BOOLEAN  NOT NULL DEFAULT FALSE,
                    daily_pnl          REAL     NOT NULL DEFAULT 0,
                    opening_balance    REAL     DEFAULT NULL,
                    last_reset_date    DATE     DEFAULT NULL,
                    updated_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS password_resets (
                    id         SERIAL PRIMARY KEY,
                    username   TEXT NOT NULL,
                    code_hash  TEXT NOT NULL,
                    expires_at TIMESTAMP NOT NULL,
                    used       BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS payment_methods (
                    id                  SERIAL PRIMARY KEY,
                    type                TEXT NOT NULL,
                    label               TEXT NOT NULL,
                    enabled             BOOLEAN NOT NULL DEFAULT TRUE,
                    sort_order          INTEGER NOT NULL DEFAULT 0,
                    instructions        TEXT DEFAULT NULL,
                    crypto_address      TEXT DEFAULT NULL,
                    crypto_network      TEXT DEFAULT NULL,
                    crypto_currency     TEXT DEFAULT NULL,
                    bank_name           TEXT DEFAULT NULL,
                    bank_account_name   TEXT DEFAULT NULL,
                    bank_account_number TEXT DEFAULT NULL,
                    bank_routing_number TEXT DEFAULT NULL,
                    bank_swift          TEXT DEFAULT NULL,
                    bank_iban           TEXT DEFAULT NULL,
                    bank_currency       TEXT DEFAULT NULL,
                    created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trend_positions (
                    contract_id     TEXT NOT NULL,
                    username        TEXT NOT NULL,
                    sleeve          TEXT NOT NULL,
                    entry_bar_epoch BIGINT NOT NULL,
                    entry_price     REAL NOT NULL,
                    stop_mult       REAL NOT NULL,
                    initial_stop    REAL NOT NULL,
                    trail_stop      REAL DEFAULT NULL,
                    risk            REAL NOT NULL,
                    stake           REAL NOT NULL,
                    multiplier      INTEGER NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'open',
                    opened_at       BIGINT NOT NULL,
                    closed_at       BIGINT DEFAULT NULL,
                    pnl             REAL DEFAULT NULL,
                    exit_reason     TEXT DEFAULT NULL,
                    PRIMARY KEY (contract_id, username)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trend_entry_skips (
                    username    TEXT NOT NULL,
                    bar_epoch   BIGINT NOT NULL,
                    reason      TEXT NOT NULL,
                    detail      TEXT DEFAULT NULL,
                    created_at  BIGINT NOT NULL,
                    PRIMARY KEY (username, bar_epoch)
                )
            """)
            # Supabase exposes the public schema over its API: with RLS on and
            # no policy, only the app (the table's owner) can read it.
            cur.execute("ALTER TABLE trend_entry_skips ENABLE ROW LEVEL SECURITY")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trend_account_snapshots (
                    username     TEXT NOT NULL,
                    bar_epoch    BIGINT NOT NULL,
                    is_virtual   BOOLEAN NOT NULL,
                    balance      REAL NOT NULL,
                    risk_pct     REAL NOT NULL,
                    created_at   BIGINT NOT NULL,
                    PRIMARY KEY (username, bar_epoch)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS subscription_cover_awards (
                    subscription_id  INTEGER PRIMARY KEY,
                    username         TEXT NOT NULL,
                    kind             TEXT NOT NULL,
                    days             INTEGER NOT NULL,
                    reason           TEXT NOT NULL,
                    period_start     TIMESTAMP NOT NULL,
                    period_end       TIMESTAMP NOT NULL,
                    new_expires_at   TIMESTAMP DEFAULT NULL,
                    created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("ALTER TABLE trend_account_snapshots ENABLE ROW LEVEL SECURITY")
            cur.execute("ALTER TABLE subscription_cover_awards ENABLE ROW LEVEL SECURITY")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS support_tickets (
                    id            SERIAL PRIMARY KEY,
                    username      TEXT NOT NULL,
                    subject       TEXT NOT NULL,
                    category      TEXT NOT NULL,
                    status        TEXT NOT NULL DEFAULT 'open',
                    context_json  TEXT DEFAULT NULL,
                    user_unread   INTEGER NOT NULL DEFAULT 0,
                    admin_unread  INTEGER NOT NULL DEFAULT 0,
                    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS support_messages (
                    id               SERIAL PRIMARY KEY,
                    ticket_id        INTEGER NOT NULL,
                    username         TEXT NOT NULL,
                    sender           TEXT NOT NULL,
                    author           TEXT NOT NULL,
                    body             TEXT NOT NULL,
                    attachment_path  TEXT DEFAULT NULL,
                    created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_support_messages_ticket ON support_messages (ticket_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_support_tickets_user ON support_tickets (username)")
            cur.execute("ALTER TABLE support_tickets ENABLE ROW LEVEL SECURITY")
            cur.execute("ALTER TABLE support_messages ENABLE ROW LEVEL SECURITY")
            # Referral partners (partners.py).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS partners (
                    username        TEXT PRIMARY KEY,
                    status          TEXT NOT NULL DEFAULT 'pending',
                    code            TEXT UNIQUE,
                    full_name       TEXT NOT NULL,
                    phone           TEXT NOT NULL,
                    promote         TEXT DEFAULT NULL,
                    payout_method   TEXT DEFAULT NULL,
                    payout_details  TEXT DEFAULT NULL,
                    rate            REAL NOT NULL DEFAULT 0.5,
                    terms_version   TEXT NOT NULL,
                    accepted_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    applied_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    reviewed_at     TIMESTAMP DEFAULT NULL,
                    reviewed_by     TEXT DEFAULT NULL,
                    review_note     TEXT DEFAULT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS referrals (
                    referred_username  TEXT PRIMARY KEY,
                    partner_username   TEXT NOT NULL,
                    source             TEXT NOT NULL,
                    created_by         TEXT DEFAULT NULL,
                    created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS partner_commissions (
                    id                 SERIAL PRIMARY KEY,
                    subscription_id    INTEGER NOT NULL UNIQUE,
                    partner_username   TEXT NOT NULL,
                    referred_username  TEXT NOT NULL,
                    plan               TEXT NOT NULL,
                    amount_paid        REAL NOT NULL,
                    currency           TEXT NOT NULL,
                    price_usd          REAL DEFAULT NULL,
                    rate               REAL NOT NULL,
                    commission         REAL NOT NULL,
                    commission_usd     REAL DEFAULT NULL,
                    status             TEXT NOT NULL DEFAULT 'owed',
                    payout_id          INTEGER DEFAULT NULL,
                    void_reason        TEXT DEFAULT NULL,
                    created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS partner_payouts (
                    id                SERIAL PRIMARY KEY,
                    partner_username  TEXT NOT NULL,
                    currency          TEXT NOT NULL,
                    amount            REAL NOT NULL,
                    commission_count  INTEGER NOT NULL,
                    reference         TEXT DEFAULT NULL,
                    created_by        TEXT NOT NULL,
                    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_referrals_partner ON referrals (partner_username)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_commissions_partner ON partner_commissions (partner_username)")
            for t in ("partners", "referrals", "partner_commissions", "partner_payouts"):
                cur.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
            # Plans and sales, edited from Admin (payments.py).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS plans (
                    key         TEXT PRIMARY KEY,
                    label       TEXT NOT NULL,
                    usd         DOUBLE PRECISION NOT NULL,
                    days        INTEGER DEFAULT NULL,
                    period      TEXT NOT NULL,
                    badge       TEXT DEFAULT NULL,
                    sort        INTEGER NOT NULL DEFAULT 0,
                    active      INTEGER NOT NULL DEFAULT 1,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS promotions (
                    id          SERIAL PRIMARY KEY,
                    name        TEXT NOT NULL,
                    percent     INTEGER NOT NULL,
                    starts_at   TIMESTAMP NOT NULL,
                    ends_at     TIMESTAMP NOT NULL,
                    plan_keys   TEXT DEFAULT NULL,
                    active      INTEGER NOT NULL DEFAULT 1,
                    created_by  TEXT DEFAULT NULL,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("ALTER TABLE plans ENABLE ROW LEVEL SECURITY")
            cur.execute("ALTER TABLE promotions ENABLE ROW LEVEL SECURITY")
            _seed_pricing(cur, "%s")
            # Touch lab (core/touch_lab.py): research only, no user money.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS touch_lab_signals (
                    bar_epoch     BIGINT PRIMARY KEY,
                    side          INTEGER NOT NULL,
                    signal_price  DOUBLE PRECISION NOT NULL,
                    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    quoted_at     TIMESTAMP DEFAULT NULL,
                    traded_at     TIMESTAMP DEFAULT NULL,
                    gave_up_at    TIMESTAMP DEFAULT NULL,
                    note          TEXT DEFAULT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS touch_lab_quotes (
                    id          SERIAL PRIMARY KEY,
                    bar_epoch   BIGINT DEFAULT NULL,
                    side        INTEGER NOT NULL,
                    ref_price   DOUBLE PRECISION,
                    spot        DOUBLE PRECISION,
                    days        INTEGER NOT NULL,
                    pct         DOUBLE PRECISION NOT NULL,
                    ask         DOUBLE PRECISION,
                    payout      DOUBLE PRECISION,
                    error       TEXT DEFAULT NULL,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS touch_lab_trades (
                    id            SERIAL PRIMARY KEY,
                    bar_epoch     BIGINT NOT NULL,
                    days          INTEGER NOT NULL,
                    pct           DOUBLE PRECISION NOT NULL,
                    contract_id   TEXT NOT NULL,
                    barrier       DOUBLE PRECISION,
                    entry_spot    DOUBLE PRECISION,
                    stake         DOUBLE PRECISION NOT NULL,
                    payout        DOUBLE PRECISION,
                    expiry_epoch  BIGINT,
                    status        TEXT NOT NULL DEFAULT 'open',
                    profit        DOUBLE PRECISION DEFAULT NULL,
                    settled_at    TIMESTAMP DEFAULT NULL,
                    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (bar_epoch, days, pct)
                )
            """)
            for t in ("touch_lab_signals", "touch_lab_quotes", "touch_lab_trades"):
                cur.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
            _relabel_gold_trade_results(cur, "%s")
            for col, defn in PAYMENT_METHOD_EXTRA_COLUMNS:
                try:
                    cur.execute("SAVEPOINT add_col")
                    cur.execute(f"ALTER TABLE payment_methods ADD COLUMN {col} {defn}")
                    cur.execute("RELEASE SAVEPOINT add_col")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT add_col")
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    username        TEXT PRIMARY KEY,
                    hashed_password TEXT NOT NULL,
                    deriv_token     TEXT DEFAULT NULL,
                    deriv_account   TEXT DEFAULT NULL,
                    is_admin        INTEGER DEFAULT 0,
                    totp_secret     TEXT DEFAULT NULL,
                    totp_enabled    INTEGER DEFAULT 0,
                    display_name    TEXT DEFAULT NULL,
                    avatar_url      TEXT DEFAULT NULL,
                    bot_enabled     INTEGER DEFAULT 1,
                    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS signals (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol           TEXT,
                    type             TEXT,
                    price            REAL,
                    rsi              REAL,
                    bias             TEXT,
                    reason           TEXT,
                    confluence_score INTEGER DEFAULT 0,
                    username         TEXT DEFAULT NULL,
                    timestamp        DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trade_results (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    contract_id TEXT,
                    won         INTEGER,
                    pnl         REAL,
                    symbol      TEXT DEFAULT '1HZ100V',
                    username    TEXT DEFAULT NULL,
                    timestamp   DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(contract_id, username)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    username     TEXT NOT NULL,
                    plan         TEXT NOT NULL,
                    status       TEXT NOT NULL DEFAULT 'pending',
                    payment_id   TEXT UNIQUE,
                    pay_address  TEXT,
                    pay_amount   REAL,
                    pay_currency TEXT,
                    price_usd    REAL,
                    expires_at   DATETIME,
                    created_at   DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS fcm_tokens (
                    token      TEXT PRIMARY KEY,
                    username   TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_control (
                    id             INTEGER PRIMARY KEY CHECK (id = 1),
                    global_enabled INTEGER NOT NULL DEFAULT 1,
                    updated_by     TEXT,
                    updated_at     DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                INSERT OR IGNORE INTO bot_control (id, global_enabled) VALUES (1, 1)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_risk_state (
                    username           TEXT PRIMARY KEY,
                    consecutive_losses INTEGER NOT NULL DEFAULT 0,
                    circuit_broken     INTEGER NOT NULL DEFAULT 0,
                    daily_pnl          REAL    NOT NULL DEFAULT 0,
                    opening_balance    REAL    DEFAULT NULL,
                    last_reset_date    TEXT    DEFAULT NULL,
                    updated_at         DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS password_resets (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    username   TEXT NOT NULL,
                    code_hash  TEXT NOT NULL,
                    expires_at DATETIME NOT NULL,
                    used       INTEGER NOT NULL DEFAULT 0,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS payment_methods (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    type                TEXT NOT NULL,
                    label               TEXT NOT NULL,
                    enabled             INTEGER NOT NULL DEFAULT 1,
                    sort_order          INTEGER NOT NULL DEFAULT 0,
                    instructions        TEXT DEFAULT NULL,
                    crypto_address      TEXT DEFAULT NULL,
                    crypto_network      TEXT DEFAULT NULL,
                    crypto_currency     TEXT DEFAULT NULL,
                    bank_name           TEXT DEFAULT NULL,
                    bank_account_name   TEXT DEFAULT NULL,
                    bank_account_number TEXT DEFAULT NULL,
                    bank_routing_number TEXT DEFAULT NULL,
                    bank_swift          TEXT DEFAULT NULL,
                    bank_iban           TEXT DEFAULT NULL,
                    bank_currency       TEXT DEFAULT NULL,
                    created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at          DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            for col, defn in [
                ("display_name", "TEXT DEFAULT NULL"),
                ("avatar_url",   "TEXT DEFAULT NULL"),
                ("bot_enabled",  "INTEGER DEFAULT 1"),
                ("trade_account_type", "TEXT DEFAULT 'real'"),
                ("trading_experience",  "TEXT DEFAULT NULL"),
                ("risk_tolerance",      "TEXT DEFAULT NULL"),
                ("capital_range",       "TEXT DEFAULT NULL"),
                ("survey_completed_at", "DATETIME DEFAULT NULL"),
                ("risk_pct",            "REAL DEFAULT NULL"),
                ("daily_loss_pct",      "REAL DEFAULT NULL"),
                ("risk_ack_at",         "DATETIME DEFAULT NULL"),
                ("practice_balance",    "REAL DEFAULT NULL"),
                ("practice_anchor",     "REAL DEFAULT NULL"),
            ]:
                _add_col(cur, "users", col, defn)
            for col, defn in [
                ("confluence_score", "INTEGER DEFAULT 0"),
                ("username",         "TEXT DEFAULT NULL"),
                ("executed",         "INTEGER DEFAULT NULL"),
                ("features_json",    "TEXT DEFAULT NULL"),
            ]:
                _add_col(cur, "signals", col, defn)
            for col, defn in [
                ("symbol",   "TEXT DEFAULT '1HZ100V'"),
                ("username", "TEXT DEFAULT NULL"),
            ]:
                _add_col(cur, "trade_results", col, defn)
            for col, defn in [
                ("payment_method_id", "INTEGER DEFAULT NULL"),
                ("method_type",       "TEXT DEFAULT NULL"),
                ("proof_reference",   "TEXT DEFAULT NULL"),
                ("proof_image_url",   "TEXT DEFAULT NULL"),
                ("reviewed_by",       "TEXT DEFAULT NULL"),
                ("reviewed_at",       "DATETIME DEFAULT NULL"),
                ("rejection_reason",  "TEXT DEFAULT NULL"),
            ]:
                _add_col(cur, "subscriptions", col, defn)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trend_positions (
                    contract_id     TEXT NOT NULL,
                    username        TEXT NOT NULL,
                    sleeve          TEXT NOT NULL,
                    entry_bar_epoch INTEGER NOT NULL,
                    entry_price     REAL NOT NULL,
                    stop_mult       REAL NOT NULL,
                    initial_stop    REAL NOT NULL,
                    trail_stop      REAL DEFAULT NULL,
                    risk            REAL NOT NULL,
                    stake           REAL NOT NULL,
                    multiplier      INTEGER NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'open',
                    opened_at       INTEGER NOT NULL,
                    closed_at       INTEGER DEFAULT NULL,
                    pnl             REAL DEFAULT NULL,
                    exit_reason     TEXT DEFAULT NULL,
                    PRIMARY KEY (contract_id, username)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trend_entry_skips (
                    username    TEXT NOT NULL,
                    bar_epoch   INTEGER NOT NULL,
                    reason      TEXT NOT NULL,
                    detail      TEXT DEFAULT NULL,
                    created_at  INTEGER NOT NULL,
                    PRIMARY KEY (username, bar_epoch)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trend_account_snapshots (
                    username     TEXT NOT NULL,
                    bar_epoch    INTEGER NOT NULL,
                    is_virtual   INTEGER NOT NULL,
                    balance      REAL NOT NULL,
                    risk_pct     REAL NOT NULL,
                    created_at   INTEGER NOT NULL,
                    PRIMARY KEY (username, bar_epoch)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS subscription_cover_awards (
                    subscription_id  INTEGER PRIMARY KEY,
                    username         TEXT NOT NULL,
                    kind             TEXT NOT NULL,
                    days             INTEGER NOT NULL,
                    reason           TEXT NOT NULL,
                    period_start     DATETIME NOT NULL,
                    period_end       DATETIME NOT NULL,
                    new_expires_at   DATETIME DEFAULT NULL,
                    created_at       DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS support_tickets (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    username      TEXT NOT NULL,
                    subject       TEXT NOT NULL,
                    category      TEXT NOT NULL,
                    status        TEXT NOT NULL DEFAULT 'open',
                    context_json  TEXT DEFAULT NULL,
                    user_unread   INTEGER NOT NULL DEFAULT 0,
                    admin_unread  INTEGER NOT NULL DEFAULT 0,
                    created_at    DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at    DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS support_messages (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id        INTEGER NOT NULL,
                    username         TEXT NOT NULL,
                    sender           TEXT NOT NULL,
                    author           TEXT NOT NULL,
                    body             TEXT NOT NULL,
                    attachment_path  TEXT DEFAULT NULL,
                    created_at       DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_support_messages_ticket ON support_messages (ticket_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_support_tickets_user ON support_tickets (username)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS partners (
                    username        TEXT PRIMARY KEY,
                    status          TEXT NOT NULL DEFAULT 'pending',
                    code            TEXT UNIQUE,
                    full_name       TEXT NOT NULL,
                    phone           TEXT NOT NULL,
                    promote         TEXT DEFAULT NULL,
                    payout_method   TEXT DEFAULT NULL,
                    payout_details  TEXT DEFAULT NULL,
                    rate            REAL NOT NULL DEFAULT 0.5,
                    terms_version   TEXT NOT NULL,
                    accepted_at     DATETIME DEFAULT CURRENT_TIMESTAMP,
                    applied_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                    reviewed_at     DATETIME DEFAULT NULL,
                    reviewed_by     TEXT DEFAULT NULL,
                    review_note     TEXT DEFAULT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS referrals (
                    referred_username  TEXT PRIMARY KEY,
                    partner_username   TEXT NOT NULL,
                    source             TEXT NOT NULL,
                    created_by         TEXT DEFAULT NULL,
                    created_at         DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS partner_commissions (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    subscription_id    INTEGER NOT NULL UNIQUE,
                    partner_username   TEXT NOT NULL,
                    referred_username  TEXT NOT NULL,
                    plan               TEXT NOT NULL,
                    amount_paid        REAL NOT NULL,
                    currency           TEXT NOT NULL,
                    price_usd          REAL DEFAULT NULL,
                    rate               REAL NOT NULL,
                    commission         REAL NOT NULL,
                    commission_usd     REAL DEFAULT NULL,
                    status             TEXT NOT NULL DEFAULT 'owed',
                    payout_id          INTEGER DEFAULT NULL,
                    void_reason        TEXT DEFAULT NULL,
                    created_at         DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS partner_payouts (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    partner_username  TEXT NOT NULL,
                    currency          TEXT NOT NULL,
                    amount            REAL NOT NULL,
                    commission_count  INTEGER NOT NULL,
                    reference         TEXT DEFAULT NULL,
                    created_by        TEXT NOT NULL,
                    created_at        DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_referrals_partner ON referrals (partner_username)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_commissions_partner ON partner_commissions (partner_username)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS plans (
                    key         TEXT PRIMARY KEY,
                    label       TEXT NOT NULL,
                    usd         REAL NOT NULL,
                    days        INTEGER DEFAULT NULL,
                    period      TEXT NOT NULL,
                    badge       TEXT DEFAULT NULL,
                    sort        INTEGER NOT NULL DEFAULT 0,
                    active      INTEGER NOT NULL DEFAULT 1,
                    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS promotions (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    name        TEXT NOT NULL,
                    percent     INTEGER NOT NULL,
                    starts_at   DATETIME NOT NULL,
                    ends_at     DATETIME NOT NULL,
                    plan_keys   TEXT DEFAULT NULL,
                    active      INTEGER NOT NULL DEFAULT 1,
                    created_by  TEXT DEFAULT NULL,
                    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            _seed_pricing(cur, "?")
            # Touch lab (core/touch_lab.py): research only, no user money.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS touch_lab_signals (
                    bar_epoch     BIGINT PRIMARY KEY,
                    side          INTEGER NOT NULL,
                    signal_price  REAL NOT NULL,
                    created_at    DATETIME DEFAULT CURRENT_DATETIME,
                    quoted_at     DATETIME DEFAULT NULL,
                    traded_at     DATETIME DEFAULT NULL,
                    gave_up_at    DATETIME DEFAULT NULL,
                    note          TEXT DEFAULT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS touch_lab_quotes (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    bar_epoch   BIGINT DEFAULT NULL,
                    side        INTEGER NOT NULL,
                    ref_price   REAL,
                    spot        REAL,
                    days        INTEGER NOT NULL,
                    pct         REAL NOT NULL,
                    ask         REAL,
                    payout      REAL,
                    error       TEXT DEFAULT NULL,
                    created_at  DATETIME DEFAULT CURRENT_DATETIME
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS touch_lab_trades (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    bar_epoch     BIGINT NOT NULL,
                    days          INTEGER NOT NULL,
                    pct           REAL NOT NULL,
                    contract_id   TEXT NOT NULL,
                    barrier       REAL,
                    entry_spot    REAL,
                    stake         REAL NOT NULL,
                    payout        REAL,
                    expiry_epoch  BIGINT,
                    status        TEXT NOT NULL DEFAULT 'open',
                    profit        REAL DEFAULT NULL,
                    settled_at    DATETIME DEFAULT NULL,
                    created_at    DATETIME DEFAULT CURRENT_DATETIME,
                    UNIQUE (bar_epoch, days, pct)
                )
            """)
            _relabel_gold_trade_results(cur, "?")
            for col, defn in PAYMENT_METHOD_EXTRA_COLUMNS:
                _add_col(cur, "payment_methods", col, defn)

    logger.info(f"✅ DB ready ({'PostgreSQL' if _USE_POSTGRES else 'SQLite'})")


# The plans and sale that were hard-coded in payments.py before they moved to
# the database. Inserted once, into empty tables, so the first deploy changes
# nothing users see.
SEED_PLANS = (
    # key, label, usd, days, period, badge, sort
    ("monthly",  "Monthly",  149.90, 30,   "per month", None,         10),
    ("yearly",   "Yearly",   1699.00, 365, "per year",  "BEST VALUE", 20),
    ("lifetime", "Lifetime", 7800.00, None, "one-time", None,         30),
)
SEED_PROMO = ("Year-End Sale", 60, "2026-11-01 00:00:00", "2026-12-31 23:00:00")   # UTC; ends midnight Lagos


# Trade results were saved without their instrument and fell back to the
# column default 1HZ100V (Volatility 100), left over from the first demo bot.
# Every contract since the switch to gold (commit 75cc6b9, 13 Apr 2026
# 18:52 UTC) is frxXAUUSD; results before it really were 1HZ100V and keep
# their label. Idempotent: matches nothing once applied.
GOLD_SINCE = "2026-04-13 20:00:00"


def _relabel_gold_trade_results(cur, p):
    cur.execute(f"UPDATE trade_results SET symbol = 'frxXAUUSD' "
                f"WHERE symbol = '1HZ100V' AND timestamp >= {p}", (GOLD_SINCE,))


def _seed_pricing(cur, p):
    cur.execute("SELECT COUNT(*) AS n FROM plans")
    row = cur.fetchone()
    if int(row["n"] if hasattr(row, "keys") else row[0]) > 0:
        return
    for key, label, usd, days, period, badge, sort in SEED_PLANS:
        cur.execute(f"INSERT INTO plans (key, label, usd, days, period, badge, sort, active) "
                    f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, 1)",
                    (key, label, usd, days, period, badge, sort))
    cur.execute("SELECT COUNT(*) AS n FROM promotions")
    row = cur.fetchone()
    if int(row["n"] if hasattr(row, "keys") else row[0]) == 0:
        name, pct, start, end = SEED_PROMO
        cur.execute(f"INSERT INTO promotions (name, percent, starts_at, ends_at, plan_keys, active, created_by) "
                    f"VALUES ({p}, {p}, {p}, {p}, NULL, 1, 'seed')", (name, pct, start, end))


def _add_col(cur, table, col, defn):
    try:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {defn}")
    except Exception:
        pass


@_retry_dead_connection
def fetchall(sql: str, params: tuple = ()) -> list[dict]:
    with get_conn(autocommit=True) as (conn, cur):
        cur.execute(sql.replace("?", _ph()), params)
        return [dict(r) for r in cur.fetchall()]

@_retry_dead_connection
def fetchone(sql: str, params: tuple = ()) -> dict | None:
    with get_conn(autocommit=True) as (conn, cur):
        cur.execute(sql.replace("?", _ph()), params)
        r = cur.fetchone()
        return dict(r) if r else None

def execute(sql: str, params: tuple = ()):
    with get_conn() as (conn, cur):
        cur.execute(sql.replace("?", _ph()), params)


# ── User management ────────────────────────────────────────────────────────────

def get_user(username: str):
    return fetchone(
        "SELECT * FROM users WHERE username = ?", (username,)
    )

def user_exists(username: str) -> bool:
    return fetchone(
        "SELECT 1 FROM users WHERE username = ?", (username,)
    ) is not None

def create_user(username: str, hashed_password: str):
    execute(
        "INSERT INTO users (username, hashed_password) VALUES (?, ?)",
        (username, hashed_password),
    )

def save_deriv_token(username: str, token: str, account_id: str = ""):
    """Store the user's Deriv API token."""
    execute(
        "UPDATE users SET deriv_token = ?, deriv_account = ? WHERE username = ?",
        (str(token), str(account_id), str(username)),
    )

def get_deriv_token(username: str) -> str | None:
    """Retrieve the user's Deriv API token."""
    row = fetchone(
        "SELECT deriv_token FROM users WHERE username = ?", (username,)
    )
    return row["deriv_token"] if row else None

def is_admin(username: str) -> bool:
    row = fetchone("SELECT is_admin FROM users WHERE username = ?", (username,))
    if not row:
        return False
    val = row["is_admin"]
    return bool(val) if val is not None else False

def set_admin(username: str, value: bool):
    # Pass the raw bool, not int(value) — psycopg2 does client-side SQL text
    # substitution, so int(True) becomes the literal `1` in the query text,
    # and Postgres rejects assigning a bare integer to a BOOLEAN column
    # ("column is of type boolean but expression is of type integer").
    # SQLite has no such restriction either way. bool works natively on both.
    execute("UPDATE users SET is_admin = ? WHERE username = ?", (bool(value), username))

def set_password(username: str, hashed_password: str):
    execute(
        "UPDATE users SET hashed_password = ? WHERE username = ?",
        (hashed_password, username),
    )


# ── Profile ──────────────────────────────────────────────────────────────────

def update_display_name(username: str, display_name: str):
    execute(
        "UPDATE users SET display_name = ? WHERE username = ?",
        (display_name, username),
    )

def update_avatar_url(username: str, avatar_url: str | None):
    execute(
        "UPDATE users SET avatar_url = ? WHERE username = ?",
        (avatar_url, username),
    )


def save_user_survey(username: str, trading_experience: str, risk_tolerance: str, capital_range: str):
    execute(
        """
        UPDATE users
        SET trading_experience = ?, risk_tolerance = ?, capital_range = ?,
            survey_completed_at = CURRENT_TIMESTAMP
        WHERE username = ?
        """,
        (trading_experience, risk_tolerance, capital_range, username),
    )


def get_survey_completed(username: str) -> bool:
    row = fetchone("SELECT survey_completed_at FROM users WHERE username = ?", (username,))
    return bool(row and row.get("survey_completed_at"))


# ── Password reset ─────────────────────────────────────────────────────────────

def create_password_reset(username: str, code_hash: str, expires_at):
    """Invalidate any prior unused codes for this user, then store the new one —
    only the most recently requested code is ever valid."""
    execute(
        "DELETE FROM password_resets WHERE username = ? AND used = ?",
        (username, False),
    )
    execute(
        "INSERT INTO password_resets (username, code_hash, expires_at) VALUES (?, ?, ?)",
        (username, code_hash, expires_at),
    )

def get_valid_password_reset(username: str, code_hash: str, now) -> dict | None:
    return fetchone(
        "SELECT * FROM password_resets WHERE username = ? AND code_hash = ? "
        "AND used = ? AND expires_at > ?",
        (username, code_hash, False, now),
    )

def mark_password_reset_used(reset_id: int):
    execute("UPDATE password_resets SET used = ? WHERE id = ?", (True, reset_id))


# ── TOTP / 2FA ────────────────────────────────────────────────────────────────

def get_totp_data(username: str) -> dict | None:
    return fetchone(
        "SELECT totp_secret, totp_enabled FROM users WHERE username = ?",
        (username,),
    )

def save_totp_secret(username: str, secret: str):
    execute("UPDATE users SET totp_secret = ? WHERE username = ?", (secret, username))

def enable_totp(username: str):
    execute("UPDATE users SET totp_enabled = TRUE WHERE username = ?", (username,))

def disable_totp(username: str):
    execute(
        "UPDATE users SET totp_enabled = FALSE, totp_secret = NULL WHERE username = ?",
        (username,),
    )

def get_all_users_with_tokens() -> list[dict]:
    """Return all users who have connected a Deriv account, with their
    current circuit-breaker state (defaults to not-broken if no risk-state
    row exists yet) and has_access: whether they may open new trades (an
    active subscription, or an admin). Users without access still appear so
    their already-open positions keep being managed."""
    default = "FALSE" if _USE_POSTGRES else "0"
    now = "NOW()" if _USE_POSTGRES else "datetime('now')"
    admin = "COALESCE(u.is_admin, FALSE)" if _USE_POSTGRES else "COALESCE(u.is_admin, 0) = 1"
    rows = fetchall(f"""
        SELECT u.username, u.deriv_token, u.deriv_account, u.bot_enabled,
               u.trade_account_type, u.risk_pct, u.daily_loss_pct,
               u.practice_balance, u.practice_anchor,
               COALESCE(s.circuit_broken, {default}) AS circuit_broken,
               ({admin} OR EXISTS (
                   SELECT 1 FROM subscriptions sub
                   WHERE sub.username = u.username
                     AND sub.status = 'active'
                     AND (sub.expires_at IS NULL OR sub.expires_at > {now})
               )) AS has_access
        FROM users u
        LEFT JOIN user_risk_state s ON s.username = u.username
        WHERE u.deriv_token IS NOT NULL AND u.deriv_token != ''
    """)
    for r in rows:
        r["has_access"] = bool(r.get("has_access"))
    return rows


def user_has_access(username: str) -> bool:
    """Active subscription or admin: may use the bot and premium features."""
    return is_admin(username) or get_active_subscription(username) is not None

def get_user_risk_settings(username: str) -> dict:
    """The user's own risk % per signal and daily loss limit %, as stored
    (None = not set, use the bot default)."""
    row = fetchone("SELECT risk_pct, daily_loss_pct, risk_ack_at FROM users WHERE username = ?",
                   (username,)) or {}
    return {"risk_pct": row.get("risk_pct"), "daily_loss_pct": row.get("daily_loss_pct"),
            "risk_ack_at": row.get("risk_ack_at")}


def set_user_risk_settings(username: str, risk_pct: float | None, daily_loss_pct: float | None):
    """Validated by the caller. Records when the user acknowledged the risk."""
    now = "NOW()" if _USE_POSTGRES else "CURRENT_TIMESTAMP"
    execute(
        f"UPDATE users SET risk_pct = ?, daily_loss_pct = ?, risk_ack_at = {now} WHERE username = ?",
        (risk_pct, daily_loss_pct, username),
    )


def set_practice_balance(username: str, amount: float | None, anchor: float | None):
    """amount None clears it (demo trades use Deriv's real demo balance)."""
    execute("UPDATE users SET practice_balance = ?, practice_anchor = ? WHERE username = ?",
            (amount, anchor, username))


def set_trade_account_type(username: str, account_type: str):
    """account_type must be 'demo' or 'real' — validated by the caller."""
    execute(
        "UPDATE users SET trade_account_type = ? WHERE username = ?",
        (account_type, username),
    )


# ── Trend positions ────────────────────────────────────────────────────────────
# Open 4H-trend multiplier positions (core/trend_strategy.py). Persisted, not
# held in memory, because positions run for days/weeks and must survive
# Render restarts: the trailing stop is rebuilt from candles + these rows.

def insert_trend_position(contract_id: str, username: str, sleeve: str, entry_bar_epoch: int,
                          entry_price: float, stop_mult: float, initial_stop: float,
                          risk: float, stake: float, multiplier: int, opened_at: int):
    execute(
        """INSERT INTO trend_positions
           (contract_id, username, sleeve, entry_bar_epoch, entry_price, stop_mult,
            initial_stop, risk, stake, multiplier, status, opened_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
        (str(contract_id), username, sleeve, int(entry_bar_epoch), float(entry_price),
         float(stop_mult), float(initial_stop), float(risk), float(stake), int(multiplier),
         int(opened_at)),
    )

def get_open_trend_positions(username: str = None) -> list[dict]:
    if username:
        return fetchall("SELECT * FROM trend_positions WHERE status = 'open' AND username = ?",
                        (username,))
    return fetchall("SELECT * FROM trend_positions WHERE status = 'open'")

def close_trend_position(contract_id: str, username: str, closed_at: int, pnl: float,
                         exit_reason: str) -> bool:
    """Marks an open position closed. Returns False if it was already closed:
    the bot and a manual close from the app can race, and only the one that
    actually closes it may settle it (else the result would count twice
    toward the daily loss limit and streaks)."""
    with get_conn() as (conn, cur):
        cur.execute(
            """UPDATE trend_positions SET status = 'closed', closed_at = ?, pnl = ?, exit_reason = ?
               WHERE contract_id = ? AND username = ? AND status = 'open'""".replace("?", _ph()),
            (int(closed_at), float(pnl), exit_reason, str(contract_id), username),
        )
        return cur.rowcount > 0


def get_trend_position(contract_id: str, username: str) -> dict | None:
    return fetchone("SELECT * FROM trend_positions WHERE contract_id = ? AND username = ?",
                    (str(contract_id), username))

def set_trend_trail(contract_id: str, username: str, trail_stop: float):
    execute("UPDATE trend_positions SET trail_stop = ? WHERE contract_id = ? AND username = ?",
            (float(trail_stop), str(contract_id), username))

def get_last_trend_exit(username: str, sleeve: str) -> int | None:
    """Epoch of this user's most recent closed position in this sleeve."""
    row = fetchone(
        """SELECT MAX(closed_at) AS last_exit FROM trend_positions
           WHERE username = ? AND sleeve = ? AND status = 'closed'""",
        (username, sleeve),
    )
    return int(row["last_exit"]) if row and row.get("last_exit") is not None else None


# ── Bot control ─────────────────────────────────────────────────────────────────

def get_global_bot_enabled() -> bool:
    row = fetchone("SELECT global_enabled FROM bot_control WHERE id = 1")
    if not row:
        return True
    return bool(row["global_enabled"])

def set_global_bot_enabled(enabled: bool, updated_by: str):
    # Raw bool, not int() — see set_admin for why int() breaks on Postgres.
    execute(
        "UPDATE bot_control SET global_enabled = ?, updated_by = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = 1",
        (bool(enabled), updated_by),
    )

def set_user_bot_enabled(username: str, enabled: bool):
    # Raw bool, not int() — see set_admin for why int() breaks on Postgres.
    execute(
        "UPDATE users SET bot_enabled = ? WHERE username = ?",
        (bool(enabled), username),
    )


# ── Per-user risk state (circuit breaker / daily PnL) ────────────────────────────
# Isolated per user so one account's losing streak can't pause trading for
# everyone else — see project_bot_control_switches memory for the history.

def get_user_risk_state(username: str) -> dict:
    row = fetchone("SELECT * FROM user_risk_state WHERE username = ?", (username,))
    if not row:
        return {
            "username": username,
            "consecutive_losses": 0,
            "circuit_broken": False,
            "daily_pnl": 0.0,
            "opening_balance": None,
            "last_reset_date": None,
        }
    return row


def reset_daily_risk_flags(usernames: list[str], today_iso: str):
    """Cheap, DB-only daily reset (no Deriv API call) run once per cycle over
    every connected user, not just ones who end up trading — otherwise a
    circuit-broken user who's excluded from trading would never get a chance
    to be unstuck at UTC midnight."""
    if not usernames:
        return
    with get_conn() as (conn, cur):
        if _USE_POSTGRES:
            cur.executemany(
                "INSERT INTO user_risk_state (username) VALUES (%s) "
                "ON CONFLICT (username) DO NOTHING",
                [(u,) for u in usernames],
            )
            placeholders = ",".join(["%s"] * len(usernames))
            cur.execute(
                f"""UPDATE user_risk_state
                    SET daily_pnl = 0, consecutive_losses = 0, circuit_broken = FALSE,
                        opening_balance = NULL, last_reset_date = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE username IN ({placeholders})
                      AND (last_reset_date IS NULL OR last_reset_date <> %s)""",
                [today_iso, *usernames, today_iso],
            )
        else:
            cur.executemany(
                "INSERT OR IGNORE INTO user_risk_state (username) VALUES (?)",
                [(u,) for u in usernames],
            )
            placeholders = ",".join(["?"] * len(usernames))
            cur.execute(
                f"""UPDATE user_risk_state
                    SET daily_pnl = 0, consecutive_losses = 0, circuit_broken = 0,
                        opening_balance = NULL, last_reset_date = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE username IN ({placeholders})
                      AND (last_reset_date IS NULL OR last_reset_date <> ?)""",
                [today_iso, *usernames, today_iso],
            )


def maybe_set_opening_balance(username: str, balance: float):
    """Stamps the day's opening balance the first time it's known — a single
    atomic UPDATE, no read-modify-write, safe regardless of concurrent callers."""
    if _USE_POSTGRES:
        execute(
            "INSERT INTO user_risk_state (username) VALUES (?) "
            "ON CONFLICT (username) DO NOTHING", (username,)
        )
    else:
        execute("INSERT OR IGNORE INTO user_risk_state (username) VALUES (?)", (username,))
    execute(
        "UPDATE user_risk_state SET opening_balance = ? "
        "WHERE username = ? AND opening_balance IS NULL",
        (float(balance), username),
    )


def record_trade_settlement(
    username: str, won: bool, profit: float,
    max_consecutive_losses: int, max_daily_drawdown_pct: float,
) -> dict:
    """
    Atomically updates one user's consecutive_losses/daily_pnl/circuit_broken
    after a trade settles. Does NOT touch trade_results — that's handled
    separately by insert_trade_result, unchanged.

    Uses SELECT ... FOR UPDATE (Postgres) to hold the row lock for the whole
    transaction, so two settlements for the SAME user overlapping in time
    (possible since contract monitors are fire-and-forget and can outlive a
    single trade cycle) are serialized by the database, not by Python.
    """
    with get_conn() as (conn, cur):
        if _USE_POSTGRES:
            cur.execute(
                "INSERT INTO user_risk_state (username) VALUES (%s) "
                "ON CONFLICT (username) DO NOTHING", (username,)
            )
            cur.execute(
                "SELECT consecutive_losses, circuit_broken, daily_pnl, opening_balance "
                "FROM user_risk_state WHERE username = %s FOR UPDATE",
                (username,),
            )
        else:
            cur.execute(
                "INSERT OR IGNORE INTO user_risk_state (username) VALUES (?)", (username,)
            )
            cur.execute(
                "SELECT consecutive_losses, circuit_broken, daily_pnl, opening_balance "
                "FROM user_risk_state WHERE username = ?",
                (username,),
            )

        old = dict(cur.fetchone())
        new_losses    = 0 if won else int(old["consecutive_losses"]) + 1
        new_daily_pnl = float(old["daily_pnl"]) + float(profit)
        was_broken    = bool(old["circuit_broken"])
        circuit_broken, newly_tripped = was_broken, False

        if not was_broken:
            if not won and new_losses >= max_consecutive_losses:
                circuit_broken, newly_tripped = True, True
            elif old["opening_balance"] and float(old["opening_balance"]) > 0 and new_daily_pnl < 0:
                dd = abs(new_daily_pnl) / float(old["opening_balance"]) * 100
                if dd >= max_daily_drawdown_pct:
                    circuit_broken, newly_tripped = True, True

        ph = "%s" if _USE_POSTGRES else "?"
        cur.execute(
            f"UPDATE user_risk_state SET consecutive_losses = {ph}, daily_pnl = {ph}, "
            f"circuit_broken = {ph} WHERE username = {ph}",
            (
                new_losses,
                new_daily_pnl,
                circuit_broken if _USE_POSTGRES else int(circuit_broken),
                username,
            ),
        )

    return {
        "consecutive_losses": new_losses,
        "daily_pnl": new_daily_pnl,
        "circuit_broken": circuit_broken,
        "newly_tripped": newly_tripped,
    }


def reset_user_circuit_breaker(username: str):
    """Admin manual unstick — clears one user's breaker without waiting for
    the UTC daily reset. Also clears daily_pnl/opening_balance, not just the
    breaker flag: leaving daily_pnl deeply negative would immediately re-trip
    the drawdown check on the very next settlement, making a partial reset
    pointless."""
    if _USE_POSTGRES:
        execute(
            "INSERT INTO user_risk_state (username) VALUES (?) "
            "ON CONFLICT (username) DO NOTHING", (username,)
        )
    else:
        execute("INSERT OR IGNORE INTO user_risk_state (username) VALUES (?)", (username,))
    execute(
        "UPDATE user_risk_state SET circuit_broken = ?, consecutive_losses = ?, "
        "daily_pnl = ?, opening_balance = NULL WHERE username = ?",
        (0, 0, 0.0, username),
    )


# ── FCM push tokens ─────────────────────────────────────────────────────────────
# Persisted (not in-memory) so tokens survive process restarts/redeploys —
# otherwise a Render restart silently drops everyone's push notifications
# until they reopen the app and re-register.

def save_fcm_token(username: str, token: str):
    execute(
        """INSERT INTO fcm_tokens (token, username) VALUES (?, ?)
           ON CONFLICT (token) DO UPDATE SET username = excluded.username""",
        (token, username),
    )

def delete_fcm_token(token: str):
    execute("DELETE FROM fcm_tokens WHERE token = ?", (token,))

def get_fcm_tokens(username: str = None) -> list[str]:
    if username:
        rows = fetchall("SELECT token FROM fcm_tokens WHERE username = ?", (username,))
    else:
        rows = fetchall("SELECT token FROM fcm_tokens")
    return [r["token"] for r in rows]


# ── Signals ────────────────────────────────────────────────────────────────────

def insert_signal(symbol, sig_type, price, rsi, bias, reason,
                  confluence_score=0, username=None, features_json=None) -> int | None:
    """Returns the new row's id so the caller can later record whether a
    BUY/SELL signal actually resulted in an executed trade (see
    update_signal_executed) — the signal is saved before that's known.

    features_json captures the full indicator vector (EMAs, MACD, ADX/DI,
    BB%, ATR, HTF biases, BOS direction) behind this signal's score, not
    just the derived score/reason — needed so a future model can be fit
    against real outcomes once enough live trade history accumulates."""
    params = (str(symbol), str(sig_type), float(price), float(rsi),
              str(bias), str(reason), int(confluence_score),
              str(username) if username else None,
              str(features_json) if features_json else None)
    with get_conn() as (conn, cur):
        if _USE_POSTGRES:
            cur.execute(
                """
                INSERT INTO signals
                  (symbol, type, price, rsi, bias, reason, confluence_score, username, features_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                params,
            )
            row = cur.fetchone()
            return row["id"] if row else None
        else:
            cur.execute(
                """
                INSERT INTO signals
                  (symbol, type, price, rsi, bias, reason, confluence_score, username, features_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
            return cur.lastrowid

def get_latest_trend_signal() -> tuple[int, int] | None:
    """(id, bar_epoch) of the newest trend-strategy signal (they carry the
    4H bar they were saved for in features_json), so a restarted bot knows
    which bar it already recorded instead of saving it again."""
    row = fetchone(
        "SELECT id, features_json FROM signals WHERE features_json LIKE ? "
        "ORDER BY timestamp DESC LIMIT 1",
        ('%"bar_epoch"%',),
    )
    if not row:
        return None
    try:
        return int(row["id"]), int(json.loads(row["features_json"])["bar_epoch"])
    except Exception:
        return None


def get_trend_positions_by_bar(username: str) -> dict[int, list[dict]]:
    """This user's trend positions (open and closed), grouped by the 4H bar
    whose signal opened them."""
    out: dict[int, list[dict]] = {}
    for r in fetchall(
        "SELECT sleeve, status, pnl, entry_bar_epoch, entry_price, initial_stop, trail_stop, "
        "stake, multiplier, opened_at, closed_at, exit_reason FROM trend_positions WHERE username = ?",
        (username,),
    ):
        out.setdefault(int(r["entry_bar_epoch"]), []).append(r)
    return out


# ── Why a trend signal didn't trade, per account ──────────────────────────────
# Written by the bot when a BUY/SELL bar opened nothing for an account, so the
# app can say why ("already in this trade", "no balance", ...) instead of a
# bare "Not executed". Display only: nothing reads it back to make decisions.

def record_trend_entry_skip(username: str, bar_epoch: int, reason: str,
                            detail: str | None, at: int):
    if _USE_POSTGRES:
        sql = ("INSERT INTO trend_entry_skips (username, bar_epoch, reason, detail, created_at) "
               "VALUES (?, ?, ?, ?, ?) ON CONFLICT (username, bar_epoch) DO UPDATE "
               "SET reason = EXCLUDED.reason, detail = EXCLUDED.detail, created_at = EXCLUDED.created_at")
    else:
        sql = ("INSERT OR REPLACE INTO trend_entry_skips (username, bar_epoch, reason, detail, created_at) "
               "VALUES (?, ?, ?, ?, ?)")
    execute(sql, (username, int(bar_epoch), reason, detail, int(at)))


def get_trend_entry_skips(username: str) -> dict[int, dict]:
    return {int(r["bar_epoch"]): r for r in fetchall(
        "SELECT bar_epoch, reason, detail FROM trend_entry_skips WHERE username = ?", (username,))}


# ── Subscription cover (subscription_cover.py) ───────────────────────────────

def record_trend_account_snapshot(username: str, bar_epoch: int, is_virtual: bool,
                                  balance: float, risk_pct: float, at: int):
    """The account the bot was about to trade for a BUY/SELL bar. Used only
    to check Red Year Cover conditions (real account, funded, default risk)."""
    if _USE_POSTGRES:
        sql = ("INSERT INTO trend_account_snapshots (username, bar_epoch, is_virtual, balance, risk_pct, created_at) "
               "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (username, bar_epoch) DO NOTHING")
    else:
        sql = ("INSERT OR IGNORE INTO trend_account_snapshots (username, bar_epoch, is_virtual, balance, risk_pct, created_at) "
               "VALUES (?, ?, ?, ?, ?, ?)")
    execute(sql, (username, int(bar_epoch), bool(is_virtual), float(balance), float(risk_pct), int(at)))


def get_trend_account_snapshots(username: str, start_epoch: int, end_epoch: int) -> dict[int, dict]:
    return {int(r["bar_epoch"]): r for r in fetchall(
        "SELECT bar_epoch, is_virtual, balance, risk_pct FROM trend_account_snapshots "
        "WHERE username = ? AND bar_epoch >= ? AND bar_epoch < ?",
        (username, int(start_epoch), int(end_epoch)))}


def get_trade_signal_bars(start, end) -> list[int]:
    """Distinct 4H bars with a BUY/SELL trend signal saved in [start, end)
    (naive UTC datetimes)."""
    import json as _json
    bars = set()
    for r in fetchall(
        "SELECT timestamp, features_json FROM signals WHERE type IN ('BUY', 'SELL') "
        "AND timestamp >= ? AND timestamp < ?", (start, end)):
        try:
            bars.add(int(_json.loads(r.get("features_json") or "{}")["bar_epoch"]))
        except Exception:
            continue                      # legacy (pre-trend) signal, no bar
    return sorted(bars)


def get_trend_positions_between(username: str, start_epoch: int, end_epoch: int) -> list[dict]:
    """This user's trend positions open at any time in [start, end)."""
    return fetchall(
        "SELECT sleeve, opened_at, closed_at, pnl, exit_reason, status FROM trend_positions "
        "WHERE username = ? AND opened_at < ? AND (closed_at IS NULL OR closed_at >= ?)",
        (username, int(end_epoch), int(start_epoch)))


def get_cover_candidates(now, grace_days: int, not_before) -> list[dict]:
    """Paid monthly/yearly subscriptions that ended in the last `grace_days`
    and haven't been checked yet. Manual grants (price 0) never qualify."""
    from datetime import timedelta
    return fetchall(
        """SELECT s.* FROM subscriptions s
           LEFT JOIN subscription_cover_awards a ON a.subscription_id = s.id
           WHERE a.subscription_id IS NULL
             AND s.status = 'active'
             AND s.plan IN ('monthly', 'yearly')
             AND COALESCE(s.price_usd, 0) > 0
             AND s.expires_at IS NOT NULL
             AND s.expires_at <= ? AND s.expires_at > ?
             AND s.expires_at >= ?""",
        (now, now - timedelta(days=grace_days), not_before))


def apply_cover_decision(sub: dict, kind: str, days: int, reason: str,
                         period_start, period_end, now) -> object | None:
    """Records the decision for this paid period (once: the subscription id
    is the key) and, when days > 0, extends the user's access by that many
    days. Returns the new expiry, or None when nothing was extended or the
    period had already been decided."""
    from datetime import timedelta
    p = _ph()
    with get_conn() as (conn, cur):
        if _USE_POSTGRES:
            cur.execute(
                f"""INSERT INTO subscription_cover_awards
                    (subscription_id, username, kind, days, reason, period_start, period_end)
                    VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})
                    ON CONFLICT (subscription_id) DO NOTHING""",
                (sub["id"], sub["username"], kind, int(days), reason, period_start, period_end))
        else:
            cur.execute(
                f"""INSERT OR IGNORE INTO subscription_cover_awards
                    (subscription_id, username, kind, days, reason, period_start, period_end)
                    VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})""",
                (sub["id"], sub["username"], kind, int(days), reason, period_start, period_end))
        if cur.rowcount != 1 or days <= 0:
            return None
        # Extend whichever active subscription runs latest (the user may have
        # renewed already), from its expiry, or from now if it has lapsed.
        cur.execute(
            f"""SELECT id, expires_at FROM subscriptions
                WHERE username = {p} AND status = 'active' AND expires_at IS NOT NULL
                ORDER BY expires_at DESC LIMIT 1""", (sub["username"],))
        row = cur.fetchone()
        target = dict(row) if row else {"id": sub["id"], "expires_at": sub["expires_at"]}
        base = target["expires_at"]
        if isinstance(base, str):
            from datetime import datetime as _dt
            base = _dt.fromisoformat(base.replace(" ", "T").split("+")[0])
        new_exp = max(base, now) + timedelta(days=int(days))
        cur.execute(f"UPDATE subscriptions SET expires_at = {p} WHERE id = {p}",
                    (new_exp, target["id"]))
        cur.execute(f"UPDATE subscription_cover_awards SET new_expires_at = {p} WHERE subscription_id = {p}",
                    (new_exp, sub["id"]))
        return new_exp


def get_cover_awards(username: str | None = None) -> list[dict]:
    if username:
        return fetchall("SELECT * FROM subscription_cover_awards WHERE username = ? "
                        "ORDER BY created_at DESC", (username,))
    return fetchall("SELECT * FROM subscription_cover_awards ORDER BY created_at DESC")


# ── Support conversations (support.py) ──────────────────────────────────────
# A ticket is one conversation between a user and the Velau team. Status:
# "open" (waiting on us), "awaiting_user" (we replied), "resolved".
# user_unread / admin_unread count messages the other side hasn't seen.

def _insert_returning_id(cur, sql: str, params: tuple) -> int:
    if _USE_POSTGRES:
        cur.execute(sql.replace("?", "%s") + " RETURNING id", params)
        return int(cur.fetchone()["id"])
    cur.execute(sql, params)
    return int(cur.lastrowid)


def create_support_ticket(username: str, subject: str, category: str, context_json: str | None,
                          body: str, attachment_path: str | None) -> int:
    """A new conversation with its first message, in one transaction."""
    with get_conn() as (conn, cur):
        tid = _insert_returning_id(
            cur,
            "INSERT INTO support_tickets (username, subject, category, status, context_json, admin_unread) "
            "VALUES (?, ?, ?, 'open', ?, 1)",
            (username, subject, category, context_json))
        _insert_returning_id(
            cur,
            "INSERT INTO support_messages (ticket_id, username, sender, author, body, attachment_path) "
            "VALUES (?, ?, 'user', ?, ?, ?)",
            (tid, username, username, body, attachment_path))
        return tid


def add_support_message(ticket_id: int, owner: str, sender: str, author: str, body: str,
                        attachment_path: str | None) -> int:
    """sender is 'user' or 'admin'. A user message (re)opens the ticket for
    us; an admin reply hands it back to the user."""
    p = _ph()
    with get_conn() as (conn, cur):
        mid = _insert_returning_id(
            cur,
            "INSERT INTO support_messages (ticket_id, username, sender, author, body, attachment_path) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ticket_id, owner, sender, author, body, attachment_path))
        if sender == "admin":
            cur.execute(f"UPDATE support_tickets SET status = 'awaiting_user', user_unread = user_unread + 1, "
                        f"updated_at = CURRENT_TIMESTAMP WHERE id = {p}", (ticket_id,))
        else:
            cur.execute(f"UPDATE support_tickets SET status = 'open', admin_unread = admin_unread + 1, "
                        f"updated_at = CURRENT_TIMESTAMP WHERE id = {p}", (ticket_id,))
        return mid


_TICKET_LIST_SQL = """
    SELECT t.id, t.username, t.subject, t.category, t.status, t.user_unread, t.admin_unread,
           t.created_at, t.updated_at,
           (SELECT m.body FROM support_messages m WHERE m.ticket_id = t.id
             ORDER BY m.id DESC LIMIT 1) AS last_message,
           (SELECT m.sender FROM support_messages m WHERE m.ticket_id = t.id
             ORDER BY m.id DESC LIMIT 1) AS last_sender
    FROM support_tickets t
"""


def get_support_tickets(username: str) -> list[dict]:
    return fetchall(_TICKET_LIST_SQL + " WHERE t.username = ? ORDER BY t.updated_at DESC, t.id DESC",
                    (username,))


def admin_get_support_tickets() -> list[dict]:
    return fetchall(_TICKET_LIST_SQL + " ORDER BY t.updated_at DESC, t.id DESC LIMIT 500")


def get_support_ticket(ticket_id: int) -> dict | None:
    return fetchone("SELECT * FROM support_tickets WHERE id = ?", (int(ticket_id),))


def get_support_messages(ticket_id: int) -> list[dict]:
    return fetchall(
        "SELECT id, sender, author, body, attachment_path, created_at FROM support_messages "
        "WHERE ticket_id = ? ORDER BY id", (int(ticket_id),))


def get_support_message(message_id: int) -> dict | None:
    return fetchone("SELECT * FROM support_messages WHERE id = ?", (int(message_id),))


def mark_support_read(ticket_id: int, side: str):
    col = "admin_unread" if side == "admin" else "user_unread"
    execute(f"UPDATE support_tickets SET {col} = 0 WHERE id = ?", (int(ticket_id),))


def set_support_status(ticket_id: int, status: str):
    execute("UPDATE support_tickets SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, int(ticket_id)))


def get_support_unread(username: str) -> int:
    row = fetchone("SELECT COALESCE(SUM(user_unread), 0) AS n FROM support_tickets WHERE username = ?",
                   (username,))
    return int(row["n"]) if row else 0


def admin_support_counts() -> dict:
    row = fetchone(
        "SELECT COALESCE(SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), 0) AS n_open, "
        "COALESCE(SUM(admin_unread), 0) AS n_unread FROM support_tickets")
    return {"open": int(row["n_open"]) if row else 0, "unread": int(row["n_unread"]) if row else 0}


def count_recent_support_tickets(username: str, hours: int = 24) -> int:
    since = "NOW() - INTERVAL '%d hours'" % int(hours) if _USE_POSTGRES \
        else "datetime('now', '-%d hours')" % int(hours)
    row = fetchone(f"SELECT COUNT(*) AS n FROM support_tickets WHERE username = ? AND created_at > {since}",
                   (username,))
    return int(row["n"]) if row else 0


def get_user_support_snapshot(username: str) -> dict:
    """What support needs to know about the account, read from our own
    records at the moment the conversation starts."""
    u = fetchone("SELECT username, display_name, bot_enabled, trade_account_type, risk_pct, "
                 "daily_loss_pct, practice_balance, deriv_token, created_at, is_admin FROM users WHERE username = ?",
                 (username,)) or {}
    sub = get_active_subscription(username)
    risk = fetchone("SELECT circuit_broken FROM user_risk_state WHERE username = ?", (username,)) or {}
    open_pos = fetchone("SELECT COUNT(*) AS n FROM trend_positions WHERE username = ? AND status = 'open'",
                        (username,)) or {}
    return {
        "display_name":    u.get("display_name"),
        # Admins have full access without a subscription record.
        "is_admin":        bool(u.get("is_admin")),
        "joined":          str(u.get("created_at")) if u.get("created_at") else None,
        "plan":            sub["plan"] if sub else None,
        "plan_expires":    str(sub.get("expires_at")) if sub and sub.get("expires_at") else None,
        "deriv_connected": bool(u.get("deriv_token")),
        "account_setting": u.get("trade_account_type"),
        "bot_enabled":     bool(u.get("bot_enabled", True)) if u else None,
        "risk_pct":        u.get("risk_pct"),
        "daily_loss_pct":  u.get("daily_loss_pct"),
        "practice_balance": u.get("practice_balance"),
        "loss_limit_hit":  bool(risk.get("circuit_broken")),
        "open_positions":  int(open_pos.get("n") or 0),
    }


def get_user_created_epoch(username: str) -> int | None:
    from datetime import datetime, timezone
    row = fetchone("SELECT created_at FROM users WHERE username = ?", (username,))
    ts = row.get("created_at") if row else None
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace(" ", "T"))
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)          # stored as naive UTC
    return int(ts.timestamp())


def update_signal_executed(signal_id: int, executed: bool):
    execute("UPDATE signals SET executed = ? WHERE id = ?", (bool(executed), signal_id))

def get_signals(limit: int = 30, username: str = None) -> list[dict]:
    """Return signals for this user OR legacy signals with no username."""
    if username:
        return fetchall(
            """
            SELECT * FROM signals
            WHERE username = ? OR username IS NULL
            ORDER BY timestamp DESC LIMIT ?
            """,
            (username, limit),
        )
    return fetchall(
        "SELECT * FROM signals ORDER BY timestamp DESC LIMIT ?", (limit,)
    )

def get_latest_bias(username: str = None) -> str:
    if username:
        row = fetchone(
            """
            SELECT bias FROM signals
            WHERE username = ? OR username IS NULL
            ORDER BY timestamp DESC LIMIT 1
            """,
            (username,),
        )
    else:
        row = fetchone(
            "SELECT bias FROM signals ORDER BY timestamp DESC LIMIT 1"
        )
    return row["bias"] if row else "Neutral"


# ── Trade results ──────────────────────────────────────────────────────────────

def insert_trade_result(contract_id, won, pnl,
                        symbol="frxXAUUSD", username=None):
    if _USE_POSTGRES:
        execute(
            """
            INSERT INTO trade_results (contract_id, won, pnl, symbol, username)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (contract_id, username)
            DO UPDATE SET won=EXCLUDED.won, pnl=EXCLUDED.pnl
            """,
            (str(contract_id), bool(won), float(pnl),
             str(symbol), str(username) if username else None),
        )
    else:
        execute(
            """
            INSERT OR REPLACE INTO trade_results
              (contract_id, won, pnl, symbol, username)
            VALUES (?, ?, ?, ?, ?)
            """,
            (str(contract_id), int(won), float(pnl),
             str(symbol), str(username) if username else None),
        )

def get_bot_contract_ids(username: str) -> set[str]:
    """Contract ids the bot itself placed for this user: every settled bot
    trade (trade_results) plus every trend position, open or closed. Used to
    keep the app's stats to the bot's own trades, so trades a user places by
    hand on Deriv (or test trades) don't mix into the bot's win rate.

    trade_results rows from the single-user era have no username; they're
    included because ids are then intersected with this user's own Deriv
    history, and a contract id only exists on the account that bought it."""
    rows = fetchall(
        "SELECT contract_id FROM trade_results WHERE username = ? OR username IS NULL",
        (username,),
    ) + fetchall("SELECT contract_id FROM trend_positions WHERE username = ?", (username,))
    return {str(r["contract_id"]) for r in rows if r.get("contract_id")}


def get_trade_stats(username: str = None) -> dict:
    if username:
        row = fetchone(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN won THEN 1 ELSE 0 END) AS wins,
                   COALESCE(SUM(pnl), 0) AS total_pnl
            FROM trade_results
            WHERE username = ? OR username IS NULL
            """,
            (username,),
        )
    else:
        row = fetchone(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN won THEN 1 ELSE 0 END) AS wins,
                   COALESCE(SUM(pnl), 0) AS total_pnl
            FROM trade_results
            """
        )
    if not row or not row["total"]:
        return {"win_rate": 0.0, "total_trades": 0, "total_pnl": 0.0}
    total = int(row["total"])
    wins  = int(row["wins"] or 0)
    return {
        "win_rate":     round(wins / total * 100, 1),
        "total_trades": total,
        "total_pnl":    round(float(row["total_pnl"]), 2),
    }


# ── Subscriptions ──────────────────────────────────────────────────────────────

def get_active_subscription(username: str) -> dict | None:
    """Return the user's active subscription row, or None."""
    if _USE_POSTGRES:
        return fetchone(
            """
            SELECT * FROM subscriptions
            WHERE username = ?
              AND status = 'active'
              AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY created_at DESC LIMIT 1
            """,
            (username,),
        )
    return fetchone(
        """
        SELECT * FROM subscriptions
        WHERE username = ?
          AND status = 'active'
          AND (expires_at IS NULL OR expires_at > datetime('now'))
        ORDER BY created_at DESC LIMIT 1
        """,
        (username,),
    )


def create_pending_subscription(
    username: str, plan: str, payment_id: str, payment_method_id: int, method_type: str,
    pay_address: str, pay_amount: float, pay_currency: str, price_usd: float,
):
    execute(
        """
        INSERT INTO subscriptions
          (username, plan, status, payment_id, payment_method_id, method_type,
           pay_address, pay_amount, pay_currency, price_usd)
        VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)
        """,
        (username, plan, payment_id, payment_method_id, method_type,
         pay_address, pay_amount, pay_currency, price_usd),
    )


def get_subscription_by_payment(payment_id: str) -> dict | None:
    return fetchone(
        "SELECT * FROM subscriptions WHERE payment_id = ?", (payment_id,)
    )


def get_subscription_by_id(sub_id: int) -> dict | None:
    return fetchone(
        "SELECT * FROM subscriptions WHERE id = ?", (sub_id,)
    )


def get_pending_subscription_for_user(username: str) -> dict | None:
    """A subscription this user has already started paying for (created or
    proof submitted, not yet resolved) — used to block starting a second
    order while one is already in flight."""
    return fetchone(
        """
        SELECT * FROM subscriptions
        WHERE username = ? AND status IN ('pending', 'pending_review')
        ORDER BY created_at DESC LIMIT 1
        """,
        (username,),
    )


def get_unresolved_subscription_for_user(username: str) -> dict | None:
    """Like get_pending_subscription_for_user but also includes 'rejected' —
    the mobile app's own source of truth for its "resume this payment"
    dashboard banner, so a device that never wrote (or lost) its local
    pending-payment cache can still discover the order server-side instead
    of leaving it stranded with no way back to it."""
    return fetchone(
        """
        SELECT * FROM subscriptions
        WHERE username = ? AND status IN ('pending', 'pending_review', 'rejected')
        ORDER BY created_at DESC LIMIT 1
        """,
        (username,),
    )


def cancel_pending_subscription(payment_id: str, username: str):
    """Remove a pending order the user backed out of. Only while still pending
    (no proof, no money) and owned by the user, so it carries no record value;
    deleting it instead of marking it 'cancelled' keeps the admin list clean.
    Deliberately does NOT touch 'pending_review': once proof is submitted,
    only admin approve/reject should resolve it, preserving an audit trail."""
    execute(
        "DELETE FROM subscriptions WHERE payment_id = ? AND username = ? AND status = 'pending'",
        (payment_id, username),
    )


ABANDONED_PENDING_DAYS = 7


def cleanup_subscriptions(dry_run: bool = True) -> dict:
    """Removes orders that never involved a payment: 'cancelled' ones, and
    'pending' ones (no proof submitted) older than ABANDONED_PENDING_DAYS.
    Active, expired, revoked, rejected and under-review orders are kept.
    With dry_run, only counts what would be removed."""
    cutoff = (f"NOW() - INTERVAL '{ABANDONED_PENDING_DAYS} days'" if _USE_POSTGRES
              else f"datetime('now', '-{ABANDONED_PENDING_DAYS} days')")
    where = f"""
        status = 'cancelled'
        OR (status = 'pending' AND proof_image_url IS NULL
            AND proof_reference IS NULL AND created_at < {cutoff})
    """
    counts = fetchone(f"""
        SELECT
          COALESCE(SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END), 0) AS cancelled,
          COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS abandoned
        FROM subscriptions WHERE {where}
    """) or {}
    result = {"cancelled": int(counts.get("cancelled") or 0),
              "abandoned": int(counts.get("abandoned") or 0)}
    result["total"] = result["cancelled"] + result["abandoned"]
    if not dry_run and result["total"]:
        execute(f"DELETE FROM subscriptions WHERE {where}")
    return result


def submit_payment_proof(payment_id: str, reference: str, image_url: str | None):
    """Moves an order into the admin review queue. Allowed from 'pending' (first
    submission) or 'rejected' (correcting and resubmitting on the same order) —
    clears any prior rejection so it reads as a fresh review request."""
    execute(
        """
        UPDATE subscriptions
        SET status = 'pending_review', proof_reference = ?, proof_image_url = ?,
            rejection_reason = NULL, reviewed_by = NULL, reviewed_at = NULL
        WHERE payment_id = ? AND status IN ('pending', 'rejected')
        """,
        (reference, image_url, payment_id),
    )


def _expiry_for_plan(plan: str):
    """Shared by admin_approve_subscription and admin_grant_subscription.
    Uses the plan's length now (plans are never deleted, only hidden)."""
    from datetime import datetime, timedelta
    import payments
    days = payments.plan_days(plan)
    return datetime.utcnow() + timedelta(days=days) if days else None


def admin_approve_subscription(sub_id: int, plan: str, admin_username: str):
    """Approve a pending_review order — activates the subscription with the correct expiry."""
    expires_at = _expiry_for_plan(plan)
    execute(
        """
        UPDATE subscriptions
        SET status = 'active', expires_at = ?, reviewed_by = ?, reviewed_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (expires_at, admin_username, sub_id),
    )


def admin_reject_subscription(sub_id: int, admin_username: str, reason: str):
    execute(
        """
        UPDATE subscriptions
        SET status = 'rejected', rejection_reason = ?, reviewed_by = ?, reviewed_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (reason, admin_username, sub_id),
    )


# ── Payment methods ────────────────────────────────────────────────────────────

# Added after the table was first created. bank_rail says how a bank method is
# paid: 'local' (a domestic transfer, e.g. NGN), or the USD rails 'ach',
# 'wire' (US domestic wire) and 'swift' (international wire).
BANK_RAILS = ("local", "ach", "wire", "swift")
_BANK_EXTRA_FIELDS = ("bank_rail", "bank_account_type", "bank_address", "beneficiary_address")


def get_payment_methods(enabled_only: bool = True) -> list[dict]:
    if enabled_only:
        return fetchall(
            "SELECT * FROM payment_methods WHERE enabled = ? ORDER BY sort_order, id",
            (True,),
        )
    return fetchall("SELECT * FROM payment_methods ORDER BY sort_order, id")


def get_payment_method(method_id: int) -> dict | None:
    return fetchone("SELECT * FROM payment_methods WHERE id = ?", (method_id,))


def create_payment_method(
    type: str, label: str, enabled: bool = True, sort_order: int = 0,
    instructions: str = None,
    crypto_address: str = None, crypto_network: str = None, crypto_currency: str = None,
    bank_name: str = None, bank_account_name: str = None, bank_account_number: str = None,
    bank_routing_number: str = None, bank_swift: str = None, bank_iban: str = None,
    bank_currency: str = None, logo_url: str = None,
    bank_rail: str = None, bank_account_type: str = None,
    bank_address: str = None, beneficiary_address: str = None,
) -> int | None:
    params = (
        type, label, bool(enabled), int(sort_order), instructions,
        crypto_address, crypto_network, crypto_currency,
        bank_name, bank_account_name, bank_account_number,
        bank_routing_number, bank_swift, bank_iban, bank_currency, logo_url,
        bank_rail, bank_account_type, bank_address, beneficiary_address,
    )
    with get_conn() as (conn, cur):
        if _USE_POSTGRES:
            cur.execute(
                """
                INSERT INTO payment_methods
                  (type, label, enabled, sort_order, instructions,
                   crypto_address, crypto_network, crypto_currency,
                   bank_name, bank_account_name, bank_account_number,
                   bank_routing_number, bank_swift, bank_iban, bank_currency, logo_url,
                   bank_rail, bank_account_type, bank_address, beneficiary_address)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s)
                RETURNING id
                """,
                params,
            )
            row = cur.fetchone()
            return row["id"] if row else None
        else:
            cur.execute(
                """
                INSERT INTO payment_methods
                  (type, label, enabled, sort_order, instructions,
                   crypto_address, crypto_network, crypto_currency,
                   bank_name, bank_account_name, bank_account_number,
                   bank_routing_number, bank_swift, bank_iban, bank_currency, logo_url,
                   bank_rail, bank_account_type, bank_address, beneficiary_address)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
            return cur.lastrowid


def update_payment_method(
    method_id: int, type: str, label: str, enabled: bool, sort_order: int,
    instructions: str = None,
    crypto_address: str = None, crypto_network: str = None, crypto_currency: str = None,
    bank_name: str = None, bank_account_name: str = None, bank_account_number: str = None,
    bank_routing_number: str = None, bank_swift: str = None, bank_iban: str = None,
    bank_currency: str = None, logo_url: str = None,
    bank_rail: str = None, bank_account_type: str = None,
    bank_address: str = None, beneficiary_address: str = None,
):
    execute(
        """
        UPDATE payment_methods
        SET type = ?, label = ?, enabled = ?, sort_order = ?, instructions = ?,
            crypto_address = ?, crypto_network = ?, crypto_currency = ?,
            bank_name = ?, bank_account_name = ?, bank_account_number = ?,
            bank_routing_number = ?, bank_swift = ?, bank_iban = ?, bank_currency = ?,
            logo_url = ?, bank_rail = ?, bank_account_type = ?, bank_address = ?,
            beneficiary_address = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (type, label, bool(enabled), int(sort_order), instructions,
         crypto_address, crypto_network, crypto_currency,
         bank_name, bank_account_name, bank_account_number,
         bank_routing_number, bank_swift, bank_iban, bank_currency, logo_url,
         bank_rail, bank_account_type, bank_address, beneficiary_address,
         method_id),
    )


def delete_payment_method(method_id: int):
    """Safe to delete regardless of history — subscriptions snapshot their own
    copy of the destination details (pay_address/pay_currency/method_type) at
    creation time, so deleting the source method never corrupts past orders."""
    execute("DELETE FROM payment_methods WHERE id = ?", (method_id,))


# ── Admin queries ──────────────────────────────────────────────────────────────

def admin_get_users() -> list[dict]:
    """All users with their latest subscription status."""
    if _USE_POSTGRES:
        return fetchall("""
            SELECT u.username, u.deriv_account, u.created_at, u.avatar_url,
                   s.plan, s.status AS sub_status, s.expires_at, s.price_usd
            FROM users u
            LEFT JOIN (
                SELECT DISTINCT ON (username) *
                FROM subscriptions
                ORDER BY username, created_at DESC
            ) s ON s.username = u.username
            ORDER BY u.created_at DESC
        """)
    return fetchall("""
        SELECT u.username, u.deriv_account, u.created_at, u.avatar_url,
               s.plan, s.status AS sub_status, s.expires_at, s.price_usd
        FROM users u
        LEFT JOIN (
            SELECT * FROM subscriptions
            GROUP BY username
            HAVING created_at = MAX(created_at)
        ) s ON s.username = u.username
        ORDER BY u.created_at DESC
    """)


def admin_get_subscriptions() -> list[dict]:
    """All subscriptions, newest first."""
    return fetchall("SELECT * FROM subscriptions ORDER BY created_at DESC")


def admin_get_stats() -> dict:
    """Aggregate stats for the admin overview."""
    users_row    = fetchone("SELECT COUNT(*) AS cnt FROM users")
    total_users  = int(users_row["cnt"]) if users_row else 0

    active_row   = fetchone("SELECT COUNT(*) AS cnt FROM subscriptions WHERE status = 'active'")
    active_subs  = int(active_row["cnt"]) if active_row else 0

    revenue_row  = fetchone("SELECT COALESCE(SUM(price_usd), 0) AS total FROM subscriptions WHERE status = 'active'")
    total_revenue = float(revenue_row["total"]) if revenue_row else 0.0

    plan_rows = fetchall("SELECT plan, COUNT(*) AS cnt FROM subscriptions WHERE status = 'active' GROUP BY plan")
    by_plan   = {r["plan"]: int(r["cnt"]) for r in plan_rows}

    return {
        "total_users":   total_users,
        "active_subs":   active_subs,
        "total_revenue": round(total_revenue, 2),
        "by_plan":       by_plan,
    }


def admin_revoke_subscription(sub_id: int):
    execute("UPDATE subscriptions SET status = 'revoked' WHERE id = ?", (sub_id,))


def admin_grant_subscription(username: str, plan: str):
    """Manually grant a free subscription (no payment required)."""
    import time as _time
    expires_at = _expiry_for_plan(plan)
    execute(
        """
        INSERT INTO subscriptions
          (username, plan, status, payment_id, pay_address, pay_amount, pay_currency, price_usd, expires_at)
        VALUES (?, ?, 'active', ?, '', 0, 'manual', 0, ?)
        """,
        (username, plan, f"manual_{username}_{int(_time.time())}", expires_at),
    )


def get_admin_usernames() -> list[str]:
    rows = fetchall("SELECT username FROM users WHERE is_admin = ?", (True,))
    return [r["username"] for r in rows]


# ── Account deletion (Play Store requirement) ─────────────────────────────────

# Tables whose rows belong to one user and are deleted with the account.


# ── Plans and sales (payments.py) ─────────────────────────────────────────────

def get_plan_rows() -> list[dict]:
    return fetchall("SELECT * FROM plans ORDER BY sort, key")


def insert_plan(key: str, label: str, usd: float, days: int | None, period: str,
                badge: str | None, sort: int, active: bool):
    execute("INSERT INTO plans (key, label, usd, days, period, badge, sort, active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (key, label, usd, days, period, badge, sort, 1 if active else 0))


def update_plan(key: str, fields: dict):
    allowed = ("label", "usd", "days", "period", "badge", "sort", "active")
    sets = [(k, (1 if v else 0) if k == "active" else v) for k, v in fields.items() if k in allowed]
    if not sets:
        return
    execute(f"UPDATE plans SET {', '.join(f'{k} = ?' for k, _ in sets)}, updated_at = CURRENT_TIMESTAMP "
            "WHERE key = ?", (*[v for _, v in sets], key))


def get_promotion_rows() -> list[dict]:
    return fetchall("SELECT * FROM promotions ORDER BY starts_at DESC, id DESC")


def insert_promotion(name: str, percent: int, starts_at, ends_at, plan_keys: str | None,
                     created_by: str) -> int:
    with get_conn() as (conn, cur):
        return _insert_returning_id(
            cur,
            "INSERT INTO promotions (name, percent, starts_at, ends_at, plan_keys, active, created_by) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (name, percent, starts_at, ends_at, plan_keys, created_by))


def update_promotion(promo_id: int, fields: dict):
    allowed = ("name", "percent", "starts_at", "ends_at", "plan_keys", "active")
    sets = [(k, (1 if v else 0) if k == "active" else v) for k, v in fields.items() if k in allowed]
    if not sets:
        return
    execute(f"UPDATE promotions SET {', '.join(f'{k} = ?' for k, _ in sets)} WHERE id = ?",
            (*[v for _, v in sets], promo_id))



# ── Touch lab (core/touch_lab.py) ─────────────────────────────────────────────

def touch_lab_add_signal(bar_epoch: int, side: int, price: float) -> bool:
    """Record a signal once. True if it was new."""
    if fetchone("SELECT 1 FROM touch_lab_signals WHERE bar_epoch = ?", (bar_epoch,)):
        return False
    execute("INSERT INTO touch_lab_signals (bar_epoch, side, signal_price) VALUES (?, ?, ?)",
            (bar_epoch, side, price))
    return True


def touch_lab_get_signal(bar_epoch: int) -> dict | None:
    return fetchone("SELECT * FROM touch_lab_signals WHERE bar_epoch = ?", (bar_epoch,))


def touch_lab_mark(bar_epoch: int, column: str):
    if column not in ("quoted_at", "traded_at", "gave_up_at"):
        raise ValueError(column)
    execute(f"UPDATE touch_lab_signals SET {column} = CURRENT_TIMESTAMP WHERE bar_epoch = ?", (bar_epoch,))


def touch_lab_note(bar_epoch: int, note: str):
    execute("UPDATE touch_lab_signals SET note = ? WHERE bar_epoch = ?", (note, bar_epoch))


def touch_lab_unfinished_signals() -> list[dict]:
    """Signals still waiting for quotes, or for demo buys when demo is on."""
    import os
    demo = bool((os.getenv("TOUCH_LAB_DEMO_TOKEN") or "").strip())
    cond = "(quoted_at IS NULL OR traded_at IS NULL)" if demo else "quoted_at IS NULL"
    return fetchall(f"SELECT * FROM touch_lab_signals WHERE gave_up_at IS NULL AND {cond} ORDER BY bar_epoch")


def touch_lab_save_quotes(bar_epoch, side, ref_price, spot, rows):
    with get_conn() as (conn, cur):
        p = _ph()
        for days, pct, ask, payout, error in rows:
            cur.execute(f"INSERT INTO touch_lab_quotes (bar_epoch, side, ref_price, spot, days, pct, ask, payout, error) "
                        f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})",
                        (bar_epoch, side, ref_price, spot, days, pct, ask, payout, error))


def touch_lab_has_trade(bar_epoch: int, days: int, pct: float) -> bool:
    return fetchone("SELECT 1 FROM touch_lab_trades WHERE bar_epoch = ? AND days = ? AND ABS(pct - ?) < 0.0001",
                    (bar_epoch, days, pct)) is not None


def touch_lab_save_trade(bar_epoch, days, pct, contract_id, barrier, entry_spot, stake, payout, expiry_epoch):
    execute("INSERT INTO touch_lab_trades (bar_epoch, days, pct, contract_id, barrier, entry_spot, stake, payout, "
            "expiry_epoch) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bar_epoch, days, pct, contract_id, barrier, entry_spot, stake, payout, expiry_epoch))


def touch_lab_open_trades() -> list[dict]:
    return fetchall("SELECT * FROM touch_lab_trades WHERE status = 'open' ORDER BY id")


def touch_lab_settle(trade_id: int, status: str, profit: float):
    execute("UPDATE touch_lab_trades SET status = ?, profit = ?, settled_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, profit, trade_id))


def touch_lab_trades() -> list[dict]:
    return fetchall("SELECT * FROM touch_lab_trades ORDER BY id DESC")


def touch_lab_signals() -> list[dict]:
    return fetchall("SELECT * FROM touch_lab_signals ORDER BY bar_epoch DESC LIMIT 100")


def touch_lab_recent_quotes(limit: int = 60) -> list[dict]:
    return fetchall("SELECT * FROM touch_lab_quotes ORDER BY id DESC LIMIT ?", (limit,))


# ── Referral partners ─────────────────────────────────────────────────────────
# See partners.py. A partner applies, an admin approves and a code is issued.
# A user can be linked to one partner (by code, install link or by an admin).
# Every paid subscription a linked user has approved earns the partner a
# commission of the amount actually paid, recorded in that currency.

def get_partner(username: str) -> dict | None:
    return fetchone("SELECT * FROM partners WHERE username = ?", (username,))


def get_partner_by_code(code: str) -> dict | None:
    return fetchone("SELECT * FROM partners WHERE code = ?", ((code or "").strip().upper(),))


def upsert_partner_application(username: str, full_name: str, phone: str, promote: str | None,
                               payout_method: str | None, payout_details: str | None,
                               terms_version: str):
    """New application, or a re-application after a decline (back to pending)."""
    if get_partner(username):
        execute("UPDATE partners SET status = 'pending', full_name = ?, phone = ?, promote = ?, "
                "payout_method = ?, payout_details = ?, terms_version = ?, "
                "accepted_at = CURRENT_TIMESTAMP, applied_at = CURRENT_TIMESTAMP, "
                "reviewed_at = NULL, reviewed_by = NULL, review_note = NULL WHERE username = ?",
                (full_name, phone, promote, payout_method, payout_details, terms_version, username))
    else:
        execute("INSERT INTO partners (username, status, full_name, phone, promote, payout_method, "
                "payout_details, terms_version) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?)",
                (username, full_name, phone, promote, payout_method, payout_details, terms_version))


def set_partner_payout_details(username: str, method: str, details: str):
    execute("UPDATE partners SET payout_method = ?, payout_details = ? WHERE username = ?",
            (method, details, username))


def review_partner(username: str, status: str, admin: str, note: str | None = None,
                   code: str | None = None):
    if code:
        execute("UPDATE partners SET status = ?, code = COALESCE(code, ?), reviewed_at = CURRENT_TIMESTAMP, "
                "reviewed_by = ?, review_note = ? WHERE username = ?",
                (status, code, admin, note, username))
    else:
        execute("UPDATE partners SET status = ?, reviewed_at = CURRENT_TIMESTAMP, reviewed_by = ?, "
                "review_note = ? WHERE username = ?", (status, admin, note, username))


def get_referral(referred_username: str) -> dict | None:
    return fetchone("SELECT * FROM referrals WHERE referred_username = ?", (referred_username,))


def set_referral(referred_username: str, partner_username: str, source: str,
                 created_by: str | None = None, replace: bool = False) -> bool:
    """Link a user to a partner. Without replace, an existing link wins."""
    existing = get_referral(referred_username)
    if existing and not replace:
        return False
    if existing:
        execute("UPDATE referrals SET partner_username = ?, source = ?, created_by = ?, "
                "created_at = CURRENT_TIMESTAMP WHERE referred_username = ?",
                (partner_username, source, created_by, referred_username))
    else:
        execute("INSERT INTO referrals (referred_username, partner_username, source, created_by) "
                "VALUES (?, ?, ?, ?)", (referred_username, partner_username, source, created_by))
    return True


def remove_referral(referred_username: str):
    execute("DELETE FROM referrals WHERE referred_username = ?", (referred_username,))


def has_paid_subscription(username: str) -> bool:
    """Any payment approved before (free grants don't count)."""
    row = fetchone("SELECT 1 FROM subscriptions WHERE username = ? AND status IN ('active', 'expired') "
                   "AND COALESCE(pay_amount, 0) > 0 AND pay_currency <> 'manual' LIMIT 1", (username,))
    return row is not None


def get_partner_referrals(partner_username: str) -> list[dict]:
    """Each referred user with their latest paid plan, if any."""
    rows = fetchall("SELECT referred_username, source, created_at FROM referrals "
                    "WHERE partner_username = ? ORDER BY created_at DESC", (partner_username,))
    for r in rows:
        sub = get_active_subscription(r["referred_username"])
        paid = sub and float(sub.get("pay_amount") or 0) > 0 and sub.get("pay_currency") != "manual"
        r["plan"] = sub["plan"] if paid else None
        r["subscribed"] = bool(paid)
        r["ever_paid"] = bool(paid) or has_paid_subscription(r["referred_username"])
    return rows


def record_partner_commission(sub: dict, currency: str) -> dict | None:
    """Commission for one approved, paid subscription of a referred user.
    Idempotent on the subscription id. Returns the new row, or None."""
    amount = float(sub.get("pay_amount") or 0)
    if amount <= 0 or sub.get("pay_currency") == "manual":
        return None
    ref = get_referral(sub["username"])
    if not ref:
        return None
    partner = get_partner(ref["partner_username"])
    if not partner or partner["status"] != "approved":
        return None
    rate = float(partner.get("rate") or 0.5)
    price_usd = float(sub.get("price_usd") or 0) or None
    commission = round(amount * rate, 2)
    commission_usd = round(price_usd * rate, 2) if price_usd else None
    p = _ph()
    with get_conn() as (conn, cur):
        cur.execute(f"SELECT 1 FROM partner_commissions WHERE subscription_id = {p}", (sub["id"],))
        if cur.fetchone():
            return None
        cid = _insert_returning_id(
            cur,
            "INSERT INTO partner_commissions (subscription_id, partner_username, referred_username, plan, "
            "amount_paid, currency, price_usd, rate, commission, commission_usd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sub["id"], partner["username"], sub["username"], sub["plan"], amount, currency,
             price_usd, rate, commission, commission_usd))
    return {"id": cid, "partner_username": partner["username"], "commission": commission,
            "currency": currency, "plan": sub["plan"]}


def void_partner_commission(commission_id: int, reason: str) -> bool:
    """Only commissions not yet paid can be voided."""
    row = fetchone("SELECT status FROM partner_commissions WHERE id = ?", (commission_id,))
    if not row or row["status"] != "owed":
        return False
    execute("UPDATE partner_commissions SET status = 'void', void_reason = ? WHERE id = ?",
            (reason, commission_id))
    return True


def void_commission_for_subscription(sub_id: int, reason: str):
    execute("UPDATE partner_commissions SET status = 'void', void_reason = ? "
            "WHERE subscription_id = ? AND status = 'owed'", (reason, sub_id))


def get_partner_commissions(partner_username: str, limit: int = 200) -> list[dict]:
    return fetchall("SELECT * FROM partner_commissions WHERE partner_username = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?", (partner_username, limit))


def get_partner_payouts(partner_username: str) -> list[dict]:
    return fetchall("SELECT * FROM partner_payouts WHERE partner_username = ? "
                    "ORDER BY created_at DESC, id DESC", (partner_username,))


def partner_totals(partner_username: str) -> dict:
    """{'owed': {cur: amount}, 'paid': {cur: amount}}"""
    rows = fetchall("SELECT status, currency, SUM(commission) AS total, COUNT(*) AS n "
                    "FROM partner_commissions WHERE partner_username = ? AND status IN ('owed', 'paid') "
                    "GROUP BY status, currency", (partner_username,))
    out = {"owed": {}, "paid": {}}
    for r in rows:
        out[r["status"]][r["currency"]] = round(float(r["total"] or 0), 2)
    return out


def record_partner_payout(partner_username: str, currency: str, reference: str | None,
                          admin: str) -> dict | None:
    """Mark everything owed in one currency as paid, as one payout."""
    p = _ph()
    with get_conn() as (conn, cur):
        cur.execute(f"SELECT id, commission FROM partner_commissions WHERE partner_username = {p} "
                    f"AND currency = {p} AND status = 'owed'", (partner_username, currency))
        rows = cur.fetchall()
        if not rows:
            return None
        rows = [dict(r) for r in rows]
        amount = round(sum(float(r["commission"]) for r in rows), 2)
        pid = _insert_returning_id(
            cur,
            "INSERT INTO partner_payouts (partner_username, currency, amount, commission_count, "
            "reference, created_by) VALUES (?, ?, ?, ?, ?, ?)",
            (partner_username, currency, amount, len(rows), reference, admin))
        ids = [r["id"] for r in rows]
        cur.execute(f"UPDATE partner_commissions SET status = 'paid', payout_id = {p} "
                    f"WHERE id IN ({', '.join([p] * len(ids))})", (pid, *ids))
    return {"id": pid, "amount": amount, "currency": currency, "count": len(rows)}


def admin_list_partners() -> list[dict]:
    rows = fetchall("SELECT username, status, code, full_name, phone, promote, payout_method, rate, "
                    "applied_at, reviewed_at, review_note FROM partners ORDER BY applied_at DESC")
    counts = {r["partner_username"]: int(r["n"]) for r in
              fetchall("SELECT partner_username, COUNT(*) AS n FROM referrals GROUP BY partner_username")}
    for r in rows:
        r["referrals"] = counts.get(r["username"], 0)
        r.update(partner_totals(r["username"]))
    return rows


_USER_TABLES = ("fcm_tokens", "user_risk_state", "password_resets",
                "trend_positions", "trend_entry_skips", "trend_account_snapshots",
                "subscription_cover_awards", "support_messages", "support_tickets",
                "trade_results", "signals", "app_events")

def delete_user_account(username: str):
    """Delete a user and all their personal data in one transaction.

    Payment records are kept for accounting with the email replaced, as the
    privacy policy discloses. Everything else is removed.
    """
    p = _ph()
    anon = "deleted-user"
    with get_conn() as (conn, cur):
        for table in _USER_TABLES:
            cur.execute(f"DELETE FROM {table} WHERE username = {p}", (username,))
        cur.execute(f"UPDATE subscriptions SET username = {p} WHERE username = {p}",
                    (anon, username))
        # Partner programme: drop the partner profile and links; keep
        # commission and payout records for accounting, without the email.
        cur.execute(f"DELETE FROM partners WHERE username = {p}", (username,))
        cur.execute(f"DELETE FROM referrals WHERE referred_username = {p} OR partner_username = {p}",
                    (username, username))
        cur.execute(f"UPDATE partner_commissions SET partner_username = {p} WHERE partner_username = {p}",
                    (anon, username))
        cur.execute(f"UPDATE partner_commissions SET referred_username = {p} WHERE referred_username = {p}",
                    (anon, username))
        cur.execute(f"UPDATE partner_payouts SET partner_username = {p} WHERE partner_username = {p}",
                    (anon, username))
        cur.execute(f"DELETE FROM users WHERE username = {p}", (username,))


init_db()