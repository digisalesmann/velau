# Numbers behind trend signals for the app's detail screen: the levels a bar
# was judged against, regime averages, ATR, stops, and the live snapshot.

import os

os.environ.pop("DATABASE_URL", None)

import json

import numpy as np
import pandas as pd

import main
from core import trend_strategy as ts

H4, D1 = ts.GRAN_4H, ts.GRAN_1D
START = 1_760_000_000 - 1_760_000_000 % D1


def _h4(n=120, drift=1.0):
    closes = 2000 + np.arange(n) * drift
    return pd.DataFrame({
        "epoch": START + np.arange(n) * H4,
        "open": closes - 0.5, "high": closes + 2.0, "low": closes - 2.0, "close": closes,
    })


def _daily(n=260, drift=1.0):
    closes = 1800 + np.arange(n) * drift
    epochs = START - (n - np.arange(n)) * D1   # all before the 4H data
    return pd.DataFrame({"epoch": epochs, "open": closes, "high": closes,
                         "low": closes, "close": closes})


def test_describe_bar_levels_exclude_the_bar_itself():
    h4, daily = _h4(), _daily()
    bar = int(h4["epoch"].iloc[100])
    d = ts.describe_bar(h4, daily, bar)
    close = float(h4["close"].iloc[100])
    assert d["close"] == round(close, 2)
    # Highest high of the 20 bars before bar 100 = bar 99's high.
    assert d["levels"]["high20"] == round(float(h4["high"].iloc[99]), 2)
    assert d["levels"]["low55"] == round(float(h4["low"].iloc[45]), 2)
    assert d["regime"] == 1 and d["sma50"] > d["sma200"]
    # Long stops sit below the close, capped at 0.75% of price.
    for v in d["stops"].values():
        assert close * (1 - ts.MAX_STOP_PCT) - 0.01 <= v < close
    assert d["bar_close_epoch"] == bar + H4


def test_describe_bar_unknown_or_too_early():
    h4, daily = _h4(), _daily()
    assert ts.describe_bar(h4, daily, 123) is None
    assert ts.describe_bar(h4, daily, int(h4["epoch"].iloc[10])) is None


def test_market_snapshot_trigger_follows_regime():
    h4, daily = _h4(), _daily()
    spot = float(h4["close"].iloc[-1])
    m = ts.market_snapshot(h4, daily, spot, now=0)
    assert m["trigger"]["side"] == "BUY"
    assert m["trigger"]["level"] == m["levels"]["high20"]
    assert m["next_close_epoch"] == int(h4["epoch"].iloc[-1]) + 2 * H4

    down = ts.market_snapshot(_h4(drift=-1.0), _daily(drift=-1.0), 1800.0, now=0)
    assert down["trigger"]["side"] == "SELL" and down["trigger"]["level"] == down["levels"]["low20"]


class _Trader:
    def __init__(self, h4, daily):
        self.h4, self.daily, self.snapshot = h4, daily, None


def test_signal_analysis_with_trades_and_fallback():
    h4, daily = _h4(), _daily()
    bar = int(h4["epoch"].iloc[100])
    sig = {"type": "BUY", "price": float(h4["close"].iloc[100]),
           "features_json": json.dumps({"bar_epoch": bar})}
    positions = {bar: [
        {"status": "open", "pnl": None, "stake": 10, "entry_price": 2101.0},
        {"status": "closed", "pnl": 4.5, "stake": 10, "entry_price": 2101.0},
    ]}
    a = main._signal_analysis(sig, _Trader(h4, daily), positions, spot=2120.0)
    assert a["trades"] == {"opened": 2, "open": 1, "closed": 1, "closed_pnl": 4.5,
                           "stake": 20.0, "entry": 2101.0}
    assert a["move_since_pct"] > 0 and "levels" in a

    # Bar no longer in memory: falls back to what was saved with the signal.
    saved = {"bar_epoch": 42, "levels": {"high20": 1.0}, "atr": 3.0, "regime": -1}
    old = main._signal_analysis({"price": 100, "features_json": json.dumps(saved)},
                                _Trader(h4, daily), {}, spot=None)
    assert old["levels"] == {"high20": 1.0} and old["regime"] == -1 and old["close"] == 100.0
