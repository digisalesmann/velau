# Users can remove an uploaded photo and go back to the illustrated avatar.

import base64
import os
import uuid

os.environ.pop("DATABASE_URL", None)

from fastapi.testclient import TestClient

import database as db
import main
import storage
from user_models import create_access_token, get_password_hash

client = TestClient(main.app)


def _auth():
    u = f"av-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, get_password_hash("password123"))
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


def test_upload_then_remove(monkeypatch):
    deleted = []
    monkeypatch.setattr(storage, "upload_avatar", lambda u, b, ct="image/jpeg": f"https://x/avatars/{u}.jpg")
    monkeypatch.setattr(storage, "delete_avatar", lambda u: deleted.append(u))
    u, h = _auth()

    r = client.post("/account/avatar", headers=h,
                    json={"image_base64": base64.b64encode(b"img").decode()})
    assert r.status_code == 200, r.text
    url = r.json()["avatar_url"]
    assert url.startswith(f"https://x/avatars/{u}.jpg?v=")
    assert db.get_user(u)["avatar_url"] == url

    r = client.delete("/account/avatar", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"avatar_url": None}
    assert db.get_user(u)["avatar_url"] is None
    assert deleted == [u]


def test_remove_still_unlinks_if_storage_fails(monkeypatch):
    def boom(u):
        raise RuntimeError("storage down")
    monkeypatch.setattr(storage, "delete_avatar", boom)
    u, h = _auth()
    db.update_avatar_url(u, "https://x/old.jpg")
    r = client.delete("/account/avatar", headers=h)
    assert r.status_code == 200
    assert db.get_user(u)["avatar_url"] is None
