"""
payments.py — plan pricing.

Plans and sales live in the database (tables `plans` and `promotions`) and
are edited from Admin > Plans; see pricing_admin.py. The first deploy seeds
them with the values that used to be hard-coded here (database.SEED_PLANS /
SEED_PROMO), so nothing changes for users until an admin edits them.

Payment collection is manual and admin-managed (crypto wallet or bank
transfer, reviewed by an admin in-app). An order's price is fixed when it is
created (subscriptions.price_usd / pay_amount), so editing a plan or a sale
never changes orders already in progress.

Rules that keep money safe:
- Plans are never deleted, only hidden (active = 0). Hidden plans can't be
  ordered or granted, but orders and subscriptions already on them work.
- Monthly and yearly keep their 30/365 day length: Quiet Month and Red Year
  Cover are calculated on it (subscription_cover.PLAN_DAYS). Lifetime never
  expires. New plans can have any length.
- If the database can't be read, the last good copy is used, and before
  any successful read, the seed values.
"""

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("Payments")

CACHE_SECONDS = 30
FIXED_LENGTH_PLANS = {"monthly": 30, "yearly": 365, "lifetime": None}

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "plans": None, "promos": None}


def _seed_plans() -> list[dict]:
    import database as db
    return [{"key": k, "label": l, "usd": u, "days": d, "period": p, "badge": b,
             "sort": s, "active": 1} for k, l, u, d, p, b, s in db.SEED_PLANS]


def _seed_promos() -> list[dict]:
    import database as db
    name, pct, start, end = db.SEED_PROMO
    return [{"id": 0, "name": name, "percent": pct, "starts_at": start, "ends_at": end,
             "plan_keys": None, "active": 1}]


def invalidate():
    with _lock:
        _cache["at"] = 0.0


def _load() -> tuple[list[dict], list[dict]]:
    with _lock:
        if _cache["plans"] is not None and time.time() - _cache["at"] < CACHE_SECONDS:
            return _cache["plans"], _cache["promos"]
    try:
        import database as db
        plans = [dict(r) for r in db.get_plan_rows()]
        promos = [dict(r) for r in db.get_promotion_rows()]
        if not plans:
            raise RuntimeError("no plans in the database")
        with _lock:
            _cache.update(at=time.time(), plans=plans, promos=promos)
        return plans, promos
    except Exception as e:
        logger.error(f"Loading plans failed, using last known prices: {e}")
        with _lock:
            if _cache["plans"] is not None:
                return _cache["plans"], _cache["promos"]
        return _seed_plans(), _seed_promos()


def _utc(v) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00").replace(" ", "T"))
        except ValueError:
            return None
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)


def _keys(promo: dict) -> Optional[list[str]]:
    raw = promo.get("plan_keys")
    if not raw:
        return None
    try:
        keys = json.loads(raw) if isinstance(raw, str) else list(raw)
        return [str(k) for k in keys] or None
    except Exception:
        return None


# ── Plans ─────────────────────────────────────────────────────────────────────

def all_plans() -> list[dict]:
    """Every plan, hidden ones included, in display order."""
    return _load()[0]


def get_plan(key: str) -> Optional[dict]:
    return next((p for p in all_plans() if p["key"] == key), None)


def is_orderable(key: str) -> bool:
    p = get_plan(key)
    return bool(p and int(p.get("active") or 0))


def plan_days(key: str) -> Optional[int]:
    """Length in days, None for a plan that never expires. Raises KeyError
    for an unknown plan: never treat a typo as lifetime."""
    p = get_plan(key)
    if p is None:
        raise KeyError(key)
    return int(p["days"]) if p.get("days") is not None else None


# ── Sales ─────────────────────────────────────────────────────────────────────

def live_promotions(now: Optional[datetime] = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    out = []
    for pr in _load()[1]:
        start, end = _utc(pr.get("starts_at")), _utc(pr.get("ends_at"))
        if int(pr.get("active") or 0) and start and end and start <= now < end:
            out.append(pr)
    return out


def promo_for(plan: str, now: Optional[datetime] = None) -> Optional[dict]:
    """The sale that applies to this plan now: the biggest discount if two
    overlap."""
    best = None
    for pr in live_promotions(now):
        keys = _keys(pr)
        if keys is None or plan in keys:
            if best is None or int(pr["percent"]) > int(best["percent"]):
                best = pr
    return best


def promo_active(now: Optional[datetime] = None) -> bool:
    return bool(live_promotions(now))


def plan_price_usd(plan: str, now: Optional[datetime] = None) -> float:
    """What a new order for `plan` costs right now, after any sale."""
    p = get_plan(plan)
    if p is None:
        raise KeyError(plan)
    base = float(p["usd"])
    pr = promo_for(plan, now)
    if pr:
        return round(base * (100 - int(pr["percent"])) / 100, 2)
    return base


def plans_payload(now: Optional[datetime] = None) -> dict:
    """For GET /subscription/plans.

    `plan_list` (active plans in order, with labels) is what current apps
    show. `plans` and `promo` keep the shape older app versions read: they
    show monthly, yearly and lifetime cards by key, so those keys stay in
    `plans` even if hidden (an order for a hidden plan is refused)."""
    now = now or datetime.now(timezone.utc)
    plans = all_plans()
    live = live_promotions(now)

    def entry(p: dict) -> dict:
        pr = promo_for(p["key"], now)
        return {
            "key":          p["key"],
            "label":        p["label"],
            "days":         p.get("days"),
            "period":       p.get("period") or "",
            "badge":        p.get("badge") or None,
            "original_usd": float(p["usd"]),
            "price_usd":    plan_price_usd(p["key"], now),
            "percent_off":  int(pr["percent"]) if pr else None,
            "sale_ends_at": _utc(pr["ends_at"]).isoformat() if pr else None,
        }

    headline = max(live, key=lambda pr: int(pr["percent"])) if live else None
    return {
        "server_time": now.isoformat(),
        "promo": {
            "name":    headline["name"],
            "percent": int(headline["percent"]),
            "ends_at": _utc(headline["ends_at"]).isoformat(),
        } if headline else None,
        "plan_list": [entry(p) for p in plans if int(p.get("active") or 0)],
        "plans": {
            p["key"]: {k: v for k, v in entry(p).items() if k in ("label", "days", "original_usd", "price_usd")}
            for p in plans
            if int(p.get("active") or 0) or p["key"] in FIXED_LENGTH_PLANS
        },
    }
