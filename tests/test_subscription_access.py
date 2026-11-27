# Unpaid users can browse the app, but premium features and the bot need an
# active subscription (or admin). Open positions are always managed, even
# after a subscription lapses, so nothing is left unattended.

import asyncio
import os
import uuid

os.environ.pop("DATABASE_URL", None)

from fastapi.testclient import TestClient

import database as db
import main
from core import trend_strategy
from user_models import create_access_token

client = TestClient(main.app)


def _user(subscribed=False, admin=False, token=True):
    u = f"acc-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    if token:
        db.execute("UPDATE users SET deriv_token = ? WHERE username = ?", ("tok", u))
    if admin:
        db.set_admin(u, True)
    if subscribed:
        db.execute(
            "INSERT INTO subscriptions (username, plan, payment_id, status) VALUES (?, ?, ?, 'active')",
            (u, "monthly", f"pay-{u}"),
        )
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


def _row(u):
    return next(r for r in db.get_all_users_with_tokens() if r["username"] == u)


def test_has_access_flag():
    free, _ = _user()
    paid, _ = _user(subscribed=True)
    admin, _ = _user(admin=True)
    assert _row(free)["has_access"] is False
    assert _row(paid)["has_access"] is True
    assert _row(admin)["has_access"] is True


def test_expired_subscription_has_no_access():
    u, _ = _user()
    db.execute(
        "INSERT INTO subscriptions (username, plan, payment_id, status, expires_at) "
        "VALUES (?, 'monthly', ?, 'active', '2020-01-01 00:00:00')",
        (u, f"pay-{u}"),
    )
    assert _row(u)["has_access"] is False
    assert db.user_has_access(u) is False


def test_premium_endpoints_need_subscription():
    _, free = _user()
    for method, path, body in [
        ("get", "/signals", None),
        ("post", "/bot/my-toggle", None),
        ("post", "/deriv/connect", {"deriv_token": "x"}),
        ("post", "/trade", {"contract_type": "CALL", "amount": 1}),
    ]:
        r = getattr(client, method)(path, headers=free, **({"json": body} if body else {}))
        assert r.status_code == 402, (path, r.status_code, r.text)
        assert r.headers.get("x-subscription-required") == "1"


def test_paid_user_reaches_premium_endpoints():
    _, paid = _user(subscribed=True)
    assert client.get("/signals", headers=paid).status_code == 200
    assert client.post("/bot/my-toggle", headers=paid).status_code == 200


def test_free_user_can_still_browse():
    _, free = _user(token=False)
    for path in ("/session", "/subscription/status", "/subscription/plans"):
        assert client.get(path, headers=free).status_code == 200, path
    r = client.get("/dashboard", headers=free)
    assert r.status_code == 200
    body = r.json()
    assert body["subscription_active"] is False
    assert body["bot_status"] == "paused"


class _FakeSvc:
    def __init__(self, *a, **k):
        _FakeSvc.instances += 1
    async def authenticate(self): pass
    async def get_account_info(self): return {"balance": 1000.0}
    async def close(self): pass
_FakeSvc.instances = 0


def _run_user(u, positions, monkeypatch):
    trader = trend_strategy.TrendTrader.__new__(trend_strategy.TrendTrader)
    calls = {"enter": 0, "manage": 0}

    async def enter(*a, **k): calls["enter"] += 1
    async def manage(*a, **k):
        calls["manage"] += 1
        return False

    trader._enter = enter
    trader._manage_position = manage
    monkeypatch.setattr(trend_strategy, "DerivTradingService", _FakeSvc)
    monkeypatch.setattr(trend_strategy.db, "get_open_trend_positions", lambda _u: positions)
    monkeypatch.setattr(trend_strategy.db, "maybe_set_opening_balance", lambda *a: None)
    asyncio.run(trader._run_user(u, None, 0, 0, 0, {"long": True}, True, None))
    return calls


def test_bot_skips_new_entries_without_access(monkeypatch):
    u = {"username": "free", "deriv_token": "t", "has_access": False}
    assert _run_user(u, [], monkeypatch) == {"enter": 0, "manage": 0}


def test_bot_still_manages_open_positions_without_access(monkeypatch):
    u = {"username": "lapsed", "deriv_token": "t", "has_access": False}
    calls = _run_user(u, [{"sleeve": "long_a", "contract_id": "1"}], monkeypatch)
    assert calls == {"enter": 0, "manage": 1}


def test_bot_enters_for_subscribers(monkeypatch):
    u = {"username": "paid", "deriv_token": "t", "has_access": True}
    assert _run_user(u, [], monkeypatch) == {"enter": 1, "manage": 0}
