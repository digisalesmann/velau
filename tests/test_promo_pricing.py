from datetime import datetime, timezone, timedelta

import payments
from payments import PLANS, PROMO, plan_price_usd, plans_payload, promo_active

DURING = datetime(2026, 12, 31, 22, 59, 59, tzinfo=timezone.utc)  # 23:59:59 WAT
AFTER = datetime(2026, 12, 31, 23, 0, 0, tzinfo=timezone.utc)     # 00:00 WAT 1 Jan


def test_promo_ends_at_midnight_lagos_on_new_year():
    assert promo_active(DURING)
    assert not promo_active(AFTER)
    assert PROMO["ends_at"] == AFTER


def test_sixty_percent_off_during_sale():
    assert plan_price_usd("monthly", DURING) == 59.96
    assert plan_price_usd("yearly", DURING) == 679.60
    assert plan_price_usd("lifetime", DURING) == 3120.00


def test_full_price_after_sale():
    for plan, p in PLANS.items():
        assert plan_price_usd(plan, AFTER) == p["usd"]


def test_payload_shape():
    during = plans_payload(DURING)
    assert during["promo"]["percent"] == 60
    assert during["promo"]["ends_at"].startswith("2026-12-31T23:00:00")
    assert during["plans"]["monthly"]["original_usd"] == 149.90
    assert during["plans"]["monthly"]["price_usd"] == 59.96

    after = plans_payload(AFTER)
    assert after["promo"] is None
    assert after["plans"]["yearly"]["price_usd"] == 1699.00
