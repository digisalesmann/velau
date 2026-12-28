# The public track record and the per-user P&L rollup: every signal counted,
# hand-closed trades left out, results per signal as % at 1% risk.

import os

os.environ.pop("DATABASE_URL", None)

from fastapi.testclient import TestClient

import main
import track_record as tr

DAY = 86400
T0 = tr.LIVE_FROM_EPOCH + 3600


def pos(sleeve, bar, risk, pnl, closed, reason="trailing_stop"):
    return {"sleeve": sleeve, "entry_bar_epoch": bar, "risk": risk, "pnl": pnl,
            "status": "closed", "closed_at": closed, "exit_reason": reason}


def test_signal_result_is_pnl_over_risk_across_accounts():
    rows = [
        # one long signal on two accounts, different sizes: +2R and -1R sleeves
        pos("L20x2", T0, 10, 20, T0 + DAY), pos("L55x3", T0, 10, -10, T0 + DAY),
        pos("L20x2", T0, 30, 60, T0 + DAY), pos("L55x3", T0, 30, -30, T0 + DAY),
        # a losing short signal
        pos("S20x2", T0 + 5 * DAY, 10, -10, T0 + 6 * DAY),
    ]
    live = tr.build(rows, [])["live"]
    assert live["signals"] == 2 and live["wins"] == 1
    results = {s["side"]: s["result_pct"] for s in live["recent"]}
    assert results == {"long": 0.5, "short": -1.0}       # (80-40)/80 R = 0.5R -> +0.5%
    assert live["avg_win_pct"] == 0.5 and live["avg_loss_pct"] == -1.0
    assert live["total_pct"] == round((1.005 * 0.99 - 1) * 100, 1)
    assert live["worst_drop_pct"] == -1.0               # the -1% signal after the high


def test_user_closed_positions_are_left_out_and_losers_kept():
    rows = [
        pos("L20x2", T0, 10, 15, T0 + DAY, reason="manual"),
        pos("L20x2", T0 + DAY, 10, 5, T0 + 2 * DAY, reason="deriv_manual"),
        pos("L20x3", T0 + 2 * DAY, 10, -10, T0 + 3 * DAY, reason="deriv_stop"),
    ]
    live = tr.build(rows, [{"sleeve": "L20x2", "entry_bar_epoch": T0 + 9 * DAY}])["live"]
    assert live["signals"] == 1 and live["wins"] == 0
    assert live["recent"][0]["result_pct"] == -1.0
    assert live["open_signals"] == 1
    assert all(r <= 0 for r in live["monthly"].values())


def test_backtest_shows_losing_years():
    bt = tr.build([], [])["backtest"]
    assert bt["losing_years"] == sum(v < 0 for v in bt["yearly"].values()) > 0
    assert bt["worst_drop_pct"] < 0 and bt["per_year_pct"] > 0


def test_public_page_and_json(monkeypatch):
    data = tr.build([pos("S55x3", T0, 10, -10, T0 + DAY)], [])
    monkeypatch.setattr(tr, "get", lambda: data)
    c = TestClient(main.app)
    page = c.get("/track-record")
    assert page.status_code == 200
    assert "simulated" in page.text and "-1.00%" in page.text and "Years that lost money" in page.text
    assert c.get("/track-record.json").json()["live"]["signals"] == 1


def test_daily_rollup_covers_every_trade_not_just_the_list():
    trades = [{"pnl": 5 if i % 3 else -2, "sell_time": T0 + i * 3600, "strategy": "trend"}
              for i in range(main.HISTORY_LIST_LIMIT + 50)]
    out = main._history_payload(trades)
    assert len(out["history"]) == main.HISTORY_LIST_LIMIT
    days = out["daily"]
    assert sum(d["n"] for d in days) == len(trades)
    net = sum(d["gross_win"] + d["gross_loss"] for d in days)
    assert round(net, 2) == out["summary"]["total_pnl"]
