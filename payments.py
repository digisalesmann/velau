"""
payments.py — plan pricing.

Payment collection is manual and admin-managed (crypto wallet or bank
transfer, reviewed by an admin in-app) — see database.py's
payment_methods/subscriptions tables and main.py's /subscription/* and
/admin/payment_methods, /admin/subscriptions/* endpoints.
"""

from datetime import datetime, timezone, timedelta
from typing import Optional

PLANS: dict[str, dict] = {
    "monthly": {
        "usd":   149.90,
        "label": "Monthly",
        "days":  30,
    },
    "yearly": {
        "usd":   1699.00,
        "label": "Yearly",
        "days":  365,
    },
    "lifetime": {
        "usd":   7800.00,
        "label": "Lifetime",
        "days":  None,  # never expires
    },
}


# ── Promotion ────────────────────────────────────────────────────────────────
# Year-end sale: 60% off every plan until the end of 31 Dec 2026, Lagos time
# (WAT, UTC+1). The server is the source of truth: orders are priced here, and
# the app reads the end time from /subscription/plans for its countdown.
PROMO = {
    "name":     "Year-End Sale",
    "percent":  60,
    "ends_at":  datetime(2027, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=1))),
}


def promo_active(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return now < PROMO["ends_at"]


def plan_price_usd(plan: str, now: Optional[datetime] = None) -> float:
    """What a new order for `plan` costs right now, after any promotion."""
    base = PLANS[plan]["usd"]
    if promo_active(now):
        return round(base * (100 - PROMO["percent"]) / 100, 2)
    return base


def plans_payload(now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    active = promo_active(now)
    return {
        "server_time": now.isoformat(),
        "promo": {
            "name":    PROMO["name"],
            "percent": PROMO["percent"],
            "ends_at": PROMO["ends_at"].astimezone(timezone.utc).isoformat(),
        } if active else None,
        "plans": {
            key: {
                "label":         p["label"],
                "days":          p["days"],
                "original_usd":  p["usd"],
                "price_usd":     plan_price_usd(key, now),
            }
            for key, p in PLANS.items()
        },
    }
