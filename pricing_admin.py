"""
Admin > Plans: edit plan prices, names, badges and order, add plans, hide
plans, and schedule sales. Read by payments.py (cached for 30s; every write
here clears the cache so the change shows at once).

See payments.py for the rules that keep orders and subscriptions safe.
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import database as db
import payments
from user_models import get_current_user

logger = logging.getLogger("Pricing")
router = APIRouter()


def _require_admin(user=Depends(get_current_user)):
    if not db.is_admin(user.username):
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


class PlanIn(BaseModel):
    label: str | None = Field(None, max_length=30)
    usd: float | None = None
    days: int | None = None
    never_expires: bool = False          # with no days: a lifetime plan
    period: str | None = Field(None, max_length=20)
    badge: str | None = Field(None, max_length=16)
    sort: int | None = None
    active: bool | None = None


class PromoIn(BaseModel):
    name: str | None = Field(None, max_length=40)
    percent: int | None = None
    starts_at: str | None = None         # ISO 8601; empty on create = now
    ends_at: str | None = None
    plan_keys: list[str] | None = None   # None or [] = every plan
    all_plans: bool | None = None        # true clears plan_keys on update
    active: bool | None = None


def _parse_time(v: str, field: str) -> datetime:
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid {field}.")
    d = d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    return d


def _naive(d: datetime) -> str:
    return d.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _default_period(days: int | None) -> str:
    if days is None:
        return "one-time"
    if days == 30 or days == 31:
        return "per month"
    if days in (365, 366):
        return "per year"
    if days % 30 == 0 and days <= 330:
        return f"per {days // 30} months"
    if days % 7 == 0:
        return f"per {days // 7} weeks" if days > 7 else "per week"
    return f"per {days} days"


def _slug(label: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:24] or "plan"
    key, n = base, 2
    while payments.get_plan(key) or db.fetchone("SELECT 1 FROM plans WHERE key = ?", (key,)):
        key, n = f"{base}_{n}", n + 1
    return key


def _check_price(usd: float):
    if not (1 <= usd <= 100000):
        raise HTTPException(status_code=400, detail="Price must be between $1 and $100,000.")


def _check_days(days: int | None):
    if days is not None and not (1 <= days <= 3650):
        raise HTTPException(status_code=400, detail="Length must be 1 to 3,650 days.")


def _promo_status(pr: dict, now: datetime) -> str:
    start, end = payments._utc(pr["starts_at"]), payments._utc(pr["ends_at"])
    if not int(pr.get("active") or 0):
        return "stopped"
    if now < start:
        return "scheduled"
    if now >= end:
        return "ended"
    return "live"


def _pricing_out() -> dict:
    payments.invalidate()
    now = datetime.now(timezone.utc)
    plans = []
    for p in payments.all_plans():
        pr = payments.promo_for(p["key"], now)
        plans.append({
            "key": p["key"], "label": p["label"], "usd": float(p["usd"]), "days": p.get("days"),
            "period": p.get("period"), "badge": p.get("badge"), "sort": p.get("sort"),
            "active": bool(int(p.get("active") or 0)),
            "fixed_length": p["key"] in payments.FIXED_LENGTH_PLANS,
            "price_now": payments.plan_price_usd(p["key"], now),
            "percent_off": int(pr["percent"]) if pr else None,
        })
    promos = []
    for pr in db.get_promotion_rows():
        promos.append({
            "id": pr["id"], "name": pr["name"], "percent": int(pr["percent"]),
            "starts_at": payments._utc(pr["starts_at"]).isoformat(),
            "ends_at": payments._utc(pr["ends_at"]).isoformat(),
            "plan_keys": payments._keys(pr), "status": _promo_status(pr, now),
        })
    return {"plans": plans, "promotions": promos, "server_time": now.isoformat()}


# ── Plans ─────────────────────────────────────────────────────────────────────

@router.get("/admin/pricing")
def admin_pricing(user=Depends(_require_admin)):
    return _pricing_out()


@router.post("/admin/plans")
def admin_create_plan(req: PlanIn, user=Depends(_require_admin)):
    label = (req.label or "").strip()
    if len(label) < 2:
        raise HTTPException(status_code=400, detail="Give the plan a name.")
    if req.usd is None:
        raise HTTPException(status_code=400, detail="Set a price.")
    _check_price(req.usd)
    days = None if req.never_expires else req.days
    if days is None and not req.never_expires:
        raise HTTPException(status_code=400, detail="Set how many days the plan lasts, or make it never expire.")
    _check_days(days)
    key = _slug(label)
    sort = req.sort if req.sort is not None else max([int(p.get("sort") or 0) for p in payments.all_plans()] + [0]) + 10
    db.insert_plan(key, label, round(req.usd, 2), days, (req.period or "").strip() or _default_period(days),
                   (req.badge or "").strip().upper() or None, sort, True if req.active is None else req.active)
    payments.invalidate()
    logger.info(f"Admin {user.username} created plan {key}: {label} ${req.usd} / {days} days")
    return _pricing_out()


@router.post("/admin/plans/{key}")
def admin_update_plan(key: str, req: PlanIn, user=Depends(_require_admin)):
    plan = payments.get_plan(key)
    if not plan:
        payments.invalidate()
        plan = payments.get_plan(key)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found.")
    fields = {}
    if req.label is not None:
        if len(req.label.strip()) < 2:
            raise HTTPException(status_code=400, detail="Give the plan a name.")
        fields["label"] = req.label.strip()
    if req.usd is not None:
        _check_price(req.usd)
        fields["usd"] = round(req.usd, 2)
    if req.days is not None or req.never_expires:
        new_days = None if req.never_expires else req.days
        if key in payments.FIXED_LENGTH_PLANS and new_days != payments.FIXED_LENGTH_PLANS[key]:
            raise HTTPException(status_code=400, detail=f"The {plan['label']} plan's length is fixed "
                                                        "(subscription cover depends on it). Add a new plan instead.")
        _check_days(new_days)
        fields["days"] = new_days
    if req.period is not None:
        fields["period"] = req.period.strip() or _default_period(fields.get("days", plan.get("days")))
    if req.badge is not None:
        fields["badge"] = req.badge.strip().upper() or None
    if req.sort is not None:
        fields["sort"] = req.sort
    if req.active is not None:
        if not req.active and sum(1 for p in payments.all_plans()
                                  if int(p.get("active") or 0) and p["key"] != key) == 0:
            raise HTTPException(status_code=400, detail="At least one plan has to stay on sale.")
        fields["active"] = req.active
    db.update_plan(key, fields)
    payments.invalidate()
    logger.info(f"Admin {user.username} updated plan {key}: {fields}")
    return _pricing_out()


# ── Sales ─────────────────────────────────────────────────────────────────────

def _check_keys(keys: list[str] | None) -> str | None:
    if not keys:
        return None
    known = {p["key"] for p in payments.all_plans()}
    bad = [k for k in keys if k not in known]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown plan: {', '.join(bad)}.")
    return json.dumps(sorted(set(keys)))


@router.post("/admin/promotions")
def admin_create_promotion(req: PromoIn, user=Depends(_require_admin)):
    name = (req.name or "").strip()
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Name the sale, e.g. Easter Sale.")
    if req.percent is None or not (1 <= req.percent <= 90):
        raise HTTPException(status_code=400, detail="Discount must be 1% to 90%.")
    now = datetime.now(timezone.utc)
    start = _parse_time(req.starts_at, "start") if req.starts_at else now
    if not req.ends_at:
        raise HTTPException(status_code=400, detail="Set when the sale ends.")
    end = _parse_time(req.ends_at, "end")
    if end <= start or end <= now:
        raise HTTPException(status_code=400, detail="The end has to be after the start, and in the future.")
    if end - start > timedelta(days=366):
        raise HTTPException(status_code=400, detail="A sale can run for at most a year.")
    pid = db.insert_promotion(name, req.percent, _naive(start), _naive(end),
                              _check_keys(req.plan_keys), user.username)
    payments.invalidate()
    logger.info(f"Admin {user.username} created sale {pid}: {name} {req.percent}% {start} to {end}")
    return _pricing_out()


@router.post("/admin/promotions/{promo_id}")
def admin_update_promotion(promo_id: int, req: PromoIn, user=Depends(_require_admin)):
    row = db.fetchone("SELECT * FROM promotions WHERE id = ?", (promo_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Sale not found.")
    fields = {}
    if req.name is not None:
        if len(req.name.strip()) < 2:
            raise HTTPException(status_code=400, detail="Name the sale.")
        fields["name"] = req.name.strip()
    if req.percent is not None:
        if not (1 <= req.percent <= 90):
            raise HTTPException(status_code=400, detail="Discount must be 1% to 90%.")
        fields["percent"] = req.percent
    start = _parse_time(req.starts_at, "start") if req.starts_at else payments._utc(row["starts_at"])
    end = _parse_time(req.ends_at, "end") if req.ends_at else payments._utc(row["ends_at"])
    if req.starts_at or req.ends_at:
        if end <= start:
            raise HTTPException(status_code=400, detail="The end has to be after the start.")
        fields["starts_at"], fields["ends_at"] = _naive(start), _naive(end)
    if req.all_plans:
        fields["plan_keys"] = None
    elif req.plan_keys is not None:
        fields["plan_keys"] = _check_keys(req.plan_keys)
    if req.active is not None:
        fields["active"] = req.active
    db.update_promotion(promo_id, fields)
    payments.invalidate()
    logger.info(f"Admin {user.username} updated sale {promo_id}: {fields}")
    return _pricing_out()


@router.post("/admin/promotions/{promo_id}/end")
def admin_end_promotion(promo_id: int, user=Depends(_require_admin)):
    """Stop a sale now (or cancel a scheduled one)."""
    row = db.fetchone("SELECT * FROM promotions WHERE id = ?", (promo_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Sale not found.")
    db.update_promotion(promo_id, {"active": False})
    payments.invalidate()
    logger.info(f"Admin {user.username} stopped sale {promo_id} ({row['name']})")
    return _pricing_out()
