"""
First-party product analytics: where do people drop off between installing
the app and trading?

The app sends a handful of named events (EVENTS) tagged with a random
install id it generates on first launch. No third-party SDK, no device
identifiers, no IP addresses stored. If the user is signed in, the event is
also tagged with their username so steps can be followed across reinstalls;
deleting the account deletes those rows (database._USER_TABLES).

The admin funnel counts distinct installs reaching each step in a window.
Events older than RETENTION_DAYS are pruned.
"""
import json
import logging
import re
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

import database as db
from rate_limit import RateLimiter
from user_models import get_current_user

logger = logging.getLogger("Analytics")
router = APIRouter()

# Funnel order. Each is sent at most once per install by the app, except
# app_open (every cold start) and the *_tapped events.
FUNNEL = [
    ("app_open",          "Opened the app"),
    ("onboarding_done",   "Finished onboarding"),
    ("signed_up",         "Created an account"),
    ("terms_accepted",    "Accepted the terms"),
    ("questionnaire_done","Answered the questionnaire"),
    ("funding_info_done", "Read the funding guide"),
    ("plans_viewed",      "Saw the plans"),
    ("payment_started",   "Started a payment"),
    ("subscribed",        "Subscription active"),
    ("deriv_connected",   "Connected Deriv"),
]
EXTRA = {"deriv_signup_tapped", "signed_in"}
EVENTS = {k for k, _ in FUNNEL} | EXTRA

RETENTION_DAYS = 180
MAX_BATCH = 25
_INSTALL_RE = re.compile(r"^[A-Za-z0-9-]{16,64}$")
_limiter = RateLimiter(max_attempts=30, window_seconds=600)   # per install id
_last_prune = 0.0


def _ensure_table():
    with db.get_conn() as (conn, cur):
        if db._USE_POSTGRES:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS app_events (
                    id          BIGSERIAL PRIMARY KEY,
                    install_id  TEXT NOT NULL,
                    username    TEXT DEFAULT NULL,
                    name        TEXT NOT NULL,
                    props       TEXT DEFAULT NULL,
                    platform    TEXT DEFAULT NULL,
                    app_version TEXT DEFAULT NULL,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("ALTER TABLE app_events ENABLE ROW LEVEL SECURITY")
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS app_events (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    install_id  TEXT NOT NULL,
                    username    TEXT DEFAULT NULL,
                    name        TEXT NOT NULL,
                    props       TEXT DEFAULT NULL,
                    platform    TEXT DEFAULT NULL,
                    app_version TEXT DEFAULT NULL,
                    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_app_events_name_time ON app_events (name, created_at)")


try:
    _ensure_table()
except Exception as e:   # never block startup on analytics
    logger.warning(f"app_events table not ready: {e}")


def _optional_username(request: Request) -> str | None:
    """The signed-in user if a valid token was sent; events work without one."""
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() != "bearer ":
        return None
    try:
        from fastapi.security import HTTPAuthorizationCredentials
        user = get_current_user(HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth[7:].strip()))
        return user.username
    except Exception:
        return None


class EventIn(BaseModel):
    name: str = Field(max_length=40)
    props: dict | None = None


class EventsIn(BaseModel):
    install_id: str = Field(max_length=64)
    platform: str | None = Field(default=None, max_length=16)
    app_version: str | None = Field(default=None, max_length=24)
    events: list[EventIn] = Field(max_length=MAX_BATCH)


def _clean_props(props: dict | None) -> str | None:
    """Small flat props only (e.g. {"plan": "monthly"}); nothing nested or long."""
    if not props:
        return None
    out = {}
    for k, v in list(props.items())[:6]:
        if isinstance(k, str) and len(k) <= 24 and isinstance(v, (str, int, float, bool)):
            out[k] = v[:40] if isinstance(v, str) else v
    return json.dumps(out) if out else None


@router.post("/events")
def post_events(req: EventsIn, request: Request):
    global _last_prune
    if not _INSTALL_RE.match(req.install_id):
        raise HTTPException(status_code=400, detail="Bad install id")
    _limiter.check(req.install_id)
    username = _optional_username(request)
    rows = [(req.install_id, username, e.name, _clean_props(e.props), req.platform, req.app_version)
            for e in req.events if e.name in EVENTS]
    if rows:
        p = db._ph()
        with db.get_conn() as (conn, cur):
            cur.executemany(
                f"INSERT INTO app_events (install_id, username, name, props, platform, app_version) "
                f"VALUES ({p}, {p}, {p}, {p}, {p}, {p})", rows)
    if time.time() - _last_prune > 86400:
        _last_prune = time.time()
        try:
            cutoff = (datetime.utcnow() - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            db.execute("DELETE FROM app_events WHERE created_at < ?", (cutoff,))
        except Exception as e:
            logger.warning(f"app_events prune failed: {e}")
    return {"ok": True, "stored": len(rows)}


def _require_admin(user=Depends(get_current_user)):
    if not db.is_admin(user.username):
        raise HTTPException(status_code=403, detail="Admins only")
    return user


@router.get("/admin/funnel")
def admin_funnel(days: int = 30, user=Depends(_require_admin)):
    """Distinct installs reaching each step, among installs first seen in the
    window (a cohort, so later steps can't exceed earlier ones by much)."""
    days = max(1, min(days, RETENTION_DAYS))
    since = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    cohort = ("SELECT install_id FROM app_events GROUP BY install_id "
              "HAVING MIN(created_at) >= ?")
    rows = db.fetchall(
        f"SELECT name, COUNT(DISTINCT install_id) AS n FROM app_events "
        f"WHERE install_id IN ({cohort}) GROUP BY name", (since,))
    counts = {r["name"]: int(r["n"]) for r in rows}
    steps, prev = [], None
    for key, label in FUNNEL:
        n = counts.get(key, 0)
        steps.append({"key": key, "label": label, "installs": n,
                      "from_previous": round(n / prev, 3) if prev else None})
        prev = n or prev
    daily = db.fetchall(
        "SELECT DATE(first_seen) AS day, COUNT(*) AS installs FROM ("
        f"  SELECT install_id, MIN(created_at) AS first_seen FROM app_events GROUP BY install_id"
        ") t WHERE first_seen >= ? GROUP BY DATE(first_seen) ORDER BY day", (since,))
    return {"days": days, "steps": steps,
            "extra": {k: counts.get(k, 0) for k in sorted(EXTRA)},
            "daily_installs": [{"day": str(r["day"]), "installs": int(r["installs"])} for r in daily]}
