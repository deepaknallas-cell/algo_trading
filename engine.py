"""Live engine for BOSChoCH_strategy3. One cycle per closed 15m candle.

Signals come from the SAME backtest code (BOSChoCH_strategy2.backtest for leg A, BOSChoCH_strategy3.tbe_trades
for leg B) run on all closed candles, so live decisions equal the backtest's. The backtest's open trade at the
last bar is the "desired" leg; the bot makes the exchange match it:
  * desired leg appears with signal at this bar (or within ENTRY_GRACE)  -> open it + place its stop order
  * live leg no longer desired (CHoCH / time exit / backtest stop)       -> close it at market, cancel its stop
  * leg B trailing stop moved in our favour                              -> move the stop order
Stale signals (bot was offline when they fired) are never chased.

Both legs net into ONE exchange position. Each leg has its own stop order; every cycle the exchange position is
checked against the sum of the legs. A difference explained by a stop fill is corrected; anything else
(manual trade, unknown fill) switches to SAFE MODE: no new orders until a human runs --clear-safe-mode.
"""
import json
import logging
import math
import os
import time
from dataclasses import dataclass

import pandas as pd

import BOSChoCH_strategy2 as S2
import BOSChoCH_strategy3 as S3
import BOSChoCH_strategy4 as S4
from executors import round_stop
from report import pnl

log = logging.getLogger("engine")
LEGS = ("A", "B")
LEGS_V4 = ("A", "B", "C")


@dataclass
class Desired:
    dir: int
    sl: float
    signal_time: pd.Timestamp       # candle CLOSE time at which the signal fired


def evaluate(df15):
    """Desired open legs at the last closed candle. df15: closed 15m candles, index = candle OPEN time (UTC)."""
    _, pos_a = S2.backtest(df15, 0.01)
    a = None
    if pos_a:
        a = Desired(int(pos_a["dir"]), float(pos_a["sl"]), df15.index[pos_a["bar"]] + pd.Timedelta(minutes=15))
    end = df15.index[-1] + pd.Timedelta(minutes=15)
    complete_4h = df15[df15.index < end.floor("4h")]          # only fully closed 4h bars for leg B
    b = None
    for t in S3.tbe_trades(complete_4h, 0.01):
        if t.get("open"):
            b = Desired(int(t["dir"]), float(t["sl"]), t["entry_time"] + pd.Timedelta(hours=4))
    return {"A": a, "B": b}, end


def evaluate_v4(df15):
    """Strategy 4: legs A and B as above plus leg C (1h trendline retest)."""
    desired, end = evaluate(df15)
    desired["C"] = None
    for t in S4.leg_c_trades(df15, 0.01):
        if t.get("open"):
            desired["C"] = Desired(int(t["dir"]), float(t["sl"]), t["entry_time"])
    return desired, end


class SafeMode(Exception):
    pass


