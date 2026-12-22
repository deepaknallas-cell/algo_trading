"""Edge-case tests for the live bot (no network, no real orders)."""
import io
import json
import os
import sys
import urllib.error

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import engine                                   # noqa: E402
from delta_client import DeltaClient, DeltaError  # noqa: E402
from engine import Bot, Desired, SafeMode       # noqa: E402
from executors import DeltaExchange, PaperExchange, round_stop  # noqa: E402

CFG = dict(risk_per_leg=0.01, max_leverage=5.0, max_contracts_per_leg=5000, daily_loss_limit=0.05,
           entry_grace_minutes=15, kill_file="__no_such_kill_file__")
T0 = pd.Timestamp("2026-12-22 06:00", tz="UTC")


def candles(t_close, price):
    """One closed 15m candle whose CLOSE time is t_close."""
    return pd.DataFrame(dict(open=[price], high=[price], low=[price], close=[price]),
                        index=[t_close - pd.Timedelta(minutes=15)])


@pytest.fixture
def make(tmp_path, monkeypatch):
    def _make(desired_seq, price=50_000.0, cfg=None):
        ex = PaperExchange(10_000.0)
        ex.on_candle(price, price, price, price)
        bot = Bot(ex, {**CFG, **(cfg or {})}, str(tmp_path / "state.json"), str(tmp_path / "trades.csv"), "test")
        it = iter(desired_seq)
        monkeypatch.setattr(engine, "evaluate", lambda df: next(it))
        return bot, ex
    return _make


def step(bot, ex, t, price, low=None, high=None):
    ex.on_candle(price, high or price, low or price, price)
    bot.cycle(candles(t, price))


def test_fresh_signal_opens_leg_with_stop_sized_to_1pct(make):
    want = Desired(1, 49_000.0, T0)
    bot, ex = make([({"A": want, "B": None}, T0)])
    step(bot, ex, T0, 50_000.0)
    leg = bot.state["legs"]["A"]
    # 1% of 10k = $100 risk / $1000 stop = 0.1 BTC = 100 contracts
    assert leg["qty"] == 100 and leg["dir"] == 1 and ex.position() == 100
    od = ex.orders[leg["stop_id"]]
    assert od["d"] == -1 and od["qty"] == 100 and od["stop"] == 49_000.0 and od["state"] == "open"


def test_stale_signal_is_not_chased(make):
    old = Desired(1, 49_000.0, T0 - pd.Timedelta(hours=2))
    bot, ex = make([({"A": old, "B": None}, T0)])
    step(bot, ex, T0, 50_000.0)
    assert bot.state["legs"]["A"] is None and ex.position() == 0


def test_strategy_exit_closes_leg_and_cancels_stop(make):
    want = Desired(-1, 51_000.0, T0)
    t1 = T0 + pd.Timedelta(minutes=15)
    bot, ex = make([({"A": want, "B": None}, T0), ({"A": None, "B": None}, t1)])
    step(bot, ex, T0, 50_000.0)
    sid = bot.state["legs"]["A"]["stop_id"]
    step(bot, ex, t1, 49_500.0)
    assert bot.state["legs"]["A"] is None and ex.position() == 0
    assert ex.orders[sid]["state"] == "cancelled"
    assert ex.cash > 10_000 - 10                                   # short made money (minus fees)


def test_stop_filled_while_offline_closes_leg_without_reentry(make):
    want = Desired(1, 49_000.0, T0)
    t1 = T0 + pd.Timedelta(hours=3)
    bot, ex = make([({"A": want, "B": None}, T0), ({"A": want, "B": None}, t1)])
    step(bot, ex, T0, 50_000.0)
    step(bot, ex, t1, 48_800.0, low=48_500.0)                     # stop hit inside the candle
    assert bot.state["legs"]["A"] is None and ex.position() == 0 and not bot.state["safe_mode"]


