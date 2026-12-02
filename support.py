"""
In-app support: conversations between users and the Velau team.

Users (paid or not) open a conversation from Help in the app, optionally with
a screenshot. The app sends its version and device; the server adds a
snapshot of the account from our own records (plan, Deriv connected, bot
on, risk settings, open positions) so the admin rarely has to ask. Admins
answer from the Support tab in Admin. Each side gets a push notification
when the other writes.

Screenshots live in the private storage bucket and are only served through
GET /support/attachments/{message_id} to the ticket's owner or an admin.
"""
import asyncio
import base64
import json
import logging
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

import database as db
import storage
from rate_limit import RateLimiter
from user_models import get_current_user

logger = logging.getLogger("Support")
router = APIRouter()

CATEGORIES = {
    "bot":          "Bot and trades",
    "deriv":        "Deriv account",
    "subscription": "Subscription and payments",
    "app":          "App problem",
    "other":        "Something else",
}
STATUSES = ("open", "awaiting_user", "resolved")
MAX_BODY = 4000
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_NEW_PER_DAY = 5

message_limiter = RateLimiter(max_attempts=20, window_seconds=600)   # 20 messages / 10 min per user


class NewTicketRequest(BaseModel):
    category: str
    subject: str = Field(..., max_length=120)
    message: str = Field(..., max_length=MAX_BODY)
    image_base64: str | None = None
    content_type: str = "image/jpeg"
    app_context: dict | None = None        # app version, platform, device


class MessageRequest(BaseModel):
    message: str = Field("", max_length=MAX_BODY)
    image_base64: str | None = None
    content_type: str = "image/jpeg"


class StatusRequest(BaseModel):
    status: str


def _is_admin(username: str) -> bool:
    return bool(db.is_admin(username))


def _require_admin(user=Depends(get_current_user)):
    if not _is_admin(user.username):
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


