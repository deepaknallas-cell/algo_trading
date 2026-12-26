"""Plain-text report of what the bot is doing: open trades, closed trades with PnL, small analytics.

Closed trades are rebuilt from the bot's trade file (ENTRY + EXIT rows), so they survive restarts.
PnL is in USD after trading fees, without funding.
"""
import csv
import os

import pandas as pd

from BOSChoCH_strategy1 import TAKER

SETUP = {"A": "15m BOS", "B": "4h breakout", "C": "1h trendline"}


def pnl(d, qty, entry, exit_, cv):
    return qty * cv * (d * (exit_ - entry) - TAKER * (entry + exit_))


def closed_trades(path, cv):
    if not os.path.exists(path):
        return []
    out, entry = [], {}
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r["action"] == "ENTRY":
                entry[r["leg"]] = r
            elif r["action"] == "EXIT" and r["leg"] in entry:
                e = entry.pop(r["leg"])
                try:
                    d, qty, a, b, sl = (1 if e["side"] == "buy" else -1), int(e["qty"]), float(e["price"]), float(r["price"]), float(e["stop"])
                except ValueError:                                  # the exchange never reported a fill price
                    continue
                p = pnl(d, qty, a, b, cv)
                out.append(dict(leg=e["leg"], d=d, qty=qty, opened=pd.Timestamp(e["time"]), entry=a, closed=pd.Timestamp(r["time"]),
                                exit=b, pnl=p, r=p / (abs(a - sl) * qty * cv) if a != sl else 0.0, reason=r["reason"]))
    return out


def _stats(t):
    p = [x["pnl"] for x in t]
    win, loss = [x for x in p if x > 0], [x for x in p if x <= 0]
    streak = worst = 0
    for x in p:
        streak = streak + 1 if x <= 0 else 0
        worst = max(worst, streak)
    return dict(n=len(p), wins=len(win), net=sum(p), avg_win=sum(win) / len(win) if win else 0, avg_loss=sum(loss) / len(loss) if loss else 0,
                best=max(p), worst=min(p), pf=f"{sum(win) / -sum(loss):.2f}" if sum(loss) < 0 else "-", streak=worst)


def build(bot, price, now, start_balance=None, last=10):
    t = closed_trades(bot.trades_path, bot.ex.cv)
    legs, eq = bot.state["legs"], bot.ex.balance()
    when = lambda x: x.strftime("%d %b %H:%M")
    side = lambda d: "LONG" if d > 0 else "SHORT"
    bar = "=" * 104
    out = [bar, f"STRATEGY {4 if 'C' in legs else 3} | {bot.mode.upper()} | {now:%d %b %Y %H:%M} UTC | BTC {price:,.1f}"]
    acc = f"Account ${eq:,.2f}"
    if start_balance:
        acc += f" ({eq - start_balance:+,.2f}, {eq / start_balance - 1:+.2%} since start)"
    today = sum(x["pnl"] for x in t if x["closed"].date() == now.date())
    out.append(f"{acc} | closed today {today:+,.2f}" + (f" | SAFE MODE: {bot.state['safe_reason']}" if bot.state["safe_mode"] else ""))

    out += ["", "OPEN TRADES"]
    if any(legs.values()):
        out.append(f"  {'setup':13}{'side':6}{'BTC':>7}{'opened (UTC)':>15}{'entry':>11}{'now':>11}{'stop':>11}{'PnL $':>10}{'if stopped $':>14}")
    for k, g in legs.items():
        if g:
            v = lambda px: pnl(g["dir"], g["qty"], g["entry"], px, bot.ex.cv)
            out.append(f"  {SETUP[k]:13}{side(g['dir']):6}{g['qty'] * bot.ex.cv:7.3f}{when(pd.Timestamp(g['signal_time'])):>15}{g['entry']:11,.1f}"
                       f"{price:11,.1f}{g['sl']:11,.1f}{v(price):+10,.2f}{v(g['sl']):+14,.2f}")
        else:
            want = getattr(bot, "desired", {}).get(k)
            why = f"signal from {when(want.signal_time)} was missed or already stopped, waiting for the next one" if want else "waiting for a signal"
            out.append(f"  {SETUP[k]:13}{why}")

    out += ["", f"CLOSED TRADES (last {min(last, len(t))} of {len(t)})"]
    if not t:
        return "\n".join(out + ["  none yet", bar])
    out.append(f"  {'setup':13}{'side':6}{'BTC':>7}{'opened (UTC)':>15}{'entry':>11}{'closed (UTC)':>15}{'exit':>11}{'PnL $':>10}{'R':>7}  reason")
    for x in t[-last:]:
        out.append(f"  {SETUP[x['leg']]:13}{side(x['d']):6}{x['qty'] * bot.ex.cv:7.3f}{when(x['opened']):>15}{x['entry']:11,.1f}{when(x['closed']):>15}"
                   f"{x['exit']:11,.1f}{x['pnl']:+10,.2f}{x['r']:+7.2f}  {'stop hit' if x['reason'].startswith('STOP') else x['reason']}")
    s = _stats(t)
    out += ["", "ANALYTICS (closed trades, after fees)",
            f"  net PnL {s['net']:+,.2f} | {s['n']} trades | {s['wins']} won, {s['n'] - s['wins']} lost ({s['wins'] / s['n']:.0%} wins) | profit factor {s['pf']}",
            f"  average win {s['avg_win']:+,.2f} | average loss {s['avg_loss']:+,.2f} | best {s['best']:+,.2f} | worst {s['worst']:+,.2f} | longest losing streak {s['streak']}"]
    for k in legs:
        q = [x for x in t if x["leg"] == k]
        if q:
            z = _stats(q)
            out.append(f"  {SETUP[k]:13}{z['n']:3} trades, {z['wins'] / z['n']:4.0%} wins, {z['net']:+,.2f}")
    return "\n".join(out + [bar])
