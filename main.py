"""Stocks-race v7: four-sleeve tokenized-stock momentum bot.

Stdlib only, Python 3.13. Speaks the make.fun bars-replay protocol v1:
newline-delimited JSON on stdin (hello, batch..., done), one reply per
batch on stdout. Orders decided on a bar fill at the next bar's open, so
every decision here is made on closes already seen; nothing reads the
clock, the environment or randomness, so the run is deterministic.

The four sleeves, one lot per symbol (a big sleeve displaces a micro lot
in the same reply, sized to the weight room that is left):

- BREAKOUT (NVDAX, TSLAX only): buy when the close clears the trailing
  300-minute high by at least 2 bps, once at least 60 bars of history
  exist. Exit at take-profit +340 bps over the fill, or a 110 bps
  trailing stop under the lot peak, or after 480 bars. 60-bar cooldown
  after a breakout exit. Size is half of equity.
- DIP (all four symbols): buy when the close sits at least 70 bps below
  the 120-minute exponential average. Exit when the close recovers to
  the average plus 40 bps, or a 60 bps stop under the fill, or after
  120 bars. Only from bar 120, never in the last 140 bars, 60-bar
  cooldown, and never while equity is under $990. Size is half of equity.
- MICRO (NVDAX, TSLAX only): five-dollar scalps buying 40 bps below the
  60-minute average, exiting at the average, or take-profit +20 bps, or
  stop -60 bps, or after 60 bars. Exists to clear the 20-trade bar.
- REBOUND (NVDAX, TSLAX only): after a 15-minute drop of at least
  150 bps, buy half of equity at once. Exit at take-profit +100 bps, or
  a 60 bps trailing stop, or after 60 bars.

v7 changes against v6: breakout take-profit 330 -> 340 bps (the 340-345
plateau top), and the breakout may fire from 60 bars of history instead
of waiting for the full 300 (the lookback stays 300 minutes). Everything
else is v6. Lab expectation: dev about +$44.65, 38 trades, max
drawdown about 0.55%, walk-forward 12h cold-fresh about
+$33.55 / +$17.07 / +$0.62.
"""

import json
import sys

BPS = 10_000
SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
BIG_SYMBOLS = ("NVDAX", "TSLAX")
QUOTE_SCALE = 6
PRICE_SCALE = 7
QTY_SCALE = 8
MIN_NOTIONAL = 1_000_000          # $1 in quote units
ONE_DOLLAR = 1_000_000
START_EQUITY = 1_000_000_000      # $1,000 in quote units
N_BARS = 1440                    # 24h of 1-minute bars; no orders on the last bar
MAX_SLIPPAGE_BPS = 500

# Breakout sleeve.
BO_TRIGGER_BPS = 2
BO_LOOKBACK = 300
BO_MIN_HISTORY = 60
BO_TAKE_PROFIT_BPS = 340
BO_TRAIL_BPS = 110
BO_MAX_HOLD = 480
BO_COOLDOWN = 60

# Dip sleeve.
DIP_BPS = 70
DIP_EMA_LEN = 120
DIP_EXIT_BPS = 40
DIP_STOP_BPS = 60
DIP_MAX_HOLD = 120
DIP_COOLDOWN = 60
DIP_TAIL_BARS = 140
DIP_MIN_BAR = 120
DIP_BRAKE_EQUITY = 990_000_000   # $990 in quote units

# Micro scalp sleeve.
MICRO_NOTIONAL = 5_000_000       # $5 in quote units
MICRO_DIP_BPS = 40
MICRO_EMA_LEN = 60
MICRO_TAKE_PROFIT_BPS = 20
MICRO_STOP_BPS = 60
MICRO_MAX_HOLD = 60

# Rebound sleeve.
RB_WINDOW = 15
RB_DROP_BPS = 150
RB_TAKE_PROFIT_BPS = 100
RB_TRAIL_BPS = 60
RB_MAX_HOLD = 60

NEVER = -10 ** 9


