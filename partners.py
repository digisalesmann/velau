"""
Velau Referral Partnership Programme.

A user applies from the app and accepts the partnership terms (the in-app
version of the signed letter). An admin approves the application, which
issues the partner a referral code. New users are linked to a partner by
entering the code, through the partner's Play Store install link (the app
reads the install referrer and submits it), or by an admin (for referrals
sent in by email, as in the letter's manual phase).

Commission: every paid subscription a linked user has approved earns the
partner PARTNER_RATE of the amount actually paid, in the currency it was paid
in. Monthly and yearly renewals each earn again; a lifetime plan is a single
payment, so it earns once. Free grants earn nothing. Commissions are owed as
soon as the payment is approved; the admin pays partners manually and marks
them paid here. A revoked subscription voids its commission if not yet paid.

A user can only be linked before their first payment, and never to their
own code.
"""
import asyncio
import json
import logging
import re
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import database as db
from rate_limit import RateLimiter
from user_models import get_current_user

logger = logging.getLogger("Partners")
router = APIRouter()

PARTNER_RATE = 0.5
TERMS_VERSION = "2026-12-02"
APP_ID = "com.velau.mobile"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O or 1/I
PAYOUT_METHODS = ("bank", "usdt")

code_limiter = RateLimiter(max_attempts=10, window_seconds=3600)   # code guesses per user


# ── Requests ──────────────────────────────────────────────────────────────────

class PayoutDetails(BaseModel):
    method: str
    bank_name: str = Field("", max_length=80)
    account_name: str = Field("", max_length=120)
    account_number: str = Field("", max_length=40)
    network: str = Field("", max_length=20)
    address: str = Field("", max_length=120)


class ApplyRequest(BaseModel):
    full_name: str = Field(..., max_length=120)
    phone: str = Field(..., max_length=30)
    promote: str = Field("", max_length=500)       # how they plan to share Velau
    payout: PayoutDetails | None = None
    accept_terms: bool = False


class CodeRequest(BaseModel):
    code: str = Field(..., max_length=40)
    source: str = "code"                           # 'code' typed in, or 'link' (install referrer)


class ReviewRequest(BaseModel):
    action: str                                    # approve | decline | suspend | reactivate
    note: str = Field("", max_length=300)


class PayoutRequest(BaseModel):
    currency: str
    reference: str = Field("", max_length=120)


class VoidRequest(BaseModel):
    reason: str = Field(..., max_length=200)


class AssignRequest(BaseModel):
    referred_username: str
    partner_username: str | None = None            # None removes the link
    replace: bool = False


# ── Helpers ───────────────────────────────────────────────────────────────────

def _require_admin(user=Depends(get_current_user)):
    if not db.is_admin(user.username):
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


def commission_currency(sub: dict) -> str:
    """The currency the client actually paid in, from the stored order."""
    label = (sub.get("pay_currency") or "").strip()
    if sub.get("method_type") == "crypto":
        return (label.split(" ")[0] or "USD").upper()
    m = re.findall(r"\(([A-Z]{3})\)", label)
    return m[-1] if m else "USD"


def _new_code(full_name: str) -> str:
    letters = re.sub(r"[^A-Z]", "", (full_name.split(" ")[0] if full_name else "").upper())[:4] or "VEL"
    for _ in range(50):
        code = letters + "".join(secrets.choice(CODE_ALPHABET) for _ in range(3))
        if not db.get_partner_by_code(code):
            return code
    return "VEL" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))


def share_link(code: str) -> str:
    return (f"https://play.google.com/store/apps/details?id={APP_ID}"
            f"&referrer=utm_source%3Dpartner%26utm_content%3D{code}")


def code_from_referrer(text: str) -> str:
    """Pull the partner code out of an install referrer string."""
    m = re.search(r"utm_content=([A-Za-z0-9]{4,12})", text or "")
    return m.group(1).upper() if m else (text or "").strip().upper()


def _mask_email(e: str) -> str:
    if "@" not in (e or ""):
        return "Velau user"
    name, domain = e.split("@", 1)
    return f"{name[:2]}{'*' * max(2, min(6, len(name) - 2))}@{domain}"


