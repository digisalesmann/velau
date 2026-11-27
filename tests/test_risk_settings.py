# Settings > Risk: per-user risk per signal (1-3%) and daily loss limit
# (3-3.5%), defaults unchanged, acknowledgement and balance rules enforced.

import os
import uuid

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
from user_models import create_access_token

client = TestClient(main.app)


class FakeSvc:
    balance = 1000.0

    def __init__(self, *a, **k):
        pass

    async def authenticate(self):
        pass

    async def get_account_info(self):
        return {"balance": FakeSvc.balance}

    async def close(self):
        pass


@pytest.fixture
def user(monkeypatch):
    import brokers.deriv_trading_service as dts
    monkeypatch.setattr(dts, "DerivTradingService", FakeSvc)
    FakeSvc.balance = 1000.0
    u = f"rs-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    db.execute("UPDATE users SET deriv_token = 'tok' WHERE username = ?", (u,))
    db.execute("INSERT INTO subscriptions (username, plan, payment_id, status) VALUES (?, 'monthly', ?, 'active')",
               (u, f"p-{u}"))
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


def _set(h, risk, daily=3.0, ack=True):
    return client.post("/settings/risk", headers=h,
                       json={"risk_pct": risk, "daily_loss_pct": daily, "acknowledged": ack})


def test_defaults_are_the_live_setup(user):
    _, h = user
    r = client.get("/settings/risk", headers=h).json()
    assert r["risk_pct"] == 1.0 and r["daily_loss_pct"] == 3.0 and r["is_default"] is True
    assert r["risk_options"][0] == 1.0 and r["risk_options"][-1] == 3.0
    assert r["daily_loss_options"] == [3.0, 3.1, 3.2, 3.3, 3.4, 3.5]


def test_only_allowed_steps(user):
    _, h = user
    for bad in (0.5, 1.1, 3.25, 5.0):
        assert _set(h, bad).status_code == 400, bad
    assert _set(h, 1.0, daily=2.9).status_code == 400
    assert _set(h, 1.0, daily=3.6).status_code == 400


def test_raising_needs_acknowledgement(user):
    u, h = user
    assert _set(h, 1.5, ack=False).status_code == 400
    assert _set(h, 1.0, daily=3.2, ack=False).status_code == 400
    assert _set(h, 1.5).status_code == 200
    assert db.get_user_risk_settings(u)["risk_pct"] == 1.5
    assert db.get_user_risk_settings(u)["risk_ack_at"] is not None


def test_above_2pct_needs_500_balance(user):
    u, h = user
    FakeSvc.balance = 499.0
    r = _set(h, 2.25)
    assert r.status_code == 400 and "500" in r.json()["detail"]
    assert _set(h, 2.0).status_code == 200              # 2% is fine at any balance
    FakeSvc.balance = 500.0
    assert _set(h, 3.0, daily=3.5).status_code == 200
    s = db.get_user_risk_settings(u)
    assert s["risk_pct"] == 3.0 and s["daily_loss_pct"] == 3.5


def test_back_to_defaults_is_stored_as_unset(user):
    u, h = user
    assert _set(h, 2.0, daily=3.3).status_code == 200
    assert _set(h, 1.0, daily=3.0, ack=False).status_code == 200   # lowering needs no ack
    s = db.get_user_risk_settings(u)
    assert s["risk_pct"] is None and s["daily_loss_pct"] is None
    assert client.get("/settings/risk", headers=h).json()["is_default"] is True


def test_settings_reach_the_bot_query(user):
    u, h = user
    _set(h, 2.5, daily=3.4)
    row = next(r for r in db.get_all_users_with_tokens() if r["username"] == u)
    assert row["risk_pct"] == 2.5 and row["daily_loss_pct"] == 3.4


def test_unsubscribed_user_cannot_change_risk():
    u = f"rs-free-{uuid.uuid4().hex[:6]}@example.com"
    db.create_user(u, "x")
    h = {"Authorization": f"Bearer {create_access_token({'sub': u})}"}
    assert client.get("/settings/risk", headers=h).status_code == 402