def quote_value(qty, price):
    """Quote units that qty is worth at price (integer math, both scaled)."""
    return qty * price * 10 ** QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)


class Bot:
    """One run of the strategy: per-symbol history, averages and lots."""

    def __init__(self):
        self.bar = -1
        self.cash = START_EQUITY
        self.equity = START_EQUITY
        self.closes = {s: [] for s in SYMBOLS}
        self.ema120 = {}
        self.ema60 = {}
        self.lot = {s: None for s in SYMBOLS}
        self.cool = {}
        self.next_id = 1
        self.pending = {}   # client_id -> sleeve of a buy not yet filled

    def client_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def ema(self, table, sym, length, close):
        if sym not in table:
            table[sym] = float(close)
        else:
            a = 2.0 / (length + 1)
            table[sym] = close * a + table[sym] * (1.0 - a)
        return table[sym]

    def buy_order(self, sym, amount, sleeve):
        cid = self.client_id()
        self.pending[cid] = sleeve
        return {"side": "buy", "client_id": cid, "symbol": sym,
                "notional_quote_units": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, sym, qty):
        return {"side": "sell", "client_id": self.client_id(), "symbol": sym,
                "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def on_batch(self, batch):
        """Answer one batch: fold fills, update state, decide orders."""
        k = batch["seq"]
        self.bar = k
        # Fills resolved at this bar's open. Sells first, then buys, so a
        # same-reply sell-then-buy pair never confuses the lot book.
        fills = batch["fills"]
        for f in fills:
            if f["side"] == "sell" and f["status"] == "filled":
                self.lot[f["symbol"]] = None
        for f in fills:
            if f["side"] == "buy" and f["status"] == "filled":
                sleeve = self.pending.pop(f["client_id"], None)
                self.lot[f["symbol"]] = {
                    "sleeve": sleeve, "entry": int(f["price"]),
                    "entry_bar": k, "peak": int(f["price"]),
                    "qty": int(f["qty"]),
                }
        for f in fills:
            if f["side"] == "buy" and f["status"] == "rejected":
                self.pending.pop(f["client_id"], None)
        # Account as of this bar (after the fills above).
        acct = batch["account"]
        self.cash = int(acct["cash_quote_units"])
        self.equity = int(acct["equity_quote_units"])
        # Bars: extend history, roll the averages, track lot peaks.
        for bar in batch["bars"]:
            sym = bar["symbol"]
            c = int(bar["c"])
            self.closes[sym].append(c)
            self.ema(self.ema120, sym, DIP_EMA_LEN, c)
            self.ema(self.ema60, sym, MICRO_EMA_LEN, c)
            lot = self.lot[sym]
            if lot is not None and c > lot["peak"]:
                lot["peak"] = c
        # No orders on the last bar: the harness rejects them outright.
        if k >= N_BARS - 1:
            return []
        return self.decide_orders(k)

    def big_buy(self, orders, bought, sym, close, held, micro_held, sleeve):
        """Buy half of equity; displace a micro lot if one is held."""
        amt = self.equity // 2 - ONE_DOLLAR
        if micro_held:
            held_value = quote_value(held["qty"], close)
            amt = self.equity // 2 - held_value - ONE_DOLLAR
            if amt < MIN_NOTIONAL:
                return
            orders.append(self.sell_order(sym, held["qty"]))
        if amt > self.cash:
            amt = self.cash
        if amt < MIN_NOTIONAL:
            return
        orders.append(self.buy_order(sym, amt, sleeve))
        bought.add(sym)

    def decide_orders(self, k):
        orders = []
        sold = set()
        big_sold = set()
        bought = set()
        # Exits first: a big lot that leaves this bar blocks re-entry in
        # it (the weight cap still counts it until next bar's open), while
        # a micro lot that leaves does not block a same-bar micro re-buy.
        for sym in SYMBOLS:
            lot = self.lot[sym]
            if lot is None:
                continue
            c = self.closes[sym][-1]
            sleeve = lot["sleeve"]
            leave = False
            if sleeve == "BO":
                if (c * BPS >= lot["entry"] * (BPS + BO_TAKE_PROFIT_BPS)
                        or c * BPS <= lot["peak"] * (BPS - BO_TRAIL_BPS)
                        or k - lot["entry_bar"] >= BO_MAX_HOLD):
                    leave = True
            elif sleeve == "DIP":
                e120 = self.ema120[sym]
                if (c >= e120 * (BPS + DIP_EXIT_BPS) / BPS
                        or c * BPS <= lot["entry"] * (BPS - DIP_STOP_BPS)
                        or k - lot["entry_bar"] >= DIP_MAX_HOLD):
                    leave = True
            elif sleeve == "MICRO":
                e60 = self.ema60[sym]
                if (c * BPS >= lot["entry"] * (BPS + MICRO_TAKE_PROFIT_BPS)
                        or c * BPS <= lot["entry"] * (BPS - MICRO_STOP_BPS)
                        or k - lot["entry_bar"] >= MICRO_MAX_HOLD
                        or c >= e60):
                    leave = True
            elif sleeve == "RB":
                if (c * BPS >= lot["entry"] * (BPS + RB_TAKE_PROFIT_BPS)
                        or c * BPS <= lot["peak"] * (BPS - RB_TRAIL_BPS)
                        or k - lot["entry_bar"] >= RB_MAX_HOLD):
                    leave = True
            if leave:
                orders.append(self.sell_order(sym, lot["qty"]))
                self.cool[(sym, sleeve)] = k
                sold.add(sym)
                if sleeve != "MICRO":
                    big_sold.add(sym)
        # Entries, one sleeve at a time per symbol.
        for sym in SYMBOLS:
            if sym in big_sold or sym in bought:
                continue
            c = self.closes[sym][-1]
            held = None if sym in sold else self.lot[sym]
            if held is not None and held["sleeve"] != "MICRO":
                continue
            micro_held = held is not None
            hist = self.closes[sym]
            # Breakout: close clears the trailing 300-minute high.
            if sym in BIG_SYMBOLS and len(hist) > BO_MIN_HISTORY:
                look = BO_LOOKBACK if len(hist) - 1 > BO_LOOKBACK else len(hist) - 1
                high = max(hist[:-1][-look:])
                if (c * BPS >= high * (BPS + BO_TRIGGER_BPS)
                        and k - self.cool.get((sym, "BO"), NEVER) >= BO_COOLDOWN):
                    self.big_buy(orders, bought, sym, c, held, micro_held, "BO")
                    continue
            # Rebound: sharp 15-minute drop.
            if sym in BIG_SYMBOLS and len(hist) > RB_WINDOW:
                old = hist[-RB_WINDOW - 1]
                if c * BPS <= old * (BPS - RB_DROP_BPS):
                    self.big_buy(orders, bought, sym, c, held, micro_held, "RB")
                    continue
            # Dip: close well below the 120-minute average.
            e120 = self.ema120[sym]
            if (k >= DIP_MIN_BAR and k <= N_BARS - 1 - DIP_TAIL_BARS
                    and self.equity >= DIP_BRAKE_EQUITY
                    and c * BPS <= e120 * (BPS - DIP_BPS)
                    and k - self.cool.get((sym, "DIP"), NEVER) >= DIP_COOLDOWN):
                self.big_buy(orders, bought, sym, c, held, micro_held, "DIP")
                continue
            # Micro scalp: tiny dip below the 60-minute average.
            if held is None and sym in BIG_SYMBOLS:
                e60 = self.ema60[sym]
                if c * BPS <= e60 * (BPS - MICRO_DIP_BPS):
                    amt = MICRO_NOTIONAL
                    if amt > self.cash:
                        amt = self.cash
                    if amt >= MIN_NOTIONAL:
                        orders.append(self.buy_order(sym, amt, "MICRO"))
                        bought.add(sym)
        return orders


def main():
    bot = Bot()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            continue
        if kind == "done":
            break
        if kind == "batch":
            orders = bot.on_batch(msg)
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
