# Demo practice balance: sized and shown as the chosen amount plus gains and
# losses since, ONLY on a Deriv virtual account (never on a real one, even if
# the user's setting says demo).

import os
import uuid

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
import practice as pr
from user_models import create_access_token

client = TestClient(main.app)
PRACTICE = {"practice_balance": 300.0, "practice_anchor": 10_000.0}


def test_applies_only_on_virtual_accounts():
    assert pr.practice_balance(PRACTICE, "VRTC123", 10_000.0) == 300.0
    assert pr.practice_balance(PRACTICE, "CR456", 10_000.0) is None       # real: never
    assert pr.practice_balance(PRACTICE, None, 10_000.0) is None
    assert pr.effective_balance(PRACTICE, "CR456", 812.5) == 812.5


def test_gains_and_losses_carry_over():
    assert pr.practice_balance(PRACTICE, "VRTC1", 10_012.40) == 312.40
    assert pr.practice_balance(PRACTICE, "VRTC1", 9_990.0) == 290.0
    assert pr.practice_balance(PRACTICE, "VRTC1", 9_000.0) == 0.0          # never negative


def test_unset_uses_the_deriv_balance():
    assert pr.practice_balance({}, "VRTC1", 10_000.0) is None
    assert pr.effective_balance({"practice_balance": None}, "VRTC1", 10_000.0) == 10_000.0


class FakeSvc:
    info = {"balance": 10_000.0, "account_id": "VRTC9"}

    def __init__(self, *a, **k):
        pass

    async def authenticate(self):
        pass

    async def get_account_info(self):
        return dict(FakeSvc.info)

    async def close(self):
        pass


@pytest.fixture
def user(monkeypatch):
    import brokers.deriv_trading_service as dts
    monkeypatch.setattr(dts, "DerivTradingService", FakeSvc)
    FakeSvc.info = {"balance": 10_000.0, "account_id": "VRTC9"}
    u = f"pb-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    db.execute("UPDATE users SET deriv_token = 'tok', trade_account_type = 'demo' WHERE username = ?", (u,))
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


def test_set_snapshots_the_demo_balance(user):
    u, h = user
    r = client.post("/settings/practice-balance", json={"amount": 500}, headers=h)
    assert r.status_code == 200, r.text
    me = db.get_user(u)
    assert me["practice_balance"] == 500.0 and me["practice_anchor"] == 10_000.0
    got = client.get("/settings/practice-balance", headers=h).json()
    assert got["amount"] == 500.0 and got["active"] is True


def test_range_and_clear(user):
    u, h = user
    for bad in (50, 10_001):
        assert client.post("/settings/practice-balance", json={"amount": bad}, headers=h).status_code == 400
    client.post("/settings/practice-balance", json={"amount": 300}, headers=h)
    assert client.post("/settings/practice-balance", json={"amount": None}, headers=h).status_code == 200
    assert db.get_user(u)["practice_balance"] is None


def test_refuses_when_connection_is_not_a_demo_account(user):
    u, h = user
    FakeSvc.info = {"balance": 812.5, "account_id": "CR777"}   # token has no demo: fell back to real
    r = client.post("/settings/practice-balance", json={"amount": 300}, headers=h)
    assert r.status_code == 400 and db.get_user(u)["practice_balance"] is None


# ── Deriv's new API: demo ids look like DOT94957369 ──────────────────────────

def test_new_api_demo_account_is_recognised_by_its_label():
    assert pr.practice_balance(PRACTICE, "DOT94957369", 10_000.0, "demo") == 300.0


def test_label_real_always_wins():
    # Whatever the id looks like, an account Deriv labels "real" never gets it.
    assert pr.practice_balance(PRACTICE, "VRTC123", 10_000.0, "real") is None
    assert pr.practice_balance(PRACTICE, "DOT94957369", 10_000.0, "real") is None


def test_set_works_on_a_new_api_demo_account(user):
    u, h = user
    FakeSvc.info = {"balance": 10_000.0, "account_id": "DOT94957369", "account_type": "demo"}
    r = client.post("/settings/practice-balance", json={"amount": 300}, headers=h)
    assert r.status_code == 200, r.text
    assert db.get_user(u)["practice_balance"] == 300.0


def test_set_refused_on_a_real_labelled_account(user):
    u, h = user
    FakeSvc.info = {"balance": 812.5, "account_id": "CR777", "account_type": "real"}
    assert client.post("/settings/practice-balance", json={"amount": 300}, headers=h).status_code == 400
