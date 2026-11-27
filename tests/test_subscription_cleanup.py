# Admin cleanup of orders that never involved a payment, and user cancels
# removing the unpaid order instead of leaving a 'cancelled' row behind.

import os
import uuid

os.environ.pop("DATABASE_URL", None)

from fastapi.testclient import TestClient

import database as db
import main
from user_models import create_access_token

client = TestClient(main.app)


def _user(admin=False):
    u = f"cl-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    if admin:
        db.set_admin(u, True)
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


def _order(u, status, days_old=0, proof=None):
    pid = f"p-{uuid.uuid4().hex[:10]}"
    db.execute(
        "INSERT INTO subscriptions (username, plan, payment_id, status, proof_reference, created_at) "
        "VALUES (?, 'monthly', ?, ?, ?, datetime('now', ?))",
        (u, pid, status, proof, f"-{days_old} days"),
    )
    return pid


def _exists(pid):
    return db.get_subscription_by_payment(pid) is not None


def test_cleanup_removes_only_unpaid_orders():
    _, admin = _user(admin=True)
    u, _ = _user()
    keep = [
        _order(u, "active", 40), _order(u, "revoked", 40), _order(u, "rejected", 40, proof="ref"),
        _order(u, "pending_review", 40, proof="ref"), _order(u, "pending", 2),
    ]
    gone = [_order(u, "cancelled", 1), _order(u, "cancelled", 30), _order(u, "pending", 10)]

    preview = client.post("/admin/subscriptions/cleanup", json={"dry_run": True}, headers=admin)
    assert preview.status_code == 200
    assert preview.json()["cancelled"] >= 2 and preview.json()["abandoned"] >= 1
    assert all(_exists(p) for p in keep + gone)          # preview deletes nothing

    r = client.post("/admin/subscriptions/cleanup", json={"dry_run": False}, headers=admin)
    assert r.status_code == 200 and r.json()["total"] >= 3
    assert all(_exists(p) for p in keep)
    assert not any(_exists(p) for p in gone)


def test_cleanup_is_admin_only():
    _, h = _user()
    assert client.post("/admin/subscriptions/cleanup", json={"dry_run": True},
                       headers=h).status_code == 403


def test_user_cancel_removes_the_unpaid_order():
    u, h = _user()
    pid = _order(u, "pending")
    assert client.post("/subscription/cancel", json={"payment_id": pid}, headers=h).status_code == 200
    assert not _exists(pid)
    # An order under review can't be cancelled.
    pid2 = _order(u, "pending_review", proof="ref")
    assert client.post("/subscription/cancel", json={"payment_id": pid2}, headers=h).status_code == 400
    assert _exists(pid2)