async def _upload(image_base64: str | None, content_type: str) -> str | None:
    if not image_base64:
        return None
    try:
        data = base64.b64decode(image_base64, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid image data.")
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5MB.")
    ct = "image/png" if content_type == "image/png" else "image/jpeg"
    try:
        return await asyncio.to_thread(storage.upload_support_attachment,
                                       f"{int(time.time())}_{uuid.uuid4().hex[:12]}", data, ct)
    except Exception as e:
        logger.warning(f"Support screenshot upload failed: {e}")
        raise HTTPException(status_code=502, detail="Screenshot upload failed. Please try again.")


def _clean_context(ctx: dict | None) -> dict:
    """Only short, plain values from the app: it's display info for admins."""
    out = {}
    for k, v in (ctx or {}).items():
        if isinstance(k, str) and len(k) <= 40 and isinstance(v, (str, int, float, bool)) and len(str(v)) <= 120:
            out[k] = v
        if len(out) >= 15:
            break
    return out


def _message_out(m: dict) -> dict:
    return {
        "id":             m["id"],
        "sender":         m["sender"],
        "author":         "Velau Support" if m["sender"] == "admin" else m.get("author"),
        "body":           m["body"],
        "has_attachment": bool(m.get("attachment_path")),
        "created_at":     m.get("created_at"),
    }


def _ticket_for(ticket_id: int, username: str, admin: bool) -> dict:
    t = db.get_support_ticket(ticket_id)
    if not t or (t["username"] != username and not admin):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return t


def _notify_admins(username: str, ticket_id: int, subject: str, body: str, new: bool):
    from core import notifications as notif
    title = f"New support request: {subject}" if new else f"Support reply from {username}"
    try:
        notif.notify_admins(title[:80], body[:140],
                            {"type": "support_admin", "ticket_id": str(ticket_id)})
    except Exception as e:
        logger.warning(f"Support admin push failed: {e}")


def _notify_user(username: str, ticket_id: int, body: str):
    from core import notifications as notif
    try:
        notif.notify_user(username, "Velau Support replied", body[:140],
                          {"type": "support_reply", "ticket_id": str(ticket_id)})
    except Exception as e:
        logger.warning(f"Support user push failed for {username}: {e}")


# ── Users ─────────────────────────────────────────────────────────────────────

@router.get("/support/tickets")
def my_tickets(user=Depends(get_current_user)):
    return {"tickets": db.get_support_tickets(user.username),
            "categories": CATEGORIES}


@router.get("/support/unread")
def my_unread(user=Depends(get_current_user)):
    """For the badge on Help & Support."""
    return {"unread": db.get_support_unread(user.username)}


@router.post("/support/tickets")
async def new_ticket(req: NewTicketRequest, user=Depends(get_current_user)):
    message_limiter.check(user.username.lower())
    if req.category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Choose what your question is about.")
    subject, body = req.subject.strip(), req.message.strip()
    if len(subject) < 3:
        raise HTTPException(status_code=400, detail="Add a short subject.")
    if len(body) < 10:
        raise HTTPException(status_code=400, detail="Tell us a little more (at least 10 characters).")
    if await asyncio.to_thread(db.count_recent_support_tickets, user.username) >= MAX_NEW_PER_DAY:
        raise HTTPException(status_code=429, detail="You've opened several conversations today. "
                                                    "Please reply in an existing one.")
    path = await _upload(req.image_base64, req.content_type)
    try:
        account = await asyncio.to_thread(db.get_user_support_snapshot, user.username)
    except Exception as e:
        logger.warning(f"Support snapshot failed for {user.username}: {e}")
        account = {}
    context = json.dumps({"app": _clean_context(req.app_context), "account": account}, default=str)
    tid = await asyncio.to_thread(db.create_support_ticket, user.username, subject, req.category,
                                  context, body, path)
    await asyncio.to_thread(_notify_admins, user.username, tid, subject, body, True)
    return {"id": tid}


@router.get("/support/tickets/{ticket_id}")
def get_ticket(ticket_id: int, user=Depends(get_current_user)):
    """One conversation. Opening it marks the other side's messages read."""
    admin = _is_admin(user.username)
    t = _ticket_for(ticket_id, user.username, admin)
    own = t["username"] == user.username
    db.mark_support_read(ticket_id, "user" if own else "admin")
    out = {
        "ticket": {k: t.get(k) for k in ("id", "username", "subject", "category", "status",
                                         "created_at", "updated_at")},
        "messages": [_message_out(m) for m in db.get_support_messages(ticket_id)],
    }
    if admin and not own:
        try:
            out["context"] = json.loads(t.get("context_json") or "{}")
        except Exception:
            out["context"] = {}
        # The account as it is right now. The snapshot above is from when the
        # conversation started and can be out of date (a plan approved, Deriv
        # connected or the bot switched on since).
        try:
            out["account_now"] = db.get_user_support_snapshot(t["username"])
        except Exception as e:
            logger.warning(f"Support live account lookup failed for {t['username']}: {e}")
    return out


@router.post("/support/tickets/{ticket_id}/messages")
async def post_message(ticket_id: int, req: MessageRequest, user=Depends(get_current_user)):
    message_limiter.check(user.username.lower())
    admin = await asyncio.to_thread(_is_admin, user.username)
    t = await asyncio.to_thread(_ticket_for, ticket_id, user.username, admin)
    own = t["username"] == user.username
    body = req.message.strip()
    if not body and not req.image_base64:
        raise HTTPException(status_code=400, detail="Write a message or attach a screenshot.")
    path = await _upload(req.image_base64, req.content_type)
    body = body or "(screenshot)"
    sender = "user" if own else "admin"
    mid = await asyncio.to_thread(db.add_support_message, ticket_id, t["username"], sender,
                                  user.username, body, path)
    if sender == "admin":
        await asyncio.to_thread(_notify_user, t["username"], ticket_id, body)
    else:
        await asyncio.to_thread(_notify_admins, user.username, ticket_id, t["subject"], body, False)
    return {"id": mid}


@router.post("/support/tickets/{ticket_id}/status")
def set_status(ticket_id: int, req: StatusRequest, user=Depends(get_current_user)):
    """Users can mark their own conversation resolved; admins can set any
    status."""
    admin = _is_admin(user.username)
    t = _ticket_for(ticket_id, user.username, admin)
    if req.status not in STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status.")
    if not admin and req.status != "resolved":
        raise HTTPException(status_code=403, detail="Send a message to reopen the conversation.")
    db.set_support_status(t["id"], req.status)
    return {"status": req.status}


@router.get("/support/attachments/{message_id}")
async def get_attachment(message_id: int, user=Depends(get_current_user)):
    m = await asyncio.to_thread(db.get_support_message, message_id)
    if not m or not m.get("attachment_path"):
        raise HTTPException(status_code=404, detail="Screenshot not found.")
    if m["username"] != user.username and not await asyncio.to_thread(_is_admin, user.username):
        raise HTTPException(status_code=404, detail="Screenshot not found.")
    try:
        data, ct = await asyncio.to_thread(storage.get_support_attachment_bytes, m["attachment_path"])
    except Exception as e:
        logger.warning(f"Support screenshot fetch failed for message {message_id}: {e}")
        raise HTTPException(status_code=502, detail="Could not load the screenshot.")
    return Response(content=data, media_type=ct, headers={"Cache-Control": "private, max-age=3600"})


# ── Admin ─────────────────────────────────────────────────────────────────────

@router.get("/admin/support/tickets")
def admin_tickets(user=Depends(_require_admin)):
    return {"tickets": db.admin_get_support_tickets(), "counts": db.admin_support_counts(),
            "categories": CATEGORIES}
