"""Order execution back-ends with one interface: PaperExchange (dry run) and DeltaExchange (live).

Sizes are in CONTRACTS (BTCUSD: 1 contract = 0.001 BTC). Directions: +1 buy/long, -1 sell/short.
order_state() returns one of: "open", "filled", "cancelled", "unknown".
"""
import logging
import math
import time

from delta_client import DeltaError

log = logging.getLogger("exec")


def round_stop(price, tick, d_leg):
    """Stop for a LONG leg (sell stop, below price) rounds down; for a SHORT leg (buy stop) rounds up."""
    return math.floor(price / tick) * tick if d_leg > 0 else math.ceil(price / tick) * tick


class PaperExchange:
    """Simulated exchange. Market orders fill at the last close (+slippage); stops trigger on candle high/low."""

    def __init__(self, balance=10_000.0, contract_value=0.001, tick=0.5, fee=0.0005, slip=0.0001):
        self.cash, self.cv, self.tick, self.fee, self.slip = balance, contract_value, tick, fee, slip
        self.pos, self.avg, self.last = 0, 0.0, None
        self.orders, self._n = {}, 0

    # state for persistence across restarts
    def dump(self):
        return dict(cash=self.cash, pos=self.pos, avg=self.avg, orders=self.orders, n=self._n, last=self.last)

    def load(self, d):
        if d:
            self.cash, self.pos, self.avg, self.orders, self._n = d["cash"], d["pos"], d["avg"], d["orders"], d["n"]
            self.last = d.get("last")

    def _fill(self, d, qty, px):
        """Apply a fill of qty contracts in direction d at px to the netted position; realise P&L on reductions."""
        self.cash -= qty * self.cv * px * self.fee
        signed = d * qty
        if self.pos == 0 or (self.pos > 0) == (signed > 0):                    # open / add
            new = self.pos + signed
            self.avg = (self.avg * abs(self.pos) + px * qty) / abs(new)
            self.pos = new
            return
        close = min(qty, abs(self.pos))                                       # reduce (maybe flip)
        self.cash += close * self.cv * (px - self.avg) * (1 if self.pos > 0 else -1)
        rest = qty - close
        self.pos += d * close
        if self.pos == 0:
            self.avg = 0.0
        if rest:
            self.pos, self.avg = d * rest, px

    def on_candle(self, o, h, l, c):
        """Called once per new closed candle: trigger stops, then mark the price."""
        for oid, od in list(self.orders.items()):
            if od["state"] != "open":
                continue
            hit = l <= od["stop"] if od["d"] < 0 else h >= od["stop"]
            if hit:
                gap = (o < od["stop"]) if od["d"] < 0 else (o > od["stop"])
                px = (o if gap else od["stop"]) * (1 + od["d"] * self.slip)
                self._fill(od["d"], od["qty"], px)
                od.update(state="filled", fill_price=px)
                log.info("[paper] stop %s triggered: %s %d @ %.1f", oid, "buy" if od["d"] > 0 else "sell", od["qty"], px)
        self.last = c

    def balance(self):
        upnl = self.pos * self.cv * ((self.last or self.avg) - self.avg) if self.pos else 0.0
        return self.cash + upnl

    def position(self):
        return self.pos

    def market(self, d, qty, coid):
        px = self.last * (1 + d * self.slip)
        self._fill(d, qty, px)
        return qty, px

    def stop(self, d, qty, stop_price, coid):
        self._n += 1
        oid = f"P{self._n}"
        self.orders[oid] = dict(d=d, qty=qty, stop=stop_price, state="open", coid=coid)
        return oid

    def edit_stop(self, oid, stop_price):
        self.orders[oid]["stop"] = stop_price
        return oid

    def cancel(self, oid):
        if oid in self.orders and self.orders[oid]["state"] == "open":
            self.orders[oid]["state"] = "cancelled"

    def order_state(self, oid):
        return self.orders.get(oid, {}).get("state", "unknown")

    def fill_price(self, oid):
        return self.orders.get(oid, {}).get("fill_price")