def test_two_legs_net_into_one_position_and_stop_independently(make):
    a, b = Desired(1, 49_000.0, T0), Desired(-1, 52_000.0, T0)
    t1 = T0 + pd.Timedelta(minutes=15)
    bot, ex = make([({"A": a, "B": b}, T0), ({"A": a, "B": b}, t1)])
    step(bot, ex, T0, 50_000.0)
    qa, qb = bot.state["legs"]["A"]["qty"], bot.state["legs"]["B"]["qty"]
    assert ex.position() == qa - qb
    step(bot, ex, t1, 48_900.0, low=48_900.0)                     # only A's stop
    assert bot.state["legs"]["A"] is None and bot.state["legs"]["B"]["qty"] == qb
    assert ex.position() == -qb and not bot.state["safe_mode"]


def test_reduce_only_style_partial_stop_is_corrected(make):
    a, b = Desired(1, 49_000.0, T0), Desired(-1, 52_000.0, T0)
    t1 = T0 + pd.Timedelta(minutes=15)
    bot, ex = make([({"A": a, "B": b}, T0), ({"A": None, "B": b}, t1)])
    step(bot, ex, T0, 50_000.0)
    qb, sid = bot.state["legs"]["B"]["qty"], bot.state["legs"]["A"]["stop_id"]
    net = ex.position()
    ex._fill(-1, net, 48_900.0)                                   # exchange only reduced the NET to 0
    ex.orders[sid]["state"] = "filled"
    step(bot, ex, t1, 48_900.0)
    assert ex.position() == -qb and not bot.state["safe_mode"]   # bot sold the missing qb contracts


def test_unexplained_position_triggers_safe_mode_and_blocks_entries(make):
    want = Desired(1, 49_000.0, T0)
    bot, ex = make([({"A": want, "B": None}, T0)])
    ex._fill(1, 7, 50_000.0)                                      # someone traded by hand
    step(bot, ex, T0, 50_000.0)
    assert bot.state["safe_mode"] and bot.state["legs"]["A"] is None and ex.position() == 7


def test_tiny_account_skips_trade(make):
    want = Desired(1, 40_000.0, T0)
    bot, ex = make([({"A": want, "B": None}, T0)])
    ex.cash = 3.0
    step(bot, ex, T0, 50_000.0)
    assert bot.state["legs"]["A"] is None and ex.position() == 0


def test_trailing_stop_only_tightens(make):
    t = [T0 + pd.Timedelta(hours=4 * k) for k in range(3)]
    seq = [({"A": None, "B": Desired(1, 48_000.0, t[0])}, t[0]),
           ({"A": None, "B": Desired(1, 48_600.3, t[0])}, t[1]),
           ({"A": None, "B": Desired(1, 48_200.0, t[0])}, t[2])]
    bot, ex = make(seq)
    step(bot, ex, t[0], 50_000.0)
    step(bot, ex, t[1], 51_000.0)
    leg = bot.state["legs"]["B"]
    assert leg["sl"] == 48_600.0 and ex.orders[leg["stop_id"]]["stop"] == 48_600.0   # rounded DOWN to tick
    step(bot, ex, t[2], 51_000.0)
    assert bot.state["legs"]["B"]["sl"] == 48_600.0                                  # never loosened


def test_kill_file_blocks_new_entries(make, tmp_path):
    kill = tmp_path / "STOP"
    kill.write_text("")
    bot, ex = make([({"A": Desired(1, 49_000.0, T0), "B": None}, T0)], cfg={"kill_file": str(kill)})
    step(bot, ex, T0, 50_000.0)
    assert ex.position() == 0


def test_daily_loss_limit_blocks_new_entries(make):
    bot, ex = make([({"A": Desired(1, 49_000.0, T0), "B": None}, T0)])
    bot.state.update(day=pd.Timestamp.now("UTC").strftime("%Y-%m-%d"), day_start_equity=20_000.0)
    step(bot, ex, T0, 50_000.0)
    assert ex.position() == 0


def test_failed_stop_order_closes_the_position(make, monkeypatch):
    bot, ex = make([({"A": Desired(1, 49_000.0, T0), "B": None}, T0)])
    monkeypatch.setattr(ex, "stop", lambda *a: (_ for _ in ()).throw(DeltaError("rejected")))
    step(bot, ex, T0, 50_000.0)
    assert ex.position() == 0 and bot.state["legs"]["A"] is None


