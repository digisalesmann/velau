# In-app support (support.py): conversations, privacy between users, admin
# replies, unread counts, screenshots and push notifications.

import base64
import json
import os
import uuid

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
import storage
import support
from user_models import create_access_token

client = TestClient(main.app)


def _user(admin=False):
    u = f"sup-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    if admin:
        db.set_admin(u, True)
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


@pytest.fixture(autouse=True)
def _fakes(monkeypatch):
    """No real storage or push: record what would have been sent."""
    sent, files = [], {}
    monkeypatch.setattr(support, "_notify_admins",
                        lambda u, tid, subj, body, new: sent.append(("admins", tid, new)))
    monkeypatch.setattr(support, "_notify_user", lambda u, tid, body: sent.append((u, tid)))

    def up(name, data, ct):
        path = f"support/{name}.jpg"
        files[path] = data
        return path
    monkeypatch.setattr(storage, "upload_support_attachment", up)
    monkeypatch.setattr(storage, "get_support_attachment_bytes", lambda p: (files[p], "image/jpeg"))
    support.message_limiter._hits.clear()
    return sent


def _open(h, **kw):
    body = {"category": "bot", "subject": "Signal not executed",
            "message": "My account shows not executed for yesterday's signal.",
            "app_context": {"app_version": "1.1.0+5", "platform": "android"}, **kw}
    return client.post("/support/tickets", json=body, headers=h)


def test_full_conversation(_fakes):
    u, h = _user()
    admin, ah = _user(admin=True)
    r = _open(h)
    assert r.status_code == 200, r.text
    tid = r.json()["id"]
    assert ("admins", tid, True) in _fakes

    mine = client.get("/support/tickets", headers=h).json()["tickets"]
    assert [t["id"] for t in mine] == [tid] and mine[0]["status"] == "open"

    # The admin sees it with the account snapshot and app context.
    lst = client.get("/admin/support/tickets", headers=ah).json()
    t = next(t for t in lst["tickets"] if t["id"] == tid)
    assert t["admin_unread"] == 1 and lst["counts"]["open"] >= 1
    full = client.get(f"/support/tickets/{tid}", headers=ah).json()
    assert full["context"]["app"]["app_version"] == "1.1.0+5"
    assert full["context"]["account"]["deriv_connected"] is False
    assert db.get_support_ticket(tid)["admin_unread"] == 0          # opened = read

    # Admin replies: user is notified, has 1 unread, ticket awaits the user.
    assert client.post(f"/support/tickets/{tid}/messages", json={"message": "Checking now."},
                       headers=ah).status_code == 200
    assert (u, tid) in _fakes
    assert client.get("/support/unread", headers=h).json()["unread"] == 1
    conv = client.get(f"/support/tickets/{tid}", headers=h).json()
    assert conv["ticket"]["status"] == "awaiting_user"
    assert [m["sender"] for m in conv["messages"]] == ["user", "admin"]
    assert conv["messages"][1]["author"] == "Velau Support"           # admin email never shown
    assert "context" not in conv                                     # users don't get the snapshot
    assert client.get("/support/unread", headers=h).json()["unread"] == 0

    # User resolves, then a new message reopens it.
    assert client.post(f"/support/tickets/{tid}/status", json={"status": "resolved"},
                       headers=h).status_code == 200
    client.post(f"/support/tickets/{tid}/messages", json={"message": "It happened again."}, headers=h)
    assert db.get_support_ticket(tid)["status"] == "open"


def test_users_cannot_see_each_others_conversations():
    _, h1 = _user()
    _, h2 = _user()
    tid = _open(h1).json()["id"]
    assert client.get(f"/support/tickets/{tid}", headers=h2).status_code == 404
    assert client.post(f"/support/tickets/{tid}/messages", json={"message": "hi there"},
                       headers=h2).status_code == 404
    assert client.get("/admin/support/tickets", headers=h2).status_code == 403
    assert client.get("/support/tickets", headers=h2).json()["tickets"] == []


def test_users_can_only_resolve():
    _, h = _user()
    tid = _open(h).json()["id"]
    assert client.post(f"/support/tickets/{tid}/status", json={"status": "awaiting_user"},
                       headers=h).status_code == 403


def test_screenshot_is_private():
    _, h = _user()
    _, h2 = _user()
    _, ah = _user(admin=True)
    img = base64.b64encode(b"\xff\xd8fakejpeg").decode()
    tid = _open(h, image_base64=img).json()["id"]
    m = client.get(f"/support/tickets/{tid}", headers=h).json()["messages"][0]
    assert m["has_attachment"] is True
    assert client.get(f"/support/attachments/{m['id']}", headers=h).content == b"\xff\xd8fakejpeg"
    assert client.get(f"/support/attachments/{m['id']}", headers=ah).status_code == 200
    assert client.get(f"/support/attachments/{m['id']}", headers=h2).status_code == 404


def test_validation():
    _, h = _user()
    assert _open(h, category="nope").status_code == 400
    assert _open(h, message="short").status_code == 400
    assert _open(h, subject="x").status_code == 400
    assert _open(h, image_base64="not base64!!").status_code == 400
    tid = _open(h).json()["id"]
    assert client.post(f"/support/tickets/{tid}/messages", json={"message": "  "},
                       headers=h).status_code == 400


def test_daily_limit_on_new_conversations():
    _, h = _user()
    for _ in range(support.MAX_NEW_PER_DAY):
        assert _open(h).status_code == 200
    assert _open(h).status_code == 429


def test_app_context_is_trimmed():
    out = support._clean_context({"app_version": "1.1.0+5", "x" * 50: "y", "nested": {"a": 1},
                                  "long": "z" * 500})
    assert out == {"app_version": "1.1.0+5"}


def test_deleting_the_account_deletes_conversations():
    u, h = _user()
    tid = _open(h).json()["id"]
    db.delete_user_account(u)
    assert db.get_support_ticket(tid) is None
    assert db.get_support_messages(tid) == []


def test_admin_sees_current_account_state():
    """Details change after the conversation starts: the admin view shows
    the live state alongside the snapshot."""
    u, h = _user()
    _, ah = _user(admin=True)
    tid = _open(h).json()["id"]
    db.save_deriv_token(u, "tok-123", "CR1")
    db.set_user_bot_enabled(u, True)
    db.admin_grant_subscription(u, "monthly")
    full = client.get(f"/support/tickets/{tid}", headers=ah).json()
    assert full["context"]["account"]["deriv_connected"] is False       # at the time
    now = full["account_now"]
    assert now["deriv_connected"] is True and now["bot_enabled"] is True
    assert now["plan"] == "monthly" and now["is_admin"] is False
    assert "account_now" not in client.get(f"/support/tickets/{tid}", headers=h).json()