class DeltaExchange:
    """Live Delta Exchange India execution."""

    def __init__(self, client, symbol, leverage=None):
        self.c, self.symbol = client, symbol
        p = client.product(symbol)
        self.pid = p["id"]
        self.cv = float(p["contract_value"])
        self.tick = float(p["tick_size"])
        self.settle = (p.get("settling_asset") or {}).get("symbol", "USD")
        if p.get("state") not in (None, "live"):
            raise DeltaError(f"product {symbol} not live (state={p.get('state')})")
        if leverage:
            try:
                self.c.set_leverage(self.pid, leverage)
            except DeltaError as e:
                log.warning("could not set leverage %s: %s", leverage, e)

    def balance(self):
        for b in self.c.balances():
            sym = b.get("asset_symbol") or (b.get("asset") or {}).get("symbol")
            if sym == self.settle:
                return float(b.get("balance", 0)) + float(b.get("unrealized_pnl", 0) or 0)
        raise DeltaError(f"no {self.settle} wallet balance found")

    def position(self):
        p = self.c.position(self.pid)
        if isinstance(p, list):
            p = next((x for x in p if x.get("product_id") == self.pid), {})
        return int(p.get("size", 0) or 0)

    def _place(self, body):
        """POST an order; on a network error, look it up by client_order_id so we never double-send."""
        try:
            return self.c.place_order(body)
        except DeltaError as e:
            if e.status not in (None, 429) and (e.status or 0) < 500:
                raise                                                         # a real rejection (4xx)
            log.warning("order POST uncertain (%s) - checking by client_order_id", e)
            time.sleep(2)
            try:
                return self.c.get_order_by_client_id(body["client_order_id"])
            except DeltaError:
                raise e from None

    def market(self, d, qty, coid):
        o = self._place(dict(product_id=self.pid, size=int(qty), side="buy" if d > 0 else "sell",
                             order_type="market_order", client_order_id=coid))
        for _ in range(10):                                                   # wait for the fill to settle
            if o.get("state") in ("closed", "cancelled"):
                break
            time.sleep(1)
            o = self.c.get_order(o["id"])
        filled = int(o.get("size", qty)) - int(o.get("unfilled_size", 0) or 0)
        px = float(o.get("average_fill_price") or 0) or None
        return filled, px

    def stop(self, d, qty, stop_price, coid):
        o = self._place(dict(product_id=self.pid, size=int(qty), side="buy" if d > 0 else "sell",
                             order_type="market_order", stop_order_type="stop_loss_order",
                             stop_price=f"{stop_price:.1f}", stop_trigger_method="last_traded_price",
                             reduce_only=False, client_order_id=coid))
        if o.get("state") in ("cancelled", "rejected"):
            raise DeltaError(f"stop order rejected: {o}")
        return o["id"]

    def edit_stop(self, oid, stop_price):
        o = self.c.edit_order(dict(id=oid, product_id=self.pid, stop_price=f"{stop_price:.1f}"))
        return o.get("id", oid)

    def cancel(self, oid):
        try:
            self.c.cancel_order(oid, self.pid)
        except DeltaError as e:
            if self.order_state(oid) in ("filled", "cancelled"):
                return                                                        # already gone: fine
            raise e

    def order_state(self, oid):
        try:
            o = self.c.get_order(oid)
        except DeltaError:
            return "unknown"
        st = o.get("state")
        if st in ("open", "pending"):
            return "open"
        if st == "closed":
            return "filled" if int(o.get("unfilled_size", 0) or 0) == 0 else "cancelled"
        if st == "cancelled":
            return "filled" if int(o.get("size", 0)) - int(o.get("unfilled_size", 0) or 0) > 0 else "cancelled"
        return "unknown"

    def fill_price(self, oid):
        try:
            return float(self.c.get_order(oid).get("average_fill_price") or 0) or None
        except DeltaError:
            return None