def test_same_candle_twice_does_not_double_order(make):
    want = Desired(1, 49_000.0, T0)
    bot, ex = make([({"A": want, "B": None}, T0), ({"A": want, "B": None}, T0)])
    step(bot, ex, T0, 50_000.0)
    pos = ex.position()
    bot.state["legs"]["A"] = None                                  # even if the leg were lost...
    bot.cycle(candles(T0, 50_000.0))
    assert ex.position() == pos                                    # ...the candle is not traded again


def test_restart_restores_legs_and_paper_exchange(make, tmp_path):
    bot, ex = make([({"A": Desired(1, 49_000.0, T0), "B": None}, T0)])
    step(bot, ex, T0, 50_000.0)
    bot.save()
    ex2 = PaperExchange(10_000.0)
    bot2 = Bot(ex2, CFG, bot.state_path, bot.trades_path, "test")
    ex2.load(bot2.state["paper"])
    assert bot2.state["legs"]["A"]["qty"] == 100 and ex2.position() == 100
    assert ex2.order_state(bot2.state["legs"]["A"]["stop_id"]) == "open"


def test_corrupted_state_file_refuses_to_trade(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{not json")
    with pytest.raises(SafeMode):
        Bot(PaperExchange(), CFG, str(p), str(tmp_path / "t.csv"), "test")


def test_round_stop_direction():
    assert round_stop(48_600.3, 0.5, 1) == 48_600.0 and round_stop(51_000.2, 0.5, -1) == 51_000.5


# ------------------------------------------------------------------ client / live executor
class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): pass


def test_client_retries_network_errors_then_succeeds(monkeypatch):
    calls = []

    def fake(req, timeout):
        calls.append(req)
        if len(calls) < 3:
            raise urllib.error.URLError("down")
        return _Resp(json.dumps({"success": True, "result": {"ok": 1}}).encode())
    monkeypatch.setattr("urllib.request.urlopen", fake)
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert DeltaClient("https://x", retries=3).ticker("BTCUSD") == {"ok": 1} and len(calls) == 3


def test_client_does_not_retry_order_posts_and_signs(monkeypatch):
    seen = []

    def fake(req, timeout):
        seen.append(req)
        raise urllib.error.URLError("timeout")
    monkeypatch.setattr("urllib.request.urlopen", fake)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(DeltaError):
        DeltaClient("https://x", "k", "s", retries=3).place_order({"a": 1})
    h = {k.lower(): v for k, v in seen[0].header_items()}
    assert len(seen) == 1 and h["api-key"] == "k" and len(h["signature"]) == 64 and h["timestamp"].isdigit()


def test_uncertain_order_post_is_looked_up_by_client_id(monkeypatch):
    class C:
        def product(self, s): return dict(id=27, contract_value="0.001", tick_size="0.5", state="live",
                                          settling_asset={"symbol": "USD"})
        def place_order(self, b): raise DeltaError("network error")
        def get_order_by_client_id(self, coid): return dict(id=99, state="closed", size=5, unfilled_size=0,
                                                            average_fill_price="50000")
        def get_order(self, oid): return self.get_order_by_client_id(None)
    monkeypatch.setattr("time.sleep", lambda s: None)
    ex = DeltaExchange(C(), "BTCUSD")
    assert ex.market(1, 5, "abc") == (5, 50000.0)


def test_evaluate_on_real_data_matches_backtest():
    import BOSChoCH_strategy1 as S1, BOSChoCH_strategy2 as S2
    df = S1.load()
    desired, now = engine.evaluate(df)
    assert now == df.index[-1] + pd.Timedelta(minutes=15)
    _, pos = S2.backtest(df, 0.01)
    assert (desired["A"] is None) == (pos is None)
    for d in desired.values():
        if d:
            assert d.dir in (1, -1) and d.signal_time <= now and d.sl > 0
