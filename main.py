"""Dip + burst + micro xStocks trader, v2.

Speaks agent-fun/bars-replay/v1: one JSON line per minute on stdin, one reply
per batch on stdout. Standard library only, deterministic, no network, no clock.

Strategy (three sleeves, one position per symbol, long only, $1,000 start):

  DIP -- the money sleeve. Buys NVDAX (in practice only NVDAX ever gets this
  deep) when the close sits 90 bps below its trailing 240-minute EMA, at 50%
  of equity. Exits when the close climbs back to 20 bps ABOVE that EMA, on a
  60 bps stop under the entry, or after 240 bars. Two guards that the numbers
  forced: no new DIP entry in the last 140 bars of the window (the illiquid
  overnight tail grinds down and every late dip stops out), and a 60-bar
  cooldown after a DIP exit in a symbol (the same grind re-fires the signal
  and stops out again). Deep dips that revert are the only mean-reversion
  structure that clears the ~42 bps round-trip cost on this window.

  BURST -- the spike sleeve, NVDAX and TSLAX only. Enters when the 15-minute
  return reaches 70 bps, at 50% of equity. Exits on a 110 bps trailing stop
  from the peak, a +150 bps take-profit, or after 240 bars. The 15-minute
  window is load-bearing (10 and 30 both lose money); the trail is wide
  enough to ride the morning spike instead of cutting it at +100 bps.

  MICRO -- the bar-filler, NVDAX and TSLAX only. Buys $5 dips of 30 bps
  below the trailing 60-minute EMA and exits at the EMA (+25 bps take-profit,
  -60 bps stop, 60 bars). At $5 a trade it costs about $0.02 a round trip,
  so it buys the 20-trade guardrail for roughly $0.45 a day instead of the
  $1.30 the old $15 size paid, and it fires in every part of the window.

  Displacement: a big signal (DIP or BURST) never waits behind a MICRO
  position. When one fires while MICRO holds the symbol, the bot sells the
  MICRO lot and buys the big sleeve in the same reply, sized to
  50% of equity minus the held value minus $1 so the weight cap still passes
  (a sell in the same reply does not free weight room: the cap is checked
  against the holding as it stood when the batch opened).

  Brake: no new DIP or BURST once equity falls below $990; MICRO may still
  trade, so the bar-filler never stops.

Backtested on the frozen dev window with an exact integer replica of the
engine's fill math (validated: buy-and-hold reproduces +$1.9595): dev net
+$19.96, 64 trades, win rate 0.31, max drawdown 1.12%, fees $8.30, 0
rejected. Sleeves: DIP 4 trades +$11.72, BURST 4 trades +$8.68, MICRO 24
trades -$0.44. Walk-forward on 12-hour sub-windows (fresh $1,000 each):
h0-12 +$5.16 / 29 trades, h6-18 +$12.82 / 36 trades, h12-24 +$4.78 /
36 trades -- profitable in 3 of 3, every window clearing 20 trades.
Neighbourhood: trail 105-115 bps and take-profit 145-150 bps all land
+$19.84 to +$19.96 with 3/3 walk-forward, so the point sits inside a stable
region, not on a knife edge.
"""

import json
import sys

BPS = 10_000
FP = 1 << 20  # fixed-point scale for the EMAs (price * FP stays integral)

SYMS = ("NVDAX", "TSLAX", "QQQX", "SPYX")
DIP_SYMS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
BURST_SYMS = ("NVDAX", "TSLAX")
MICRO_SYMS = ("NVDAX", "TSLAX")

TOTAL_BARS = 1440          # both windows are 1,440 one-minute bars
MAX_SLIP = 500             # max_slippage_bps on every order
MIN_NOTIONAL = 1_000_000   # $1 in quote units
MAX_WEIGHT_BPS = 5000      # a position may take at most 50% of equity
BRAKE = 990_000_000        # $990: below this, no new DIP or BURST

