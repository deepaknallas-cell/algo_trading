"""BOSChoCH_strategy3 = BOSChoCH_strategy2 (15m) + Trend Breakout Engine 'Steady' (4h, long+short), one account.

Leg A (15m): strategy2 exactly (BOS + daily EMA, OB stop, opposing-OB filter, CHoCH exit).
Leg B (4h) : TRADO "Trend Breakout Engine" Steady mode, rebuilt from its published rules, author defaults:
             close above the prior 25-bar high (below the 25-bar low) with close above (below) EMA 125 -> enter at close;
             first stop 4 x ATR(14), then trail 6 x ATR behind the best price (only moves in favour); exit after 90 bars.
Each leg risks RISK of the account equity at its own stop. On Delta both legs net into one BTCUSD position;
P&L of a linear perp nets exactly, fees are slightly overstated here (each leg pays its own).

Usage:  python BOSChoCH_strategy3.py [--update] [--risk 1]
"""
import sys
import numpy as np
import pandas as pd
import BOSChoCH_strategy2 as S2
from BOSChoCH_strategy1 import TAKER, SLIP, START_CASH, update_data, load

TBE_N, TBE_EMA, TBE_SL, TBE_TRAIL, TBE_CAP, TBE_MAX_BARS = 25, 125, 4.0, 6.0, 2.0, 90


def tbe_trades(df15, risk):
    d4 = df15.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    o, h, l, c = (d4[k].to_numpy() for k in ("open", "high", "low", "close"))
    n = len(c)
    tr = np.maximum(h - l, np.maximum(abs(h - np.roll(c, 1)), abs(l - np.roll(c, 1))))
    tr[0] = h[0] - l[0]
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    hh = pd.Series(h).rolling(TBE_N).max().shift(1).to_numpy()
    ll = pd.Series(l).rolling(TBE_N).min().shift(1).to_numpy()
    trend = np.sign(c - pd.Series(c).ewm(span=TBE_EMA, adjust=False).mean().to_numpy())
    sig = np.where((c > hh) & (trend > 0), 1, np.where((c < ll) & (trend < 0), -1, 0))
    out, i = [], 1
    while i < n:                                      # include the newest closed bar (live signals)
        d = sig[i]
        if not d:
            i += 1; continue
        e, sl, ext = c[i], c[i] - d * TBE_SL * atr[i], c[i]
        lev = min(risk * e / abs(e - sl), TBE_CAP)
        j, x, why = i + 1, None, None
        while j < n:
            if (l[j] <= sl) if d > 0 else (h[j] >= sl):
                x = o[j] if ((o[j] < sl) if d > 0 else (o[j] > sl)) else sl       # gap through the stop
                why = "SL"; break
            if j - i >= TBE_MAX_BARS:
                x, why = c[j], "TIME"; break
            ext = max(ext, h[j]) if d > 0 else min(ext, l[j])
            sl = max(sl, ext - TBE_TRAIL * atr[j]) if d > 0 else min(sl, ext + TBE_TRAIL * atr[j])
            j += 1
        if x is None:
            out.append(dict(leg="B 4h TBE", side="BUY" if d > 0 else "SELL", entry_time=d4.index[i], entry=e,
                            sl=sl, open=True, lev=lev, dir=d))
            break
        ee, xx = e * (1 + d * SLIP), x * (1 - d * SLIP)
        r = lev * (d * (xx / ee - 1) - TAKER - TAKER * xx / ee)
        # 4h bar timestamps are bar OPEN times: the entry/exit happen at that bar's close (or at the stop inside it)
        out.append(dict(leg="B 4h TBE", side="BUY" if d > 0 else "SELL", entry_time=d4.index[i] + pd.Timedelta(hours=4),
                        entry=round(ee, 1), exit_time=d4.index[j] + pd.Timedelta(hours=4 if why == "TIME" else 0),
                        exit=round(xx, 1), reason=why, r=r))
        i = j if why != "SL" else j + 1
    return out


