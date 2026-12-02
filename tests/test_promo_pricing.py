# Plans and sales (payments.py, pricing_admin.py): seeded from the values that
# used to be hard-coded, editable from Admin, safe for orders in progress.

import os
import uuid
from datetime import datetime, timedelta, timezone

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
import payments
from user_models import create_access_token

client = TestClient(main.app)

DURING = datetime(2026, 12, 31, 22, 59, 59, tzinfo=timezone.utc)  # 23:59:59 WAT
AFTER = datetime(2026, 12, 31, 23, 0, 0, tzinfo=timezone.utc)     # 00:00 WAT 1 Jan


@pytest.fixture(autouse=True)
def _restore_pricing():
    """Tests share one database file: put plans and sales back afterwards."""
    plans = [dict(r) for r in db.fetchall("SELECT * FROM plans")]
    promos = [dict(r) for r in db.fetchall("SELECT * FROM promotions")]
    payments.invalidate()
    yield
    db.execute("DELETE FROM plans")
    db.execute("DELETE FROM promotions")
    for p in plans:
        cols = list(p)
        db.execute(f"INSERT INTO plans ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                   tuple(p[c] for c in cols))
    for p in promos:
        cols = list(p)
        db.execute(f"INSERT INTO promotions ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                   tuple(p[c] for c in cols))
    payments.invalidate()


def _admin():
    u = f"price-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    db.set_admin(u, True)
    return {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


def _user():
    u = f"buyer-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


# ── Seeded values match what was hard-coded ───────────────────────────────────

def test_seeded_sale_ends_at_midnight_lagos_on_new_year():
    assert payments.promo_active(DURING)
    assert not payments.promo_active(AFTER)


def test_sixty_percent_off_during_sale():
    assert payments.plan_price_usd("monthly", DURING) == 59.96
    assert payments.plan_price_usd("yearly", DURING) == 679.60
    assert payments.plan_price_usd("lifetime", DURING) == 3120.00


def test_full_price_after_sale():
    assert payments.plan_price_usd("monthly", AFTER) == 149.90
    assert payments.plan_price_usd("yearly", AFTER) == 1699.00
    assert payments.plan_price_usd("lifetime", AFTER) == 7800.00
    assert payments.plan_days("monthly") == 30 and payments.plan_days("lifetime") is None


def test_payload_shape_new_and_legacy():
    during = payments.plans_payload(DURING)
    assert during["promo"]["percent"] == 60
    assert during["promo"]["ends_at"].startswith("2026-12-31T23:00:00")
    assert during["plans"]["monthly"] == {"label": "Monthly", "days": 30,
                                          "original_usd": 149.90, "price_usd": 59.96}
    keys = [p["key"] for p in during["plan_list"]]
    assert keys == ["monthly", "yearly", "lifetime"]
    yearly = during["plan_list"][1]
    assert yearly["badge"] == "BEST VALUE" and yearly["period"] == "per year" and yearly["percent_off"] == 60
    after = payments.plans_payload(AFTER)
    assert after["promo"] is None and after["plans"]["yearly"]["price_usd"] == 1699.00


def test_unknown_plan_never_treated_as_lifetime():
    with pytest.raises(KeyError):
        payments.plan_days("nope")
    with pytest.raises(KeyError):
        payments.plan_price_usd("nope")


# ── Admin edits ───────────────────────────────────────────────────────────────

def test_admin_changes_price_and_label():
    ah = _admin()
    r = client.post("/admin/plans/monthly", json={"usd": 99.0, "label": "Monthly Pro", "badge": "popular"},
                    headers=ah)
    assert r.status_code == 200, r.text
    m = next(p for p in r.json()["plans"] if p["key"] == "monthly")
    assert m["usd"] == 99.0 and m["label"] == "Monthly Pro" and m["badge"] == "POPULAR"
    assert payments.plan_price_usd("monthly", AFTER) == 99.0
    assert payments.plan_price_usd("monthly", DURING) == 39.6


def test_core_plan_length_is_fixed():
    ah = _admin()
    assert client.post("/admin/plans/monthly", json={"days": 31}, headers=ah).status_code == 400
    assert client.post("/admin/plans/lifetime", json={"days": 100}, headers=ah).status_code == 400
    assert client.post("/admin/plans/monthly", json={"days": 30}, headers=ah).status_code == 200


def test_admin_adds_plan_and_it_can_be_ordered():
    ah = _admin()
    r = client.post("/admin/plans", json={"label": "Quarterly", "usd": 399.0, "days": 90}, headers=ah)
    assert r.status_code == 200, r.text
    q = next(p for p in r.json()["plans"] if p["label"] == "Quarterly")
    assert q["key"] == "quarterly" and q["days"] == 90 and q["period"] == "per 3 months" and q["active"]
    assert "quarterly" in [p["key"] for p in payments.plans_payload(AFTER)["plan_list"]]
    # Approval uses the plan's length.
    assert payments.plan_days("quarterly") == 90
    # A second plan with the same name gets its own key.
    r = client.post("/admin/plans", json={"label": "Quarterly", "usd": 1.0, "days": 5}, headers=ah)
    assert any(p["key"] == "quarterly_2" for p in r.json()["plans"])
    assert client.post("/admin/plans", json={"label": "Bad", "usd": 0.5, "days": 5},
                       headers=ah).status_code == 400
    assert client.post("/admin/plans", json={"label": "Bad", "usd": 10}, headers=ah).status_code == 400


def test_hidden_plan_cant_be_ordered_but_stays_for_old_apps():
    ah = _admin()
    assert client.post("/admin/plans/lifetime", json={"active": False}, headers=ah).status_code == 200
    payload = payments.plans_payload(AFTER)
    assert "lifetime" not in [p["key"] for p in payload["plan_list"]]
    assert "lifetime" in payload["plans"]                     # older apps index it by key
    assert not payments.is_orderable("lifetime")
    assert payments.plan_days("lifetime") is None            # existing subscriptions still work
    _, h = _user()
    r = client.post("/subscription/create", json={"plan": "lifetime", "payment_method_id": 1}, headers=h)
    assert r.status_code == 400 and "isn't available" in r.json()["detail"]


def test_last_plan_cant_be_hidden():
    ah = _admin()
    client.post("/admin/plans/lifetime", json={"active": False}, headers=ah)
    client.post("/admin/plans/yearly", json={"active": False}, headers=ah)
    assert client.post("/admin/plans/monthly", json={"active": False}, headers=ah).status_code == 400


def test_non_admin_is_refused():
    _, h = _user()
    assert client.get("/admin/pricing", headers=h).status_code == 403
    assert client.post("/admin/plans/monthly", json={"usd": 1}, headers=h).status_code == 403


# ── Sales ─────────────────────────────────────────────────────────────────────

def test_sale_on_some_plans_and_overlaps_pick_biggest():
    ah = _admin()
    now = datetime.now(timezone.utc)
    # Stop the seeded sale so only ours count.
    for pr in client.get("/admin/pricing", headers=ah).json()["promotions"]:
        client.post(f"/admin/promotions/{pr['id']}/end", headers=ah)
    r = client.post("/admin/promotions", json={
        "name": "Easter Sale", "percent": 25, "ends_at": (now + timedelta(days=3)).isoformat(),
        "plan_keys": ["yearly"]}, headers=ah)
    assert r.status_code == 200, r.text
    assert payments.plan_price_usd("yearly") == 1274.25
    assert payments.plan_price_usd("monthly") == 149.90
    client.post("/admin/promotions", json={
        "name": "Flash", "percent": 40, "ends_at": (now + timedelta(hours=2)).isoformat()}, headers=ah)
    assert payments.plan_price_usd("yearly") == 1019.40 and payments.plan_price_usd("monthly") == 89.94
    payload = payments.plans_payload()
    assert payload["promo"]["name"] == "Flash" and payload["promo"]["percent"] == 40


def test_scheduled_sale_starts_later_and_can_be_stopped():
    ah = _admin()
    now = datetime.now(timezone.utc)
    for pr in client.get("/admin/pricing", headers=ah).json()["promotions"]:
        client.post(f"/admin/promotions/{pr['id']}/end", headers=ah)
    r = client.post("/admin/promotions", json={
        "name": "Next Week", "percent": 30, "starts_at": (now + timedelta(days=7)).isoformat(),
        "ends_at": (now + timedelta(days=9)).isoformat()}, headers=ah)
    sale = next(p for p in r.json()["promotions"] if p["name"] == "Next Week")
    assert sale["status"] == "scheduled" and payments.plan_price_usd("monthly") == 149.90
    assert payments.plan_price_usd("monthly", now + timedelta(days=8)) == 104.93
    r = client.post(f"/admin/promotions/{sale['id']}/end", headers=ah)
    assert next(p for p in r.json()["promotions"] if p["id"] == sale["id"])["status"] == "stopped"
    assert payments.plan_price_usd("monthly", now + timedelta(days=8)) == 149.90


def test_sale_validation():
    ah = _admin()
    now = datetime.now(timezone.utc)
    end = (now + timedelta(days=1)).isoformat()
    assert client.post("/admin/promotions", json={"name": "X1", "percent": 95, "ends_at": end},
                       headers=ah).status_code == 400
    assert client.post("/admin/promotions", json={"name": "Past", "percent": 10,
                       "ends_at": (now - timedelta(hours=1)).isoformat()}, headers=ah).status_code == 400
    assert client.post("/admin/promotions", json={"name": "Bad plan", "percent": 10, "ends_at": end,
                       "plan_keys": ["nope"]}, headers=ah).status_code == 400


def test_database_failure_keeps_last_prices(monkeypatch):
    payments.invalidate()
    assert payments.plan_price_usd("monthly", AFTER) == 149.90
    payments.invalidate()
    monkeypatch.setattr(db, "get_plan_rows", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert payments.plan_price_usd("monthly", AFTER) == 149.90
    assert payments.plan_days("yearly") == 365