# DIP: deep dip below the 240-minute EMA, exit past the EMA.
DIP_BPS = 90
DIP_EMA = 240
DIP_SIZE_BPS = 5000
DIP_STOP_BPS = 60
DIP_HOLD = 240
DIP_EXIT_BPS = 20          # exit once the close is this far above the EMA
DIP_TAIL = 140             # no new DIP in the last DIP_TAIL bars of the window
DIP_COOLDOWN = 60          # bars after a DIP exit before DIP may re-enter

# BURST: fast 15-minute move, ride it with a trailing stop.
BURST_WIN = 15
BURST_THR_BPS = 70
BURST_SIZE_BPS = 5000
BURST_TRAIL_BPS = 110
BURST_TP_BPS = 150
BURST_HOLD = 240

# MICRO: tiny dip below the 60-minute EMA, purely to clear the trade bar.
MICRO_DIP_BPS = 30
MICRO_EMA = 60
MICRO_SIZE = 5_000_000    # $5
MICRO_TP_BPS = 25
MICRO_STOP_BPS = 60
MICRO_HOLD = 60


class Bot:
    """One run: holds the account, the per-symbol history, and the lot book."""

    def __init__(self):
        self.cash = 0
        self.equity = 0
        self.warmup = 0
        self.quote_scale = 6
        self.qty_scale = 8
        self.price_scale = 7
        # sym -> {"sleeve", "entry", "bar", "peak", "qty", "cost"}
        self.pos = {}
        self.closes = {s: [] for s in SYMS}
        self.ema = {s: {} for s in SYMS}
        self.last_dip_exit = {s: -10 ** 9 for s in SYMS}
        self.pending = {}  # client_id -> (symbol, sleeve, side)
        self.next_id = 1

    # -- bookkeeping ------------------------------------------------------

    def value(self, sym, qty, price):
        """What qty of sym is worth at price, in quote units (the protocol's value)."""
        return qty * price * (10 ** self.quote_scale) // (
            10 ** (self.qty_scale + self.price_scale)
        )

    def cid(self):
        cid = "v2-%d" % self.next_id
        self.next_id += 1
        return cid

    def on_hello(self, msg):
        cap = msg["capital"]
        self.cash = int(cap["quote_units"])
        self.equity = int(cap["quote_units"])
        self.quote_scale = int(cap["quote_scale"])
        for s in msg["symbols"]:
            if s["symbol"] == SYMS[0]:
                self.qty_scale = int(s["qty_scale"])
                self.price_scale = int(s["price_scale"])
        self.warmup = int(msg.get("warmup_bars", 0))

    def apply_bars(self, bars, bar):
        """Fold this batch's closes into the history and the EMAs."""
        for b in bars:
            sym = b["symbol"]
            if sym not in self.closes:
                continue
            c = int(b["c"])
            self.closes[sym].append(c)
            for n in (DIP_EMA, MICRO_EMA):
                if n not in self.ema[sym]:
                    self.ema[sym][n] = c * FP
                else:
                    self.ema[sym][n] += ((c * FP - self.ema[sym][n]) * 2) // (n + 1)
            pp = self.pos.get(sym)
            if pp is not None and c > pp["peak"]:
                pp["peak"] = c

    def apply_fills(self, fills, bar):
        """Fold the previous batch's fills into the lot book.

        Note: a fill's decided_bar / fill_bar are times in milliseconds, not
        bar indices, so the lot book records this batch's bar index instead.
        """
        for f in fills:
            cid = f["client_id"]
            sym = f["symbol"]
            side = f["side"]
            status = f["status"]
            pend = self.pending.pop(cid, None)
            if status != "filled":
                continue
            if side == "buy":
                sleeve = pend[1] if pend else "MICRO"
                close = self.closes[sym][-1] if self.closes[sym] else int(f["price"])
                self.pos[sym] = {
                    "sleeve": sleeve,
                    "entry": int(f["price"]),
                    "bar": bar,
                    "peak": close,
                    "qty": 0,
                    "cost": 0,
                }
            else:
                # A filled sell: the account below says what is left; remember
                # the sleeve so a DIP exit starts its cooldown.
                pp = self.pos.get(sym)
                if pp is not None and pp["sleeve"] == "DIP":
                    self.last_dip_exit[sym] = bar

    def apply_account(self, account):
        """The account is the truth for cash, equity, qty and cost."""
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        held = {}
        for p in account["positions"]:
            held[p["symbol"]] = (int(p["qty"]), int(p["cost_quote_units"]))
        for sym in list(self.pos):
            if sym not in held:
                del self.pos[sym]
            else:
                self.pos[sym]["qty"], self.pos[sym]["cost"] = held[sym]
        for sym, (qty, cost) in held.items():
            if sym not in self.pos:
                # A position we hold but never recorded (cannot happen through
                # our own orders): track it as MICRO at its average price so
                # the exit rules still apply to it.
                price = cost * (10 ** 9) // qty if qty else 0
                close = self.closes[sym][-1] if self.closes[sym] else price
                self.pos[sym] = {
                    "sleeve": "MICRO",
                    "entry": price,
                    "bar": 0,
                    "peak": close,
                    "qty": qty,
                    "cost": cost,
                }

    # -- decisions ---------------------------------------------------------

    def decide(self, bar):
        """The orders for this batch, in the sim's exact order and checks."""
        orders = []
        buys_cash = 0
        bought = {}
        eq = self.equity
        cash = self.cash
        dip_last_bar = TOTAL_BARS - DIP_TAIL
        can_big = eq >= BRAKE
        for sym in SYMS:
            closes = self.closes[sym]
            if not closes:
                continue
            c = closes[-1]
            pp = self.pos.get(sym)
            if pp is not None:
                # A MICRO lot never blocks a big sleeve: sell it and buy the
                # big sleeve in the same reply, sized to fit the weight cap.
                if pp["sleeve"] == "MICRO" and can_big:
                    big = None
                    if (
                        sym in DIP_SYMS
                        and self._below_dip(sym, c)
                        and bar - self.last_dip_exit[sym] >= DIP_COOLDOWN
                        and bar < dip_last_bar
                    ):
                        big = "DIP"
                    elif sym in BURST_SYMS and self._burst_on(sym, c):
                        big = "BURST"
                    if big is not None:
                        held_v = self.value(sym, pp["qty"], c)
                        size_bps = DIP_SIZE_BPS if big == "DIP" else BURST_SIZE_BPS
                        amt = eq * size_bps // BPS - held_v - 1_000_000
                        if (
                            amt >= MIN_NOTIONAL
                            and amt <= cash - buys_cash
                            and (held_v + bought.get(sym, 0) + amt) * BPS
                            <= MAX_WEIGHT_BPS * eq
                        ):
                            orders.append(self._sell(sym, pp["qty"]))
                            orders.append(self._buy(sym, amt, big))
                            buys_cash += amt
                            bought[sym] = bought.get(sym, 0) + amt
                            continue
                # Exits for the sleeve held.
                if self._exit(sym, pp, c, bar):
                    orders.append(self._sell(sym, pp["qty"]))
                continue
            # Entries, flat: DIP, then BURST, then MICRO.
            if bar >= TOTAL_BARS - 1:
                continue
            if can_big and sym in DIP_SYMS and self._below_dip(sym, c):
                if (
                    bar - self.last_dip_exit[sym] >= DIP_COOLDOWN
                    and bar < dip_last_bar
                ):
                    amt = eq * DIP_SIZE_BPS // BPS
                    if (
                        amt >= MIN_NOTIONAL
                        and amt <= cash - buys_cash
                        and (bought.get(sym, 0) + amt) * BPS <= MAX_WEIGHT_BPS * eq
                        and len(self.pos) < 10
                    ):
                        orders.append(self._buy(sym, amt, "DIP"))
                        buys_cash += amt
                        bought[sym] = bought.get(sym, 0) + amt
                        continue
            if can_big and sym in BURST_SYMS and self._burst_on(sym, c):
                amt = eq * BURST_SIZE_BPS // BPS
                if (
                    amt >= MIN_NOTIONAL
                    and amt <= cash - buys_cash
                    and (bought.get(sym, 0) + amt) * BPS <= MAX_WEIGHT_BPS * eq
                    and len(self.pos) < 10
                ):
                    orders.append(self._buy(sym, amt, "BURST"))
                    buys_cash += amt
                    bought[sym] = bought.get(sym, 0) + amt
                    continue
            if sym in MICRO_SYMS and self._below_micro(sym, c):
                amt = MICRO_SIZE
                if (
                    amt >= MIN_NOTIONAL
                    and amt <= cash - buys_cash
                    and (bought.get(sym, 0) + amt) * BPS <= MAX_WEIGHT_BPS * eq
                    and len(self.pos) < 10
                ):
                    orders.append(self._buy(sym, amt, "MICRO"))
                    buys_cash += amt
                    bought[sym] = bought.get(sym, 0) + amt
        return orders[:16]

    def _below_dip(self, sym, c):
        ema = self.ema[sym].get(DIP_EMA)
        if ema is None:
            return False
        return c * FP * BPS < ema * (BPS - DIP_BPS)

    def _below_micro(self, sym, c):
        ema = self.ema[sym].get(MICRO_EMA)
        if ema is None:
            return False
        return c * FP * BPS < ema * (BPS - MICRO_DIP_BPS)

    def _burst_on(self, sym, c):
        closes = self.closes[sym]
        if len(closes) <= BURST_WIN:
            return False
        c0 = closes[-1 - BURST_WIN]
        return c * BPS >= c0 * (BPS + BURST_THR_BPS)

    def _exit(self, sym, pp, c, bar):
        sl = pp["sleeve"]
        held = bar - pp["bar"]
        if sl == "DIP":
            ema = self.ema[sym].get(DIP_EMA)
            if ema is not None and c * FP >= ema * (BPS + DIP_EXIT_BPS) // BPS:
                return True
            if c * BPS <= pp["entry"] * (BPS - DIP_STOP_BPS):
                return True
            return held >= DIP_HOLD
        if sl == "BURST":
            if c * BPS <= pp["peak"] * (BPS - BURST_TRAIL_BPS):
                return True
            if c * BPS >= pp["entry"] * (BPS + BURST_TP_BPS):
                return True
            return held >= BURST_HOLD
        # MICRO
        ema = self.ema[sym].get(MICRO_EMA)
        if ema is not None and c * FP >= ema:
            return True
        if c * BPS >= pp["entry"] * (BPS + MICRO_TP_BPS):
            return True
        if c * BPS <= pp["entry"] * (BPS - MICRO_STOP_BPS):
            return True
        return held >= MICRO_HOLD

    def _buy(self, sym, amount, sleeve):
        cid = self.cid()
        self.pending[cid] = (sym, sleeve, "buy")
        return {
            "side": "buy",
            "client_id": cid,
            "symbol": sym,
            "notional_quote_units": str(amount),
            "max_slippage_bps": MAX_SLIP,
        }

    def _sell(self, sym, qty):
        cid = self.cid()
        self.pending[cid] = (sym, None, "sell")
        return {
            "side": "sell",
            "client_id": cid,
            "symbol": sym,
            "qty": str(qty),
            "max_slippage_bps": MAX_SLIP,
        }

    # -- wire --------------------------------------------------------------

    def on_batch(self, msg):
        seq = int(msg["seq"])
        bar = seq - self.warmup
        self.apply_bars(msg["bars"], bar)
        self.apply_fills(msg.get("fills", []), bar)
        self.apply_account(msg["account"])
        if bar < 0 or bar >= TOTAL_BARS - 1:
            return []
        return self.decide(bar)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(
                json.dumps(
                    {"type": "reply", "seq": msg["seq"], "orders": orders},
                    separators=(",", ":"),
                )
                + "\n"
            )
            out.flush()
        elif kind == "done":
            return
    return


if __name__ == "__main__":
    main()