def leg_a_trades(df15, risk):
    t, open_pos = S2.backtest(df15, risk)
    t = t.assign(leg="A 15m BOS/OB", r=t.pnl_usd / (t.equity - t.pnl_usd))
    t["entry_time"] = t.entry_time + pd.Timedelta(minutes=15)     # 15m bar open time -> fill at that bar's close
    t["exit_time"] = t.exit_time + pd.to_timedelta((t.reason == "CHoCH").astype(int) * 15, unit="min")
    return t[["leg", "side", "entry_time", "entry", "exit_time", "exit", "reason", "r"]].to_dict("records"), open_pos


def combine(trades):
    """One account: each trade's P&L = its return x account equity when it was opened."""
    ev = sorted([(t["exit_time"], 0, k) for k, t in enumerate(trades)] +
                [(t["entry_time"], 1, k) for k, t in enumerate(trades)])      # exits before entries at equal time
    eq, snap, done, rows = START_CASH, {}, set(), []
    for ts, kind, k in ev:
        if kind == 1:
            if k not in done:
                snap[k] = eq
        else:
            done.add(k)                         # stop hit in the entry's own minute: exit sorts first
            pnl = trades[k]["r"] * snap.pop(k, eq)
            eq += pnl
            rows.append({**trades[k], "pnl_usd": round(pnl, 2), "equity": round(eq, 2)})
    return pd.DataFrame(rows)


def backtest(df15, risk=0.01):
    a, open_a = leg_a_trades(df15, risk)
    b = tbe_trades(df15, risk)
    open_b = [t for t in b if t.get("open")]
    return combine(a + [t for t in b if not t.get("open")]), open_a, open_b


def summary(t, start, label):
    t = t[t.entry_time >= start]
    eq0 = t.equity.iloc[0] - t.pnl_usd.iloc[0]
    curve = pd.concat([pd.Series([eq0]), t.equity])
    mon = t.groupby(t.exit_time.dt.strftime("%Y-%m")).pnl_usd.sum()
    weeks = max((t.exit_time.max() - start).days / 7, 1)
    legs = ", ".join(f"{k}: {v}" for k, v in t.leg.value_counts().sort_index().items())
    print(f"{label}: {len(t)} trades ({len(t) / weeks:.1f}/wk; {legs})  wins {np.mean(t.pnl_usd > 0):.0%}  "
          f"${eq0:,.0f} -> ${t.equity.iloc[-1]:,.2f}  ROI {t.equity.iloc[-1] / eq0 - 1:+.2%}  "
          f"maxDD {(curve / curve.cummax() - 1).min():.1%}  profitable months {np.mean(mon > 0):.0%}")


if __name__ == "__main__":
    if "--update" in sys.argv:
        update_data()
    risk = float(sys.argv[sys.argv.index("--risk") + 1]) / 100 if "--risk" in sys.argv else 0.01
    df = load()
    t, open_a, open_b = backtest(df, risk)
    assert (t.exit_time >= t.entry_time).all() and t.r.notna().all()
    cut = df.index[-1].normalize() - pd.Timedelta(days=365)
    print(f"risk per trade per leg {risk:.1%}")
    summary(t, df.index[0], "ALL DATA     ")
    summary(t, cut, "LAST 365 DAYS")
    t.to_csv("BOSChoCH_strategy3_trades.csv", index=False)
    print("\nlast 8 trades:\n" + t.tail(8).drop(columns="r").to_string(index=False))
    if open_a:
        print(f"\nOPEN leg A: {'LONG' if open_a['dir'] > 0 else 'SHORT'} @ {open_a['entry']:.1f}, stop {open_a['sl']:.1f}")
    for p in open_b:
        print(f"OPEN leg B: {p['side']} from {p['entry_time']} @ {p['entry']:.1f}, trailing stop {p['sl']:.1f}")
