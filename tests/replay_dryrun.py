"""Dry run: replay recent candles one by one through the real Bot + PaperExchange and compare with the backtest.

python tests/replay_dryrun.py [days] [3|4 = strategy] [days ago to stop]
"""
import logging
import os
import sys
import tempfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import BOSChoCH_strategy1 as S1      # noqa: E402
import BOSChoCH_strategy3 as S3      # noqa: E402
import BOSChoCH_strategy4 as S4      # noqa: E402
import report                        # noqa: E402
import main as M                     # noqa: E402
from engine import LEGS, LEGS_V4, Bot  # noqa: E402
from executors import PaperExchange  # noqa: E402

days = int(sys.argv[1]) if len(sys.argv) > 1 else 14
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
v4 = len(sys.argv) > 2 and sys.argv[2] == "4"
df = S1.load()
if len(sys.argv) > 3:
    df = df[df.index <= df.index[-1] - pd.Timedelta(days=int(sys.argv[3]))]
LOOKBACK = pd.Timedelta(days=200)                # enough warm-up for swings, daily EMA20 and 4h EMA125
start = df.index[-1] - pd.Timedelta(days=days)
cfg = {**M.DEFAULT_CFG, "kill_file": "__none__"}
tmp = tempfile.mkdtemp()
ex = PaperExchange(10_000.0)
bot = Bot(ex, cfg, os.path.join(tmp, "s.json"), os.path.join(tmp, "t.csv"), "replay", LEGS_V4 if v4 else LEGS)
steps = df.index[df.index >= start]
for k, t in enumerate(steps):
    win = df[(df.index > t - LOOKBACK) & (df.index <= t)]
    o, h, l, c = win.iloc[-1][["open", "high", "low", "close"]]
    ex.on_candle(o, h, l, c)
    bot.cycle(win)
    bot.save()
    if k % 200 == 0:
        print(f"{k}/{len(steps)} {t} pos {ex.position()} equity {ex.balance():.2f}", flush=True)

trades = pd.read_csv(os.path.join(tmp, "t.csv")) if os.path.exists(os.path.join(tmp, "t.csv")) else pd.DataFrame()
print(f"\nreplayed {len(steps)} candles, safe_mode={bot.state['safe_mode']} ({bot.state['safe_reason']})")
print(f"final position {ex.position()}, equity {ex.balance():.2f}")
print(trades.to_string(index=False) if len(trades) else "no bot trades")
print(report.build(bot, float(df.close.iloc[-1]), bot.now, 10_000.0))
bt, _, _ = (S4 if v4 else S3).backtest(df)
bt = bt[bt.entry_time >= start]
print("\nbacktest trades with entries in the same window:")
print(bt[["leg", "side", "entry_time", "entry", "exit_time", "exit", "reason"]].to_string(index=False))
