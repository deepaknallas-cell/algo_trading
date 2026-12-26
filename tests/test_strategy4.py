"""Strategy 4: leg C has no look-ahead, and the bot runs three legs without touching strategy 3."""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import BOSChoCH_strategy1 as S1      # noqa: E402
import BOSChoCH_strategy4 as S4      # noqa: E402
import engine                        # noqa: E402
import main                          # noqa: E402
from engine import LEGS_V4, Bot, Desired  # noqa: E402
from executors import PaperExchange  # noqa: E402
from test_bot import CFG, T0, candles     # noqa: E402

M15 = pd.Timedelta(minutes=15)


def test_leg_c_never_changes_when_later_candles_arrive():
    df = S1.load().iloc[-20_000:]
    full = S4.leg_c_trades(df, 0.01)
    closed = [t for t in full if not t.get("open")]
    assert len(closed) > 20
    seen_open = 0
    for n in range(12_000, 20_000, 131):                            # every kind of cut, also in the middle of an hour
        part, end = S4.leg_c_trades(df.iloc[:n], 0.01), df.index[n - 1] + M15
        done = [t for t in closed if t["exit_time"] + (M15 if t["reason"] == "SL" else pd.Timedelta(0)) <= end]
        assert [t for t in part if not t.get("open")] == done
        now_open = [t for t in part if t.get("open")]
        truth = [t for t in full if t["entry_time"] <= end and t not in done]
        assert [t["entry_time"] for t in now_open] == [t["entry_time"] for t in truth]
        seen_open += len(now_open)
    assert seen_open > 5


def test_three_legs_net_and_leg_c_stop_trails(tmp_path, monkeypatch):
    t1 = T0 + M15
    a, b = Desired(1, 49_000.0, T0), Desired(-1, 52_000.0, T0)
    seq = iter([({"A": a, "B": b, "C": Desired(1, 49_500.0, T0)}, T0), ({"A": a, "B": b, "C": Desired(1, 49_800.0, T0)}, t1)])
    monkeypatch.setattr(engine, "evaluate_v4", lambda df: next(seq))
    ex = PaperExchange(10_000.0)
    bot = Bot(ex, CFG, str(tmp_path / "s.json"), str(tmp_path / "t.csv"), "test", LEGS_V4)
    for t in (T0, t1):
        ex.on_candle(50_000.0, 50_000.0, 50_000.0, 50_000.0)
        bot.cycle(candles(t, 50_000.0))
    q = {k: v["qty"] for k, v in bot.state["legs"].items()}
    assert ex.position() == q["A"] - q["B"] + q["C"] and not bot.state["safe_mode"]
    leg = bot.state["legs"]["C"]
    assert leg["sl"] == 49_800.0 == ex.orders[leg["stop_id"]]["stop"]


def test_v4_refuses_live(monkeypatch):
    monkeypatch.setattr(main, "load_keys", lambda: (None, None))      # even if the guard broke, no keys and no exchange
    monkeypatch.setattr(main, "DeltaExchange", None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--live"])
    with pytest.raises(SystemExit, match="paper only"):
        main.main()
