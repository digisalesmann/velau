# Password reset and change must also update Firebase, which is what the app
# signs in with (login_screen.dart). Before this, the new password only
# reached our database and never worked.

import hashlib
import os
import uuid
from datetime import datetime, timedelta

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
import user_models
from user_models import create_access_token, get_password_hash, verify_password

client = TestClient(main.app)


@pytest.fixture
def fb(monkeypatch):
    calls = []
    monkeypatch.setattr(user_models, "set_firebase_password",
                        lambda email, pw, email_verified=False: calls.append((email, pw, email_verified)))
    monkeypatch.setattr(user_models, "firebase_password_ok", lambda email, pw: False)
    user_models.reset_password_limiter._hits.clear()
    user_models.change_password_limiter._hits.clear()
    return calls


def _user(pw="oldpassword1"):
    u = f"pw-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, get_password_hash(pw))
    return u


def _code(u, code="123456"):
    db.create_password_reset(u, hashlib.sha256(code.encode()).hexdigest(),
                             datetime.utcnow() + timedelta(minutes=15))
    return code


def test_reset_updates_firebase_and_database(fb):
    u = _user()
    r = client.post("/auth/reset-password", json={"username": u, "code": _code(u), "new_password": "newpassword9"})
    assert r.status_code == 200, r.text
    assert fb == [(u, "newpassword9", True)]
    assert verify_password("newpassword9", db.get_user(u)["hashed_password"])


def test_reset_changes_nothing_if_firebase_fails(monkeypatch):
    user_models.reset_password_limiter._hits.clear()
    def boom(*a, **k):
        raise RuntimeError("firebase down")
    monkeypatch.setattr(user_models, "set_firebase_password", boom)
    u = _user()
    code = _code(u)
    r = client.post("/auth/reset-password", json={"username": u, "code": code, "new_password": "newpassword9"})
    assert r.status_code == 503
    assert verify_password("oldpassword1", db.get_user(u)["hashed_password"])
    # The code still works once Firebase is back.
    monkeypatch.setattr(user_models, "set_firebase_password", lambda *a, **k: None)
    assert client.post("/auth/reset-password", json={"username": u, "code": code,
                                                     "new_password": "newpassword9"}).status_code == 200


def test_bad_code_never_touches_firebase(fb):
    u = _user()
    _code(u)
    r = client.post("/auth/reset-password", json={"username": u, "code": "000000", "new_password": "newpassword9"})
    assert r.status_code == 400 and fb == []


def test_change_password_updates_firebase(fb):
    u = _user()
    h = {"Authorization": f"Bearer {create_access_token({'sub': u})}"}
    r = client.post("/auth/change-password", json={"current_password": "oldpassword1",
                                                   "new_password": "brandnew77"}, headers=h)
    assert r.status_code == 200, r.text
    assert fb == [(u, "brandnew77", False)]
    assert client.post("/auth/change-password", json={"current_password": "wrong",
                                                      "new_password": "another88"}, headers=h).status_code == 401
    assert len(fb) == 1


def test_change_password_accepts_the_firebase_password(fb, monkeypatch):
    # Accounts made by Firebase sign-in store a random hash here; the password
    # the user knows is their Firebase one.
    u = _user(pw="random-hash-nobody-knows")
    monkeypatch.setattr(user_models, "firebase_password_ok",
                        lambda email, pw: email == u and pw == "firebasepw1")
    h = {"Authorization": f"Bearer {create_access_token({'sub': u})}"}
    assert client.post("/auth/change-password", json={"current_password": "nope",
                                                      "new_password": "brandnew77"}, headers=h).status_code == 401
    r = client.post("/auth/change-password", json={"current_password": "firebasepw1",
                                                   "new_password": "brandnew77"}, headers=h)
    assert r.status_code == 200, r.text
    assert fb == [(u, "brandnew77", False)]
    assert verify_password("brandnew77", db.get_user(u)["hashed_password"])


def test_firebase_password_ok_matches_email(monkeypatch):
    class R:
        def __init__(self, ok, body): self.ok, self._b = ok, body
        def json(self): return self._b
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: R(True, {"email": "A@x.com"}))
    assert user_models.firebase_password_ok("a@x.com", "pw")
    monkeypatch.setattr(requests, "post", lambda *a, **k: R(True, {"email": "other@x.com"}))
    assert not user_models.firebase_password_ok("a@x.com", "pw")
    monkeypatch.setattr(requests, "post", lambda *a, **k: R(False, {"error": {"message": "INVALID_LOGIN_CREDENTIALS"}}))
    assert not user_models.firebase_password_ok("a@x.com", "pw")


def test_firebase_account_created_when_missing(monkeypatch):
    from firebase_admin import auth as fb_auth
    made = []
    monkeypatch.setattr(user_models, "_get_firebase_app", lambda: None)
    def missing(email):
        raise fb_auth.UserNotFoundError("no user")
    monkeypatch.setattr(fb_auth, "get_user_by_email", missing)
    monkeypatch.setattr(fb_auth, "create_user", lambda **kw: made.append(kw))
    user_models.set_firebase_password("x@example.com", "pw123456", email_verified=True)
    assert made == [{"email": "x@example.com", "password": "pw123456", "email_verified": True}]
