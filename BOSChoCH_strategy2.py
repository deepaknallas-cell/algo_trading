"""BOSChoCH_strategy2 - strategy1 + ICT order blocks. Delta Exchange India BTCUSD perpetual, 15m.

Same as strategy1 (BOS entry with the daily-EMA trend, exit on opposite CHoCH), plus:
  * STOP   : just beyond the order block of the breakout leg (OB_BUF x ATR past it, min 0.5 ATR from entry)
             instead of 3 x ATR. Bullish OB = last bearish candle at/just before the leg low (bearish mirrors).
  * FILTER : skip the BOS if an unbroken OPPOSING order block starts within OPP_ATR x ATR ahead of price.

Usage:  python BOSChoCH_strategy2.py [--update] [--risk 2]
"""
import sys
import numpy as np
import pandas as pd
from BOSChoCH_strategy1 import (SWING, ATR_LEN, HTF_EMA, MAX_LEV, START_CASH, TAKER, SLIP, update_data, load, report)

OB_BUF, OPP_ATR, LEG, MIN_STOP_ATR = 0.2, 2.0, 30, 0.5
RISK = 0.01


def backtest(df, risk=RISK):
    h, l, c, o = (df[k].to_numpy() for k in ("high", "low", "close", "open"))
    n = len(c)
    tr = np.maximum(h - l, np.maximum(abs(h - np.roll(c, 1)), abs(l - np.roll(c, 1))))
    tr[0] = h[0] - l[0]
    atr = pd.Series(tr).ewm(alpha=1 / ATR_LEN, adjust=False).mean().to_numpy()
    dc = df.close.resample("1D").last().dropna()
    trend = (np.sign(dc - dc.ewm(span=HTF_EMA, adjust=False).mean()).shift(1)
             .reindex(df.index, method="ffill").fillna(0).to_numpy())
    w = 2 * SWING + 1
    ph = pd.Series(h).rolling(w, center=True).max().to_numpy()
    pl = pd.Series(l).rolling(w, center=True).min().to_numpy()

    sh = sl = np.nan
    used_h = used_l = True
    struct, pos, eq, trades, obs = 0, None, START_CASH, [], []      # obs: unbroken (dir, lo, hi)

    def close_pos(i, px, why):
        nonlocal eq, pos
        d, e = pos["dir"], pos["entry"]
        x = px * (1 - d * SLIP)
        pnl = pos["qty"] * d * (x - e) - pos["qty"] * (e + x) * TAKER
        eq += pnl
        trades.append(dict(side="BUY" if d > 0 else "SELL", entry_time=df.index[pos["bar"]], entry=round(e, 1),
                           sl=round(pos["sl"], 1), exit_time=df.index[i], exit=round(x, 1), reason=why,
                           pnl_usd=round(pnl, 2), pnl_pct=round(pnl / (eq - pnl) * 100, 2), equity=round(eq, 2)))
        pos = None

    def order_block(i, d):
        a = max(i - LEG, 0)
        m = a + int(np.argmin(l[a:i + 1]) if d > 0 else np.argmax(h[a:i + 1]))      # leg low / high
        for k in range(m, max(m - 4, 0), -1):
            if (c[k] < o[k]) if d > 0 else (c[k] > o[k]):
                return l[k], h[k]
        return l[m], h[m]

    for i in range(w, n):
        obs = [z for z in obs if not ((z[0] > 0 and c[i] < z[1]) or (z[0] < 0 and c[i] > z[2]))]
        if pos and i > pos["bar"]:
            if (l[i] <= pos["sl"]) if pos["dir"] > 0 else (h[i] >= pos["sl"]):
                close_pos(i, pos["sl"], "SL")
        j = i - SWING
        if h[j] == ph[j]:
            sh, used_h = h[j], False
        if l[j] == pl[j]:
            sl, used_l = l[j], False
        brk = 0
        if not used_h and c[i] > sh:
            brk, used_h = 1, True
        elif not used_l and c[i] < sl:
            brk, used_l = -1, True
        if not brk:
            continue
        choch = brk != struct
        struct = brk
        if pos and choch and brk != pos["dir"]:
            close_pos(i, c[i], "CHoCH")
        lo, hi = order_block(i, brk)
        obs.append((brk, lo, hi))
        if pos is None and not choch and trend[i] == brk:
            a = atr[i]
            if any(z[0] == -brk and ((0 <= z[1] - c[i] <= OPP_ATR * a) if brk > 0 else (0 <= c[i] - z[2] <= OPP_ATR * a))
                   for z in obs):
                continue                                              # opposing OB right ahead
            stop = lo - OB_BUF * a if brk > 0 else hi + OB_BUF * a
            if abs(c[i] - stop) < MIN_STOP_ATR * a or (c[i] - stop) * brk <= 0:
                stop = c[i] - brk * MIN_STOP_ATR * a
            e = c[i] * (1 + brk * SLIP)
            qty = min(eq * risk / abs(e - stop), eq * MAX_LEV / e)
            pos = dict(dir=brk, entry=e, sl=stop, qty=qty, bar=i)
    return pd.DataFrame(trades), pos


if __name__ == "__main__":
    if "--update" in sys.argv:
        update_data()
    risk = float(sys.argv[sys.argv.index("--risk") + 1]) / 100 if "--risk" in sys.argv else RISK
    df = load()
    t, open_pos = backtest(df, risk)
    assert (t.exit_time >= t.entry_time).all() and t.reason.isin(["SL", "CHoCH"]).all()
    cut = df.index[-1].normalize() - pd.Timedelta(days=365)
    print(f"risk per trade {risk:.1%}")
    report(t, df.index[0], "ALL DATA     ")
    report(t, cut, "LAST 365 DAYS")
    report(t, pd.Timestamp("2026-10-01", tz="UTC"), "FROM 2026-10-01 (TradingView window)")
    t.to_csv("BOSChoCH_strategy2_trades.csv", index=False)
    print("\nlast 8 trades:\n" + t.tail(8).to_string(index=False))
    if open_pos:
        print(f"\nOPEN: {'LONG' if open_pos['dir'] > 0 else 'SHORT'} from {df.index[open_pos['bar']]} "
              f"@ {open_pos['entry']:.1f}, stop {open_pos['sl']:.1f}")