def _clean_payout(p: PayoutDetails | None) -> tuple[str | None, str | None]:
    if p is None:
        return None, None
    if p.method not in PAYOUT_METHODS:
        raise HTTPException(status_code=400, detail="Choose bank transfer or USDT.")
    if p.method == "bank":
        d = {"bank_name": p.bank_name.strip(), "account_name": p.account_name.strip(),
             "account_number": p.account_number.strip()}
        if not all(d.values()):
            raise HTTPException(status_code=400, detail="Add your bank, account name and account number.")
    else:
        d = {"network": p.network.strip().upper(), "address": p.address.strip()}
        if d["network"] not in ("TRC20", "BEP20", "ERC20") or len(d["address"]) < 20:
            raise HTTPException(status_code=400, detail="Add a valid USDT network and wallet address.")
    return p.method, json.dumps(d)


def _notify(username: str, title: str, body: str, data: dict):
    from core import notifications as notif
    try:
        notif.notify_user(username, title, body, data)
    except Exception as e:
        logger.warning(f"Partner push failed for {username}: {e}")


def fmt_money(amount: float, currency: str) -> str:
    sym = {"NGN": "₦", "USD": "$", "USDT": "$", "USDC": "$", "GBP": "£", "EUR": "€"}.get(currency)
    return f"{sym}{amount:,.2f}" if sym else f"{amount:,.2f} {currency}"


def on_subscription_approved(sub_id: int):
    """Called after an admin approves a payment. Never raises."""
    try:
        sub = db.get_subscription_by_id(sub_id)
        if not sub:
            return
        row = db.record_partner_commission(sub, commission_currency(sub))
        if row:
            logger.info(f"Partner commission {row['id']}: {row['partner_username']} earns "
                        f"{row['commission']} {row['currency']} on subscription {sub_id}")
            _notify(row["partner_username"], "You earned a commission",
                    f"{fmt_money(row['commission'], row['currency'])} from a referral's "
                    f"{row['plan']} subscription.", {"type": "partner_commission"})
    except Exception as e:
        logger.error(f"Partner commission failed for subscription {sub_id}: {e}")


def on_subscription_revoked(sub_id: int):
    try:
        db.void_commission_for_subscription(sub_id, "Subscription revoked")
    except Exception as e:
        logger.error(f"Voiding commission for subscription {sub_id} failed: {e}")


def _partner_out(p: dict, admin: bool = False) -> dict:
    out = {k: p.get(k) for k in ("status", "code", "full_name", "phone", "promote", "rate",
                                 "applied_at", "reviewed_at", "terms_version", "payout_method")}
    out["review_note"] = p.get("review_note") if p.get("status") in ("declined", "suspended") or admin else None
    try:
        out["payout_details"] = json.loads(p.get("payout_details") or "null")
    except Exception:
        out["payout_details"] = None
    if p.get("code"):
        out["link"] = share_link(p["code"])
    if admin:
        out["username"] = p["username"]
    return out


def _referrals_out(rows: list[dict], admin: bool) -> list[dict]:
    return [{"user": r["referred_username"] if admin else _mask_email(r["referred_username"]),
             "joined": r["created_at"], "source": r["source"], "plan": r["plan"],
             "subscribed": r["subscribed"], "ever_paid": r["ever_paid"]} for r in rows]


def _commissions_out(rows: list[dict], admin: bool) -> list[dict]:
    keys = ("id", "plan", "amount_paid", "currency", "rate", "commission", "status",
            "created_at", "void_reason", "payout_id")
    return [{**{k: r.get(k) for k in keys},
             "user": r["referred_username"] if admin else _mask_email(r["referred_username"])}
            for r in rows]


# ── Users ─────────────────────────────────────────────────────────────────────

