"""BOSChoCH_strategy1 - Delta Exchange India BTCUSD perpetual, 15m.

Rules (same as BOSChoCH_strategy1.pine):
  * Swing high/low = pivot with SWING bars each side (known SWING bars later, no look-ahead).
  * A close beyond the last unbroken swing = a break. Break WITH the structure trend = BOS, AGAINST it = CHoCH.
  * ENTRY : on a BOS, at the candle close, only in the direction of the daily trend
            (yesterday's daily close vs its 20 EMA).
  * EXIT  : the opposite CHoCH (at that candle's close), or the stop at SL_ATR x ATR(14) from entry.
  * SIZE  : risk RISK of equity at the stop, max MAX_LEV leverage.

Usage:  python BOSChoCH_strategy1.py            backtest on data/btcusd_15m.csv
        python BOSChoCH_strategy1.py --update   first append the latest Delta 15m candles
"""
import json
import sys
import time
import urllib.request
import numpy as np
import pandas as pd

SWING, SL_ATR, ATR_LEN, HTF_EMA = 10, 3.0, 14, 20
RISK, MAX_LEV, START_CASH = 0.01, 5.0, 10_000.0
TAKER, SLIP = 0.0005, 0.0001                      # Delta taker fee, assumed slippage per fill
DATA = "data/btcusd_15m.csv"
API = "https://api.india.delta.exchange/v2/history/candles"


def update_data():
    import os
    if os.path.exists(DATA):
        df = pd.read_csv(DATA)
    else:                                           # fresh install: download full history from the perp's launch
        os.makedirs(os.path.dirname(DATA), exist_ok=True)
        df = pd.DataFrame({"time": [1702857600 - 900]})
    start, now, rows = int(df.time.iloc[-1]) + 900, int(time.time()) // 900 * 900, []
    while start < now:                              # the still-open candle (time >= now) is never fetched
        end = min(start + 900 * 1999, now - 1)
        req = urllib.request.Request(f"{API}?resolution=15m&symbol=BTCUSD&start={start}&end={end}",
                                     headers={"User-Agent": "research-client"})
        rows += json.load(urllib.request.urlopen(req, timeout=30))["result"]
        start = end + 1
    new = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    new = new[new.time < now]
    out = pd.concat([df, new]).dropna(subset=["close"]).drop_duplicates("time").sort_values("time")
    out.to_csv(DATA + ".tmp", index=False)
    import os; os.replace(DATA + ".tmp", DATA)       # atomic: never leave a half-written data file
    print(f"added {len(out) - len(df)} candles, last {pd.to_datetime(out.time.iloc[-1], unit='s', utc=True)}")


def load():
    df = pd.read_csv(DATA)
    df.index = pd.to_datetime(df.time, unit="s", utc=True)
    return df[["open", "high", "low", "close"]]


def backtest(df):
    h, l, c = (df[k].to_numpy() for k in ("high", "low", "close"))
    n = len(c)
    tr = np.maximum(h - l, np.maximum(abs(h - np.roll(c, 1)), abs(l - np.roll(c, 1))))
    tr[0] = h[0] - l[0]
    atr = pd.Series(tr).ewm(alpha=1 / ATR_LEN, adjust=False).mean().to_numpy()       # = Pine ta.atr (RMA)
    dc = df.close.resample("1D").last().dropna()
    trend = (np.sign(dc - dc.ewm(span=HTF_EMA, adjust=False).mean()).shift(1)        # yesterday's daily bias
             .reindex(df.index, method="ffill").fillna(0).to_numpy())
    w = 2 * SWING + 1
    ph = pd.Series(h).rolling(w, center=True).max().to_numpy()
    pl = pd.Series(l).rolling(w, center=True).min().to_numpy()

    sh = sl = np.nan
    used_h = used_l = True
    struct, pos, eq, trades = 0, None, START_CASH, []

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

    for i in range(w, n):
        if pos and i > pos["bar"]:                    # stop first (intrabar)
            if (l[i] <= pos["sl"]) if pos["dir"] > 0 else (h[i] >= pos["sl"]):
                close_pos(i, pos["sl"], "SL")
        j = i - SWING                                 # pivot at j confirmed now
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
        if pos is None and not choch and trend[i] == brk:
            e = c[i] * (1 + brk * SLIP)
            stop = c[i] - brk * SL_ATR * atr[i]
            qty = min(eq * RISK / abs(e - stop), eq * MAX_LEV / e)          # BTC
            pos = dict(dir=brk, entry=e, sl=stop, qty=qty, bar=i)
    return pd.DataFrame(trades), pos


def report(t, start, label):
    t = t[t.entry_time >= start]
    if t.empty:
        print(f"{label}: no trades"); return
    eq0 = t.equity.iloc[0] - t.pnl_usd.iloc[0]
    curve = pd.concat([pd.Series([eq0]), t.equity])
    dd = (curve / curve.cummax() - 1).min()
    weeks = max((t.exit_time.iloc[-1] - start).days / 7, 1)
    mon = t.groupby(t.exit_time.dt.strftime("%Y-%m")).pnl_usd.sum()
    print(f"{label}: {len(t)} trades ({len(t) / weeks:.1f}/wk)  wins {np.mean(t.pnl_usd > 0):.0%}  "
          f"SL {sum(t.reason == 'SL')}  CHoCH {sum(t.reason == 'CHoCH')}  "
          f"${eq0:,.0f} -> ${t.equity.iloc[-1]:,.2f}  ROI {t.equity.iloc[-1] / eq0 - 1:+.2%}  maxDD {dd:.1%}  "
          f"profitable months {np.mean(mon > 0):.0%}")


if __name__ == "__main__":
    if "--update" in sys.argv:
        update_data()
    df = load()
    t, open_pos = backtest(df)
    assert (t.exit_time >= t.entry_time).all() and t.reason.isin(["SL", "CHoCH"]).all()
    cut = df.index[-1].normalize() - pd.Timedelta(days=365)
    report(t, df.index[0], "ALL DATA     ")
    report(t, cut, "LAST 365 DAYS")
    report(t, pd.Timestamp("2026-10-01", tz="UTC"), "FROM 2026-10-01 (TradingView window)")
    t.to_csv("BOSChoCH_strategy1_trades.csv", index=False)
    print("\nlast 8 trades:\n" + t.tail(8).to_string(index=False))
    if open_pos:
        print(f"\nOPEN: {'LONG' if open_pos['dir'] > 0 else 'SHORT'} from {df.index[open_pos['bar']]} "
              f"@ {open_pos['entry']:.1f}, stop {open_pos['sl']:.1f}")
