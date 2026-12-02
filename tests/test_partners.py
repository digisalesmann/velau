# Referral partnership programme (partners.py): applications, codes,
# commissions on approved payments, payouts, voids and account deletion.

import os
import uuid

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
import partners
from user_models import create_access_token

client = TestClient(main.app)


def _user(admin=False):
    u = f"ref-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    if admin:
        db.set_admin(u, True)
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    sent = []
    monkeypatch.setattr(partners, "_notify", lambda u, t, b, d: sent.append((u, d["type"])))
    partners.code_limiter._hits.clear()
    return sent


def _apply(h, **kw):
    body = {"full_name": "Ada Obi", "phone": "+234 803 000 0000", "promote": "WhatsApp groups",
            "payout": {"method": "bank", "bank_name": "GTBank", "account_name": "Ada Obi",
                       "account_number": "0123456789"},
            "accept_terms": True, **kw}
    return client.post("/partner/apply", json=body, headers=h)


def _partner():
    u, h = _user()
    _, ah = _user(admin=True)
    assert _apply(h).status_code == 200
    r = client.post(f"/admin/partners/{u}/review", json={"action": "approve"}, headers=ah)
    assert r.status_code == 200, r.text
    return u, h, ah, r.json()["code"]


def _paid_order(username, plan="monthly", amount=15000.0, currency="Bank Transfer (NGN)",
                method="bank", price_usd=10.0):
    pid = f"test_{uuid.uuid4().hex}"
    db.execute("INSERT INTO subscriptions (username, plan, status, payment_id, pay_address, pay_amount, "
               "pay_currency, price_usd, method_type) VALUES (?, ?, 'pending_review', ?, '', ?, ?, ?, ?)",
               (username, plan, pid, amount, currency, price_usd, method))
    return db.fetchone("SELECT id FROM subscriptions WHERE payment_id = ?", (pid,))["id"]


def _approve(ah, sub_id):
    r = client.post("/admin/subscriptions/approve", json={"sub_id": sub_id}, headers=ah)
    assert r.status_code == 200, r.text


def test_apply_and_approve_issues_code(_quiet):
    u, h, ah, code = _partner()
    assert len(code) >= 6 and code.isalnum() and code.isupper()
    me = client.get("/partner/me", headers=h).json()
    assert me["partner"]["status"] == "approved" and me["partner"]["code"] == code
    assert code in me["partner"]["link"] and me["partner"]["payout_details"]["bank_name"] == "GTBank"
    assert (u, "partner_status") in _quiet
    # Can't apply twice.
    assert _apply(h).status_code == 409


def test_application_needs_terms_and_valid_details():
    _, h = _user()
    assert _apply(h, accept_terms=False).status_code == 400
    assert _apply(h, phone="12").status_code == 400
    assert _apply(h, payout={"method": "usdt", "network": "TRC20", "address": "short"}).status_code == 400
    assert client.get("/partner/me", headers=h).json()["partner"] is None


def test_decline_then_reapply():
    u, h = _user()
    _, ah = _user(admin=True)
    _apply(h)
    assert client.post(f"/admin/partners/{u}/review", json={"action": "decline"},
                       headers=ah).status_code == 400          # reason required
    client.post(f"/admin/partners/{u}/review", json={"action": "decline", "note": "Not now"}, headers=ah)
    me = client.get("/partner/me", headers=h).json()["partner"]
    assert me["status"] == "declined" and me["review_note"] == "Not now" and me["code"] is None
    assert _apply(h).status_code == 200
    assert db.get_partner(u)["status"] == "pending"


def test_referral_code_rules():
    pu, ph, ah, code = _partner()
    assert client.post("/referral/apply", json={"code": code}, headers=ph).status_code == 400   # own code
    u, h = _user()
    assert client.post("/referral/apply", json={"code": "NOPE123"}, headers=h).status_code == 404
    r = client.post("/referral/apply", json={"code": code.lower()}, headers=h)
    assert r.status_code == 200 and r.json()["partner_name"] == "Ada"
    assert client.post("/referral/apply", json={"code": code}, headers=h).status_code == 409    # already linked
    assert client.get("/partner/me", headers=h).json()["can_enter_code"] is False
    # Someone who has already paid can't attach a code afterwards.
    u2, h2 = _user()
    _approve(ah, _paid_order(u2))
    assert client.post("/referral/apply", json={"code": code}, headers=h2).status_code == 409


def test_install_link_referrer():
    _, _, _, code = _partner()
    _, h = _user()
    ref = f"utm_source=partner&utm_content={code}"
    assert client.post("/referral/apply", json={"code": ref, "source": "link"}, headers=h).status_code == 200


