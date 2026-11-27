# USD payment rails (ACH, US wire, SWIFT) for bank-transfer payment methods:
# admin validation per rail, editing, and the details shown to the payer.

import os
import uuid

os.environ.pop("DATABASE_URL", None)

from fastapi.testclient import TestClient

import database as db
import main
from user_models import create_access_token

client = TestClient(main.app)


def _admin():
    u = f"adm-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    db.set_admin(u, True)
    return {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


def _user():
    u = f"pay-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    return {"Authorization": f"Bearer {create_access_token({'sub': u})}"}


BASE = {"type": "bank_transfer", "label": "USD", "bank_name": "Chase",
        "bank_account_name": "Build With Victor LLC", "bank_currency": "USD"}


def _create(h, **fields):
    return client.post("/admin/payment_methods/create", json={**BASE, **fields}, headers=h)


def test_ach_requires_routing_and_account_type():
    h = _admin()
    r = _create(h, bank_rail="ach", bank_account_number="123456789", bank_routing_number="12345")
    assert r.status_code == 400 and "9 digits" in r.json()["detail"]
    r = _create(h, bank_rail="ach", bank_account_number="123456789", bank_routing_number="021000021")
    assert r.status_code == 400 and "checking or savings" in r.json()["detail"]
    r = _create(h, bank_rail="ach", bank_account_number="123456789",
                bank_routing_number="021000021", bank_account_type="Checking")
    assert r.status_code == 200, r.text


def test_us_rails_must_be_usd():
    h = _admin()
    r = _create(h, bank_rail="wire", bank_currency="EUR", bank_account_number="1",
                bank_routing_number="021000021", bank_address="a", beneficiary_address="b")
    assert r.status_code == 400 and "USD" in r.json()["detail"]


def test_wire_needs_addresses():
    h = _admin()
    r = _create(h, bank_rail="wire", bank_account_number="1", bank_routing_number="021000021")
    assert r.status_code == 400 and "Bank address" in r.json()["detail"]


def test_swift_validation_and_iban_instead_of_account_number():
    h = _admin()
    common = dict(bank_rail="swift", bank_address="270 Park Ave, New York",
                  beneficiary_address="1 Main St, Lagos")
    assert _create(h, bank_swift="BAD", bank_account_number="1", **common).status_code == 400
    assert _create(h, bank_swift="CHASUS33").status_code == 400  # no addresses
    r = _create(h, bank_swift="chasus33xxx", bank_iban="GB33BUKB20201555555555", **common)
    assert r.status_code == 200, r.text


def test_edit_and_details_at_checkout():
    h, buyer = _admin(), _user()
    mid = _create(h, bank_rail="wire", bank_account_number="000123456789",
                  bank_routing_number="021000021", bank_address="270 Park Ave\nNew York, NY",
                  beneficiary_address="1 Main St, Lagos").json()["id"]
    m = next(x for x in client.get("/admin/payment_methods", headers=h).json()["methods"]
             if x["id"] == mid)
    assert m["bank_rail"] == "wire" and m["bank_address"].startswith("270 Park")

    # Edit: switch the same method to ACH.
    r = client.post("/admin/payment_methods/update", headers=h, json={
        **BASE, "id": mid, "bank_rail": "ach", "bank_account_number": "000123456789",
        "bank_routing_number": "021000021", "bank_account_type": "savings"})
    assert r.status_code == 200, r.text
    m = next(x for x in client.get("/admin/payment_methods", headers=h).json()["methods"]
             if x["id"] == mid)
    assert m["bank_rail"] == "ach" and m["bank_account_type"] == "savings"

    r = client.post("/subscription/create", headers=buyer,
                    json={"plan": "monthly", "payment_method_id": mid})
    assert r.status_code == 200, r.text
    sub = db.get_subscription_by_payment(r.json()["payment_id"])
    assert sub["pay_currency"] == "ACH Transfer (USD)"
    lines = sub["pay_address"].splitlines()
    assert "Account Type: Savings" in lines
    assert "ACH Routing Number: 021000021" in lines
    assert not any(l.startswith("Bank Address") for l in lines)  # not for ACH


def test_wire_details_are_one_line_per_field():
    m = {"bank_rail": "wire", "bank_name": "Chase", "bank_account_name": "BWV LLC",
         "bank_address": "270 Park Ave\nNew York, NY", "beneficiary_address": "1 Main St",
         "bank_account_number": "1", "bank_routing_number": "021000021"}
    lines = main._bank_payment_lines(m).splitlines()
    assert "Bank Address: 270 Park Ave, New York, NY" in lines
    assert "Beneficiary: BWV LLC" in lines
    assert "Wire Routing Number (ABA): 021000021" in lines


def test_existing_local_methods_unchanged():
    m = {"bank_rail": None, "bank_name": "Access", "bank_account_name": "V",
         "bank_account_number": "0123", "bank_currency": "NGN"}
    assert main._bank_payment_lines(m).splitlines() == [
        "Bank: Access", "Account Name: V", "Account Number: 0123"]