@router.get("/partner/me")
def partner_me(user=Depends(get_current_user)):
    p = db.get_partner(user.username)
    out = {
        "rate": PARTNER_RATE,
        "terms_version": TERMS_VERSION,
        "partner": _partner_out(p) if p else None,
        # Whether this user can still enter someone else's code.
        "can_enter_code": (not db.get_referral(user.username)
                           and not db.has_paid_subscription(user.username)),
    }
    if p and p["status"] in ("approved", "suspended"):
        refs = db.get_partner_referrals(user.username)
        out["referrals"] = _referrals_out(refs, admin=False)
        out["commissions"] = _commissions_out(db.get_partner_commissions(user.username, 100), admin=False)
        out["payouts"] = [{k: r.get(k) for k in ("id", "currency", "amount", "commission_count",
                                                 "reference", "created_at")}
                          for r in db.get_partner_payouts(user.username)]
        out["totals"] = db.partner_totals(user.username)
        out["stats"] = {"signups": len(refs), "subscribed": sum(1 for r in refs if r["subscribed"])}
    return out


@router.post("/partner/apply")
async def partner_apply(req: ApplyRequest, user=Depends(get_current_user)):
    if not req.accept_terms:
        raise HTTPException(status_code=400, detail="Please accept the partnership terms.")
    name, phone = req.full_name.strip(), req.phone.strip()
    if len(name) < 3:
        raise HTTPException(status_code=400, detail="Enter your full name.")
    if len(re.sub(r"\D", "", phone)) < 7:
        raise HTTPException(status_code=400, detail="Enter a valid phone number.")
    existing = await asyncio.to_thread(db.get_partner, user.username)
    if existing and existing["status"] != "declined":
        raise HTTPException(status_code=409, detail={
            "pending": "Your application is already under review.",
            "approved": "You're already a Velau partner.",
            "suspended": "Your partnership is paused. Contact support.",
        }.get(existing["status"], "You've already applied."))
    method, details = _clean_payout(req.payout)
    await asyncio.to_thread(db.upsert_partner_application, user.username, name, phone,
                            req.promote.strip() or None, method, details, TERMS_VERSION)
    from core import notifications as notif
    try:
        notif.notify_admins("New partner application", f"{name} ({user.username}) wants to become a partner.",
                            {"type": "partner_application"})
    except Exception as e:
        logger.warning(f"Partner application admin push failed: {e}")
    return {"status": "pending"}


@router.post("/partner/payout-details")
def partner_payout_details(req: PayoutDetails, user=Depends(get_current_user)):
    if not db.get_partner(user.username):
        raise HTTPException(status_code=404, detail="Apply to become a partner first.")
    method, details = _clean_payout(req)
    db.set_partner_payout_details(user.username, method, details)
    return {"ok": True}


@router.post("/referral/apply")
def referral_apply(req: CodeRequest, user=Depends(get_current_user)):
    """Link this account to the partner whose code it is."""
    code_limiter.check(user.username.lower())
    code = code_from_referrer(req.code) if req.source == "link" else req.code.strip().upper()
    p = db.get_partner_by_code(code)
    if not p or p["status"] != "approved":
        raise HTTPException(status_code=404, detail="That referral code isn't valid.")
    if p["username"] == user.username:
        raise HTTPException(status_code=400, detail="You can't use your own referral code.")
    if db.get_referral(user.username):
        raise HTTPException(status_code=409, detail="A referral code is already on your account.")
    if db.has_paid_subscription(user.username):
        raise HTTPException(status_code=409, detail="Referral codes can only be added before your first payment.")
    db.set_referral(user.username, p["username"], "link" if req.source == "link" else "code")
    first = (p.get("full_name") or "").split(" ")[0]
    return {"ok": True, "partner_name": first}


# ── Admin ─────────────────────────────────────────────────────────────────────

@router.get("/admin/partners")
def admin_partners(user=Depends(_require_admin)):
    rows = db.admin_list_partners()
    return {"partners": rows,
            "counts": {"pending": sum(1 for r in rows if r["status"] == "pending"),
                       "owing": sum(1 for r in rows if r["owed"])}}


