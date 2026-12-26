"""BOSChoCH_strategy4 = BOSChoCH_strategy3 (legs A + B, unchanged) + leg C, a 1h trendline break with retest. PAPER ONLY.

Leg C (1h signal, 15m execution), long side (short is the mirror image):
  line    : through the last two falling 1h swing highs (each the highest of 8 candles on both sides)
  break   : first 1h close above the line
  entry   : within 24h a 15m candle touches the broken level -> enter at that candle's close
  stop    : 2 x ATR(14, 1h), then trails 3 x ATR behind the best 1h close; time exit after 15 days
Default risk is 2/3 % per leg, so three legs risk the same 2% in total as strategy 3's two legs at 1%.

Usage:  python BOSChoCH_strategy4.py [--update] [--risk 0.67]
"""
import sys
import numpy as np
import pandas as pd
import BOSChoCH_strategy3 as S3
from BOSChoCH_strategy1 import TAKER, SLIP, MAX_LEV, update_data, load

RISK4 = 0.02 / 3
SWING, SL_ATR, TRAIL_ATR, WAIT, MAX_BARS = 8, 2.0, 3.0, 96, 15 * 96       # WAIT / MAX_BARS in 15m bars
M15 = pd.Timedelta(minutes=15)


def trendline_breaks(h, l, c, atr):
    """[(1h bar, direction, broken level)] - only closed bars are used, a swing counts SWING bars after it formed"""
    out, w = [], 2 * SWING + 1
    for d in (1, -1):
        hi, cl = (h, c) if d > 0 else (-l, -c)
        peak = pd.Series(hi).rolling(w, center=True).max().to_numpy()
        H, used = [], -1
        for i in range(w, len(c)):
            if hi[i - SWING] == peak[i - SWING]:
                H.append(i - SWING)
            if len(H) < 2:
                continue
            a, b = H[-2], H[-1]
            if b == used or b - a < 2 * SWING or i - b > 60 or hi[b] >= hi[a] - 0.3 * atr[i]:
                continue
            m = (hi[b] - hi[a]) / (b - a)
            line = hi[b] + m * (i - b)
            if cl[i] > line:
                used = b
                if cl[i - 1] <= line - m:
                    out.append((i, d, d * line))
    return sorted(out)


def leg_c_trades(df15, risk):
    end = (df15.index[-1] + M15).floor("1h")
    d1 = df15[df15.index < end].resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    h1, l1, c1 = (d1[k].to_numpy() for k in ("high", "low", "close"))
    pc = np.r_[c1[0], c1[:-1]]
    atr = pd.Series(np.maximum(h1 - l1, np.maximum(abs(h1 - pc), abs(l1 - pc)))).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    h, l, c, o = (df15[k].to_numpy() for k in ("high", "low", "close", "open"))
    n, idx = len(c), df15.index
    first = idx.searchsorted(d1.index + pd.Timedelta(hours=1))            # first 15m bar after each 1h close
    hour_end = (idx + M15).minute == 0
    cand = []
    for i, d, L in trendline_breaks(h1, l1, c1, atr):
        s = slice(first[i], min(first[i] + WAIT, n))
        hit = np.flatnonzero(l[s] <= L if d > 0 else h[s] >= L)
        if len(hit) and 0.003 <= SL_ATR * atr[i] / L <= 0.08:             # tighter: fees eat it, wider: not this setup
            cand.append((first[i] + hit[0], d, atr[i]))
    out, free = [], -1
    for k, d, a in sorted(cand):
        if k < free:                                                      # one leg C trade at a time
            continue
        e = c[k]
        sl = e - d * SL_ATR * a
        lev = min(risk * e / abs(e - sl), MAX_LEV)
        base = dict(leg="C 1h trendline", side="BUY" if d > 0 else "SELL", entry_time=idx[k] + M15)
        x = None
        for j in range(k + 1, n):
            if (l[j] <= sl) if d > 0 else (h[j] >= sl):
                x, why = (o[j] if (o[j] - sl) * d < 0 else sl), "SL"; break
            if j - k >= MAX_BARS:
                x, why = c[j], "TIME"; break
            if hour_end[j]:
                sl = d * max(d * sl, d * c[j] - TRAIL_ATR * a)
        if x is None:
            out.append(dict(base, entry=e, sl=sl, open=True, lev=lev, dir=d)); break
        ee, xx = e * (1 + d * SLIP), x * (1 - d * SLIP)
        out.append(dict(base, entry=round(ee, 1), exit_time=idx[j] + (M15 if why == "TIME" else pd.Timedelta(0)),
                        exit=round(xx, 1), reason=why, r=lev * (d * (xx / ee - 1) - TAKER - TAKER * xx / ee)))
        free = j                                                          # may re-enter at the close of the exit bar
    return out


def backtest(df15, risk=RISK4):
    a, open_a = S3.leg_a_trades(df15, risk)
    bc = S3.tbe_trades(df15, risk) + leg_c_trades(df15, risk)
    return S3.combine(a + [t for t in bc if not t.get("open")]), open_a, [t for t in bc if t.get("open")]


if __name__ == "__main__":
    if "--update" in sys.argv:
        update_data()
    risk = float(sys.argv[sys.argv.index("--risk") + 1]) / 100 if "--risk" in sys.argv else RISK4
    df = load()
    cut = df.index[-1].normalize() - pd.Timedelta(days=365)
    t, open_a, open_bc = backtest(df, risk)
    assert (t.exit_time >= t.entry_time).all() and t.r.notna().all()
    print(f"risk per trade per leg {risk:.2%} (strategy 3 rows: 1%)")
    v3 = S3.backtest(df, 0.01)[0]
    only_c = S3.combine([x for x in leg_c_trades(df, 0.01) if not x.get("open")])
    for name, x in (("strategy 3   ", v3), ("leg C at 1%  ", only_c), ("STRATEGY 4   ", t)):
        old = x[x.exit_time < cut]
        S3.summary(old, df.index[0], name + "before last year")
        S3.summary(x, cut, name + "LAST 365 DAYS   ")
    t.to_csv("BOSChoCH_strategy4_trades.csv", index=False)
    if open_a:
        print(f"OPEN leg A: {'LONG' if open_a['dir'] > 0 else 'SHORT'} @ {open_a['entry']:.1f}, stop {open_a['sl']:.1f}")
    for p in open_bc:
        print(f"OPEN {p['leg']}: {p['side']} @ {p['entry']:.1f}, trailing stop {p['sl']:.1f}")