class Bot:
    def __init__(self, ex, cfg, state_path, trades_path, mode, legs=LEGS):
        self.legs = legs
        self.ex, self.cfg, self.state_path, self.trades_path, self.mode = ex, cfg, state_path, trades_path, mode
        self.state = self._load()

    # ------------------------------------------------------------------ state
    def _load(self):
        if not os.path.exists(self.state_path):
            return dict(version=1, legs={k: None for k in self.legs}, last_decision=None, safe_mode=False, safe_reason="",
                        day=None, day_start_equity=None, paper=None)
        try:
            with open(self.state_path, encoding="utf-8") as f:
                s = json.load(f)
            assert set(s["legs"]) == set(self.legs)
            return s
        except Exception as e:                                     # corrupted state: never guess positions
            raise SafeMode(f"state file unreadable ({e}); fix or remove {self.state_path} after checking the exchange")

    def save(self):
        if hasattr(self.ex, "dump"):
            self.state["paper"] = self.ex.dump()
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=2, default=str)
        os.replace(tmp, self.state_path)                            # atomic

    def _trade_log(self, **row):
        new = not os.path.exists(self.trades_path)
        cols = ["time", "mode", "leg", "action", "side", "qty", "price", "stop", "reason"]
        with open(self.trades_path, "a", encoding="utf-8") as f:
            if new:
                f.write(",".join(cols) + "\n")
            f.write(",".join(str(row.get(c, "")) for c in cols) + "\n")

    def _ts(self):
        return getattr(self, "now", None) or pd.Timestamp.now("UTC")      # candle time of the current cycle

    def _safe(self, reason):
        if not self.state["safe_mode"]:
            log.error("SAFE MODE: %s", reason)
        self.state.update(safe_mode=True, safe_reason=reason)

    # ------------------------------------------------------------------ helpers
    def _target(self):
        return sum(l["dir"] * l["qty"] for l in self.state["legs"].values() if l)

    def _size(self, price, stop):
        eq = self.ex.balance()
        dist = abs(price - stop)
        if dist <= 0 or eq <= 0:
            return 0, eq
        btc = min(eq * self.cfg["risk_per_leg"] / dist, eq * self.cfg["max_leverage"] / price)
        qty = int(math.floor(btc / self.ex.cv + 1e-9))
        return min(qty, self.cfg["max_contracts_per_leg"]), eq

    # ------------------------------------------------------------------ reconcile
    def reconcile(self):
        """Bring legs in line with the exchange: stop fills close legs; a lost stop is re-placed."""
        explained = False
        for name in self.legs:
            leg = self.state["legs"][name]
            if not leg:
                continue
            st = self.ex.order_state(leg["stop_id"])
            if st == "filled":
                self._stopped(name)
                explained = True
            elif st in ("cancelled", "unknown"):
                log.warning("leg %s stop order %s is %s - re-placing", name, leg["stop_id"], st)
                try:
                    leg["stop_id"] = self.ex.stop(-leg["dir"], leg["qty"], leg["sl"], f"v3{name}s{int(time.time())}")
                except Exception as e:
                    log.error("could not re-place stop for leg %s (%s) - closing it", name, e)
                    self._close(name, "stop lost")
                    explained = True
        actual, target = self.ex.position(), self._target()
        if actual != target:
            if explained and not self.state["safe_mode"]:
                diff = target - actual                                 # e.g. a stop that only reduced the net
                log.warning("position %d != legs %d after stop fill - correcting by %+d", actual, target, diff)
                self.ex.market(1 if diff > 0 else -1, abs(diff), f"v3fix{int(time.time())}")
                self._trade_log(time=self._ts(), mode=self.mode, leg="-", action="FIX", qty=abs(diff),
                                side="buy" if diff > 0 else "sell", reason="net position correction")
            else:
                self._safe(f"exchange position {actual} contracts but bot legs expect {target} "
                           f"(manual trade or unknown fill?)")

    # ------------------------------------------------------------------ actions
    def _exit_done(self, name, qty, px, reason):
        """Record a closed leg: log line with its PnL, trade file, state."""
        leg = self.state["legs"][name]
        result = pnl(leg["dir"], qty, leg["entry"], px, self.ex.cv) if px else float("nan")
        log.info("leg %s CLOSED (%s): %s %d, entry %.1f -> exit %s, PnL %+.2f", name, reason,
                 "LONG" if leg["dir"] > 0 else "SHORT", qty, leg["entry"], f"{px:.1f}" if px else "unknown", result)
        self._trade_log(time=self._ts(), mode=self.mode, leg=name, action="EXIT", qty=qty,
                        side="sell" if leg["dir"] > 0 else "buy", price=px, reason=reason)
        self.state["legs"][name] = None

    def _stopped(self, name):
        leg = self.state["legs"][name]
        self._exit_done(name, leg["qty"], self.ex.fill_price(leg["stop_id"]) or leg["sl"], "STOP (exchange)")

    def _close(self, name, reason):
        leg = self.state["legs"][name]
        st = self.ex.order_state(leg["stop_id"])
        if st == "filled":                                          # stop beat us to it
            self._stopped(name)
            return
        if st == "open":
            try:
                self.ex.cancel(leg["stop_id"])
            except Exception as e:
                if self.ex.order_state(leg["stop_id"]) == "filled":
                    self._stopped(name)
                    return
                # a live stop left behind could later open a position by itself: stop and ask a human
                self._safe(f"could not cancel stop {leg['stop_id']} of leg {name}: {e}")
                return
            if self.ex.order_state(leg["stop_id"]) == "filled":     # filled while cancelling
                self._stopped(name)
                return
        qty, px = self.ex.market(-leg["dir"], leg["qty"], f"v3{name}x{int(time.time())}")
        self._exit_done(name, qty, px, reason)

    def _open(self, name, want, price, now):
        if self.state["safe_mode"]:
            log.warning("leg %s signal skipped: safe mode (%s)", name, self.state["safe_reason"]); return
        if os.path.exists(self.cfg["kill_file"]):
            log.warning("leg %s signal skipped: kill file %s present", name, self.cfg["kill_file"]); return
        if self._daily_loss_hit():
            log.warning("leg %s signal skipped: daily loss limit reached", name); return
        if (price - want.sl) * want.dir <= 0:
            log.warning("leg %s signal skipped: price %.1f already beyond stop %.1f", name, price, want.sl); return
        qty, eq = self._size(price, want.sl)
        if qty < 1:
            log.warning("leg %s signal skipped: size < 1 contract (equity %.2f)", name, eq); return
        tag = f"v3{name}{int(want.signal_time.timestamp())}"
        filled, px = self.ex.market(want.dir, qty, tag + "e")
        if filled < 1:
            log.error("leg %s entry not filled", name); return
        sl = round_stop(want.sl, self.ex.tick, want.dir)
        leg = dict(dir=int(want.dir), qty=int(filled), entry=float(px or price), sl=float(sl), stop_id=None, signal_time=str(want.signal_time))
        self.state["legs"][name] = leg
        self._trade_log(time=now, mode=self.mode, leg=name, action="ENTRY", qty=filled,
                        side="buy" if want.dir > 0 else "sell", price=leg["entry"], stop=sl, reason="signal")
        try:
            leg["stop_id"] = self.ex.stop(-want.dir, filled, sl, tag + "s")
        except Exception as e:                                       # never hold an unprotected position
            log.error("leg %s stop order failed (%s) - closing the position", name, e)
            leg["stop_id"] = "none"
            self._close(name, "stop order failed")
            return
        log.info("leg %s OPEN %s %d @ %s, stop %.1f", name, "LONG" if want.dir > 0 else "SHORT", filled, px, sl)

    def _trail(self, name, want):
        leg = self.state["legs"][name]
        new = round_stop(want.sl, self.ex.tick, leg["dir"])
        if (new - leg["sl"]) * leg["dir"] >= self.ex.tick:              # only ever tighten
            try:
                leg["stop_id"] = self.ex.edit_stop(leg["stop_id"], new)
            except Exception as e:
                log.warning("edit of leg %s stop failed (%s) - replacing", name, e)
                try:
                    old = leg["stop_id"]
                    leg["stop_id"] = self.ex.stop(-leg["dir"], leg["qty"], new, f"v3{name}t{int(time.time())}")
                    self.ex.cancel(old)
                except Exception as e2:
                    log.error("could not move leg %s stop (%s); old stop %.1f stays", name, e2, leg["sl"])
                    return
            log.info("leg %s stop moved %.1f -> %.1f", name, leg["sl"], new)
            leg["sl"] = new

    def _daily_loss_hit(self):
        eq = self.ex.balance()
        day = pd.Timestamp.now("UTC").strftime("%Y-%m-%d")
        if self.state["day"] != day:
            self.state.update(day=day, day_start_equity=eq)
        return eq < self.state["day_start_equity"] * (1 - self.cfg["daily_loss_limit"])

    # ------------------------------------------------------------------ cycle
    def cycle(self, df15):
        desired, now = (evaluate_v4 if "C" in self.legs else evaluate)(df15)
        self.now, self.desired = now, desired
        price = float(df15.close.iloc[-1])
        self.reconcile()
        if self.state["last_decision"] and pd.Timestamp(self.state["last_decision"]) >= now:
            log.info("candle %s already processed", now); return
        if self.state["safe_mode"]:
            log.warning("safe mode (%s): monitoring only, no orders", self.state["safe_reason"])
        else:
            grace = pd.Timedelta(minutes=self.cfg["entry_grace_minutes"])
            for name in self.legs:                                           # exits first
                leg, want = self.state["legs"][name], desired[name]
                if leg and (not want or str(want.signal_time) != leg["signal_time"]):
                    self._close(name, "strategy exit")
            for name in self.legs:
                leg, want = self.state["legs"][name], desired[name]
                if not leg and want and now - want.signal_time <= grace:
                    self._open(name, want, price, now)
                elif leg and want and name in ("B", "C"):
                    self._trail(name, want)
            self.reconcile()
        self.state["last_decision"] = str(now)
        legs = {k: (f"{'L' if v['dir'] > 0 else 'S'}{v['qty']}@{v['entry']} sl {v['sl']}" if v else "flat")
                for k, v in self.state["legs"].items()}
        log.info("candle %s close %.1f | equity %.2f | position %d | %s", now, price, self.ex.balance(),
                 self.ex.position(), " | ".join(f"{k}: {v}" for k, v in legs.items()))

    def flatten(self):
        for name in self.legs:
            if self.state["legs"][name]:
                self._close(name, "manual flatten")
        rest = self.ex.position()
        if rest:
            self.ex.market(-1 if rest > 0 else 1, abs(rest), f"v3flat{int(time.time())}")
        log.info("flattened; position now %d", self.ex.position())