def test_commission_on_every_paid_approval(_quiet):
    pu, ph, ah, code = _partner()
    u, h = _user()
    client.post("/referral/apply", json={"code": code}, headers=h)

    _approve(ah, _paid_order(u, amount=15000.0))                       # first month, NGN
    _approve(ah, _paid_order(u, amount=15500.0))                       # renewal, NGN
    _approve(ah, _paid_order(u, plan="yearly", amount=100.0, currency="USDT (TRC20)",
                             method="crypto", price_usd=100.0))        # paid in USDT
    me = client.get("/partner/me", headers=ph).json()
    assert me["totals"]["owed"] == {"NGN": 15250.0, "USDT": 50.0}
    assert me["stats"] == {"signups": 1, "subscribed": 1}
    assert me["referrals"][0]["user"].startswith(u[:2]) and "*" in me["referrals"][0]["user"]
    assert [c["commission"] for c in me["commissions"]] == [50.0, 7750.0, 7500.0]
    assert sum(1 for x in _quiet if x == (pu, "partner_commission")) == 3


def test_no_commission_for_free_grants_or_unreferred():
    pu, ph, ah, code = _partner()
    u, h = _user()
    client.post("/referral/apply", json={"code": code}, headers=h)
    client.post("/admin/grant", json={"username": u, "plan": "monthly"}, headers=ah)
    stranger, _ = _user()
    _approve(ah, _paid_order(stranger))
    assert client.get("/partner/me", headers=ph).json()["totals"]["owed"] == {}


def test_suspended_partner_earns_nothing_new():
    pu, ph, ah, code = _partner()
    u, h = _user()
    client.post("/referral/apply", json={"code": code}, headers=h)
    client.post(f"/admin/partners/{pu}/review", json={"action": "suspend", "note": "Review"}, headers=ah)
    _approve(ah, _paid_order(u))
    assert db.partner_totals(pu)["owed"] == {}


def test_payout_void_and_revoke(_quiet):
    pu, ph, ah, code = _partner()
    u, h = _user()
    client.post("/referral/apply", json={"code": code}, headers=h)
    s1, s2, s3 = _paid_order(u), _paid_order(u), _paid_order(u)
    for s in (s1, s2, s3):
        _approve(ah, s)
    detail = client.get(f"/admin/partners/{pu}", headers=ah).json()
    c3 = next(c for c in detail["commissions"] if c["status"] == "owed")
    # Void one, revoke another's subscription, pay the rest.
    assert client.post(f"/admin/partner-commissions/{c3['id']}/void", json={"reason": "Reversed"},
                       headers=ah).status_code == 200
    client.post("/admin/revoke", json={"sub_id": s1}, headers=ah)
    r = client.post(f"/admin/partners/{pu}/payouts", json={"currency": "NGN", "reference": "TRX1"}, headers=ah)
    assert r.status_code == 200 and r.json()["count"] == 1 and r.json()["amount"] == 7500.0
    assert (pu, "partner_payout") in _quiet
    t = db.partner_totals(pu)
    assert t == {"owed": {}, "paid": {"NGN": 7500.0}}
    # Nothing left to pay; paid commissions can't be voided.
    assert client.post(f"/admin/partners/{pu}/payouts", json={"currency": "NGN"}, headers=ah).status_code == 400
    paid = next(c for c in client.get(f"/admin/partners/{pu}", headers=ah).json()["commissions"]
                if c["status"] == "paid")
    assert client.post(f"/admin/partner-commissions/{paid['id']}/void", json={"reason": "x"},
                       headers=ah).status_code == 400


def test_admin_assigns_referral_by_email():
    pu, ph, ah, code = _partner()
    other, oh, _, _ = _partner()
    u, _ = _user()
    assert client.post("/admin/referrals", json={"referred_username": u, "partner_username": pu},
                       headers=ah).status_code == 200
    assert client.post("/admin/referrals", json={"referred_username": u, "partner_username": other},
                       headers=ah).status_code == 409
    assert client.post("/admin/referrals", json={"referred_username": u, "partner_username": other,
                                                 "replace": True}, headers=ah).status_code == 200
    assert db.get_referral(u)["partner_username"] == other and db.get_referral(u)["source"] == "admin"
    assert client.post("/admin/referrals", json={"referred_username": pu, "partner_username": pu},
                       headers=ah).status_code == 400
    _, h = _user()
    assert client.get("/admin/partners", headers=h).status_code == 403


def test_account_deletion_keeps_anonymous_accounting():
    pu, ph, ah, code = _partner()
    u, h = _user()
    client.post("/referral/apply", json={"code": code}, headers=h)
    _approve(ah, _paid_order(u))
    db.delete_user_account(u)
    assert db.get_referral(u) is None
    rows = db.get_partner_commissions(pu)
    assert len(rows) == 1 and rows[0]["referred_username"] == "deleted-user"
    db.delete_user_account(pu)
    assert db.get_partner(pu) is None and db.get_partner_commissions(pu) == []


def test_currency_from_order():
    assert partners.commission_currency({"method_type": "bank", "pay_currency": "Bank Transfer (NGN)"}) == "NGN"
    assert partners.commission_currency({"method_type": "bank", "pay_currency": "Wire (US) (USD)"}) == "USD"
    assert partners.commission_currency({"method_type": "crypto", "pay_currency": "USDT (TRC20)"}) == "USDT"
