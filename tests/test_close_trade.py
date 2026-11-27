# Closing a trade manually from the app: sold on the user's own Deriv
# account, recorded and settled once, even if the bot closes it at the
# same moment.

import os
import uuid

os.environ.pop("DATABASE_URL", None)

import pytest
from fastapi.testclient import TestClient

import database as db
import main
from user_models import create_access_token

client = TestClient(main.app)


class FakeSvc:
    contracts: dict = {}
    sold: list = []

    def __init__(self, *a, **k):
        pass

    async def authenticate(self):
        pass

    async def close(self):
        pass

    async def get_contract(self, cid):
        if str(cid) not in self.contracts:
            raise Exception("ContractNotFound")
        return self.contracts[str(cid)]

    async def sell_contract(self, cid):
        FakeSvc.sold.append(str(cid))
        self.contracts[str(cid)] = {"contract_id": cid, "is_sold": 1, "profit": -3.25,
                                    "sell_price": 7.75}
        return {"sold_for": 7.75}


@pytest.fixture
def env(monkeypatch):
    import brokers.deriv_trading_service as dts
    monkeypatch.setattr(dts, "DerivTradingService", FakeSvc)
    monkeypatch.setattr(main, "_get_user_deriv_context", lambda u: ("tok", "real"))
    settled = []

    async def settle(cid, profit, username, *a, **k):
        settled.append((cid, profit, username))
    monkeypatch.setattr(main.trading_bot, "_settle_contract", settle)
    FakeSvc.contracts, FakeSvc.sold = {}, []
    u = f"ct-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(u, "x")
    return u, {"Authorization": f"Bearer {create_access_token({'sub': u})}"}, settled


def _open(cid, u):
    FakeSvc.contracts[cid] = {"contract_id": int(cid), "is_sold": 0, "is_valid_to_sell": 1,
                              "profit": 1.0}
    db.insert_trend_position(cid, u, "L20x2", 1, 4000.0, 2.0, 3970.0, 5.0, 11.0, 100, 1)


def test_close_bot_position_records_and_settles_once(env):
    u, h, settled = env
    _open("111", u)
    r = client.post("/trade/close", json={"contract_id": "111"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["profit"] == -3.25 and FakeSvc.sold == ["111"]
    pos = db.get_trend_position("111", u)
    assert pos["status"] == "closed" and pos["exit_reason"] == "manual"
    assert settled == [("111", -3.25, u)]
    # Closing again: already closed, nothing sold or settled twice.
    r = client.post("/trade/close", json={"contract_id": "111"}, headers=h)
    assert r.status_code == 409 and len(settled) == 1


def test_bot_already_closed_it_no_double_settlement(env):
    u, h, settled = env
    _open("222", u)
    # The bot closed the position in the DB a moment earlier.
    assert db.close_trend_position("222", u, 5, -1.0, "trailing_stop") is True
    assert db.close_trend_position("222", u, 6, -1.0, "manual") is False
    r = client.post("/trade/close", json={"contract_id": "222"}, headers=h)
    assert r.status_code == 200
    assert settled == []                                   # the bot settled it, not us
    assert db.get_trend_position("222", u)["exit_reason"] == "trailing_stop"


def test_unknown_contract_is_404(env):
    _, h, _ = env
    r = client.post("/trade/close", json={"contract_id": "999"}, headers=h)
    assert r.status_code == 404


def test_non_bot_trade_just_closes(env):
    u, h, settled = env
    FakeSvc.contracts["333"] = {"contract_id": 333, "is_sold": 0, "is_valid_to_sell": 1}
    r = client.post("/trade/close", json={"contract_id": "333"}, headers=h)
    assert r.status_code == 200 and settled == [] and FakeSvc.sold == ["333"]