@router.get("/admin/partners/{username}")
def admin_partner(username: str, user=Depends(_require_admin)):
    p = db.get_partner(username)
    if not p:
        raise HTTPException(status_code=404, detail="Partner not found.")
    return {"partner": _partner_out(p, admin=True),
            "referrals": _referrals_out(db.get_partner_referrals(username), admin=True),
            "commissions": _commissions_out(db.get_partner_commissions(username), admin=True),
            "payouts": db.get_partner_payouts(username),
            "totals": db.partner_totals(username)}


@router.post("/admin/partners/{username}/review")
def admin_review_partner(username: str, req: ReviewRequest, user=Depends(_require_admin)):
    p = db.get_partner(username)
    if not p:
        raise HTTPException(status_code=404, detail="Partner not found.")
    allowed = {"approve": ("pending", "declined"), "decline": ("pending",),
               "suspend": ("approved",), "reactivate": ("suspended",)}
    if req.action not in allowed:
        raise HTTPException(status_code=400, detail="Unknown action.")
    if p["status"] not in allowed[req.action]:
        raise HTTPException(status_code=400, detail=f"Can't {req.action} a {p['status']} partner.")
    note = req.note.strip() or None
    if req.action == "decline" and not note:
        raise HTTPException(status_code=400, detail="Add a reason for declining.")
    status = {"approve": "approved", "decline": "declined",
              "suspend": "suspended", "reactivate": "approved"}[req.action]
    code = _new_code(p["full_name"]) if req.action == "approve" and not p.get("code") else None
    db.review_partner(username, status, user.username, note, code)
    logger.info(f"Admin {user.username}: partner {username} {req.action}")
    if req.action == "approve":
        _notify(username, "You're a Velau partner", "Your application was approved. "
                "Open Partner programme in Account to get your referral code.", {"type": "partner_status"})
    elif req.action == "decline":
        _notify(username, "Partner application", note, {"type": "partner_status"})
    return {"status": status, "code": db.get_partner(username).get("code")}


@router.post("/admin/partners/{username}/payouts")
def admin_partner_payout(username: str, req: PayoutRequest, user=Depends(_require_admin)):
    r = db.record_partner_payout(username, req.currency.strip().upper(),
                                 req.reference.strip() or None, user.username)
    if not r:
        raise HTTPException(status_code=400, detail="Nothing is owed in that currency.")
    logger.info(f"Admin {user.username} paid partner {username} {r['amount']} {r['currency']}")
    _notify(username, "Commission paid", f"We've sent you {fmt_money(r['amount'], r['currency'])}.",
            {"type": "partner_payout"})
    return r


@router.post("/admin/partner-commissions/{commission_id}/void")
def admin_void_commission(commission_id: int, req: VoidRequest, user=Depends(_require_admin)):
    if not req.reason.strip():
        raise HTTPException(status_code=400, detail="Add a reason.")
    if not db.void_partner_commission(commission_id, req.reason.strip()):
        raise HTTPException(status_code=400, detail="Only unpaid commissions can be voided.")
    logger.info(f"Admin {user.username} voided commission {commission_id}: {req.reason}")
    return {"ok": True}


@router.post("/admin/referrals")
def admin_assign_referral(req: AssignRequest, user=Depends(_require_admin)):
    """Link (or unlink) a user to a partner by hand, e.g. for emails a partner
    sent in before the user signed up."""
    referred = req.referred_username.strip()
    if not db.get_user(referred) and db.get_user(referred.lower()):
        referred = referred.lower()
    if not db.get_user(referred):
        raise HTTPException(status_code=404, detail="No Velau account with that email.")
    if req.partner_username is None:
        db.remove_referral(referred)
        return {"ok": True}
    p = db.get_partner(req.partner_username)
    if not p or p["status"] != "approved":
        raise HTTPException(status_code=400, detail="That partner isn't active.")
    if p["username"] == referred:
        raise HTTPException(status_code=400, detail="A partner can't refer themselves.")
    if not db.set_referral(referred, p["username"], "admin", user.username, replace=req.replace):
        cur = db.get_referral(referred)
        raise HTTPException(status_code=409, detail=f"Already linked to {cur['partner_username']}. "
                                                    "Turn on replace to move them.")
    logger.info(f"Admin {user.username} linked {referred} to partner {p['username']}")
    return {"ok": True}
