# /signals per-user view: one row per trend bar, executed per account.

import os
from datetime import datetime, timezone

os.environ.pop("DATABASE_URL", None)

import main

BAR = int(datetime(2026, 10, 22, 0, 0, tzinfo=timezone.utc).timestamp())


def _row(i, typ, hh, mm, executed=None, features=None):
    return {"id": i, "type": typ, "timestamp": datetime(2026, 10, 22, hh, mm), "executed": executed,
            "features_json": features, "reason": "r"}


ROWS = [  # newest first, as the DB returns them (the real rows of 2026-10-22)
    _row(6566, "SELL", 6, 35), _row(6565, "SELL", 6, 32), _row(6564, "SELL", 4, 0),
    _row(6563, "NEUTRAL", 0, 4),
]


def test_duplicates_collapse_and_executed_is_per_user():
    mine = main._signals_for_user(ROWS, {BAR: [{"sleeve": "S20x2"}, {"sleeve": "S20x3"}]}, 30)
    assert [r["id"] for r in mine] == [6566, 6563]
    assert mine[0]["executed"] is True and mine[0]["trades_opened"] == 2
    other = main._signals_for_user(ROWS, {}, 30)
    assert other[0]["executed"] is False and other[0]["trades_opened"] == 0


def test_bar_from_features_json_wins():
    r = _row(1, "BUY", 9, 0, features='{"bar_epoch": %d}' % BAR)
    assert main._signal_bar(r) == BAR


def test_legacy_confluence_signals_untouched():
    old = {"id": 5, "type": "BUY", "timestamp": datetime(2026, 8, 1, 12, 0), "executed": True,
           "features_json": None, "reason": "[4/4] x"}
    assert main._signals_for_user([old, dict(old, id=4)], {}, 30) == [old, dict(old, id=4)]


# ── Why a signal didn't execute (skip_reason) ─────────────────────────────────

H = 4 * 3600
NOV25_12 = int(datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc).timestamp())


def _sell(bar, i=1):
    return {"id": i, "type": "SELL", "timestamp": datetime.fromtimestamp(bar + H + 150, timezone.utc)
            .replace(tzinfo=None), "executed": None, "features_json": '{"bar_epoch": %d}' % bar,
            "reason": "r"}


def _pos(sleeve, entry_bar, opened, closed=None):
    return {"sleeve": sleeve, "entry_bar_epoch": entry_bar, "opened_at": opened, "closed_at": closed}


def _reason(row, by_bar, skips=None, joined=None):
    return main._signals_for_user([row], by_bar, 30, skips or {}, joined)[0].get("skip_reason")


def test_recorded_reason_wins():
    assert _reason(_sell(NOV25_12), {}, {NOV25_12: {"reason": "no_balance"}}) == "no_balance"


def test_stopped_out_in_the_same_bar_nov25():
    # Real case: sold from the 08:00 bar, stopped at 12:19, so the 12:00 bar's
    # SELL (evaluated at 16:02) was skipped.
    prev = NOV25_12 - H
    by_bar = {prev: [_pos(s, prev, prev + H + 150, NOV25_12 + 19 * 60)
                     for s in ("S20x2", "S20x3", "S55x2", "S55x3")]}
    assert _reason(_sell(NOV25_12), by_bar) == "stopped_this_bar"


def test_still_holding_from_an_earlier_bar():
    prev = NOV25_12 - 3 * H
    by_bar = {prev: [_pos("S20x2", prev, prev + H + 100)]}
    assert _reason(_sell(NOV25_12), by_bar) == "in_trade"
    # Partly stopped, one sleeve still open: still in the trade.
    by_bar = {prev: [_pos("S20x2", prev, prev + H + 100, NOV25_12 + 600),
                     _pos("S55x2", prev, prev + H + 100)]}
    assert _reason(_sell(NOV25_12), by_bar) == "in_trade"


def test_opposite_side_position_is_not_in_trade():
    prev = NOV25_12 - 3 * H
    by_bar = {prev: [_pos("L20x2", prev, prev + H + 100)]}
    assert _reason(_sell(NOV25_12), by_bar) is None


def test_long_closed_position_is_not_a_reason():
    prev = NOV25_12 - 10 * H
    by_bar = {prev: [_pos("S20x2", prev, prev + H, prev + 3 * H)]}
    assert _reason(_sell(NOV25_12), by_bar) is None


def test_signal_before_the_account_existed():
    assert _reason(_sell(NOV25_12), {}, joined=NOV25_12 + 5 * H) == "before_join"
    assert _reason(_sell(NOV25_12), {}, joined=NOV25_12 - 5 * H) is None


def test_executed_signal_has_no_skip_reason():
    r = main._signals_for_user([_sell(NOV25_12)], {NOV25_12: [_pos("S20x2", NOV25_12, NOV25_12 + H)]},
                               30, {NOV25_12: {"reason": "in_trade"}})[0]
    assert r["executed"] is True and "skip_reason" not in r


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name} passed.")
