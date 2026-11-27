# Sliding sessions: authenticated requests with a token older than
# TOKEN_RENEW_AFTER get a fresh token back in X-Refreshed-Token, and bad or
# expired tokens return 401 with X-Session-Invalid so the app signs out cleanly.

import os
import uuid
from datetime import datetime, timedelta

os.environ.pop("DATABASE_URL", None)

from fastapi.testclient import TestClient
from jose import jwt

import database as db
import main
from user_models import ALGORITHM, SECRET_KEY, create_access_token

client = TestClient(main.app)


def _user():
    u = f"sess-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    return u


def _token(u, issued_ago, expires_in, with_iat=True):
    now = datetime.utcnow()
    claims = {"sub": u, "exp": now + expires_in}
    if with_iat:
        claims["iat"] = now - issued_ago
    return jwt.encode(claims, SECRET_KEY, algorithm=ALGORITHM)


def _session(token):
    return client.get("/session", headers={"Authorization": f"Bearer {token}"})


def test_fresh_token_is_not_renewed():
    u = _user()
    r = _session(create_access_token({"sub": u}))
    assert r.status_code == 200
    assert "x-refreshed-token" not in r.headers


def test_old_token_is_renewed_for_30_days():
    u = _user()
    r = _session(_token(u, timedelta(days=6), timedelta(days=1)))
    assert r.status_code == 200
    new = r.headers["x-refreshed-token"]
    claims = jwt.decode(new, SECRET_KEY, algorithms=[ALGORITHM])
    assert claims["sub"] == u
    left = datetime.utcfromtimestamp(claims["exp"]) - datetime.utcnow()
    assert timedelta(days=29) < left <= timedelta(days=30)
    # The renewed token works.
    assert _session(new).status_code == 200


def test_legacy_token_without_iat_is_renewed():
    u = _user()
    r = _session(_token(u, timedelta(0), timedelta(days=3), with_iat=False))
    assert r.status_code == 200
    assert "x-refreshed-token" in r.headers


def test_expired_token_is_flagged_as_invalid_session():
    u = _user()
    r = _session(_token(u, timedelta(days=31), timedelta(seconds=-1)))
    assert r.status_code == 401
    assert r.headers.get("x-session-invalid") == "1"
    assert "x-refreshed-token" not in r.headers


def test_wrong_password_is_not_a_session_error():
    u = f"pw-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/login", json={"username": u, "password": "wrong-password"})
    assert r.status_code == 401
    assert "x-session-invalid" not in r.headers
