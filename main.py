"""Stocks-race v4: BREAKOUT + DIP + MICRO on xStocks minute bars.

Three sleeves, one position per symbol, long only, $1,000 paper capital.
Orders decided on one bar fill at the next bar's open (1-bar latency);
a full-size round trip costs about 42 bps, so every entry must clear that.

BREAKOUT (NVDAX, TSLAX): enter when the close is at least 5 bps above the
trailing 300-minute (5-hour) high. The long lookback is the point: a 5-hour
high only breaks when a real rally starts, while the choppy midday range
never makes one. Exit at +300 bps take-profit, a 110 bps trailing stop from
the peak since entry, or after 480 bars. 60-bar cooldown after an exit, so
a take-profit exit is never chased straight back in at the same high.
Size 50% of equity.

DIP (NVDAX, TSLAX): enter 70 bps below the 120-bar exponential average;
exit at the average plus 40 bps; stop 60 bps below the entry; give up after
120 bars (a dip that never rebounds is a downtrend, not a dip). No entry in
the last 140 bars, 60-bar cooldown, no entry before bar 120 (the 120-bar
average is not warmed up before then), and no new entry while equity is
below $990. Size 50% of equity. A DIP signal displaces an open MICRO lot
in the same reply.

MICRO (all four symbols): $5 entries 40 bps below the 60-bar exponential
average, exit at +20 bps from the entry or -60 bps stop. This sleeve is
load-bearing for the 20-trade bar: the big sleeves alone make only a
handful of trades. It is near break-even by design and stays at $5.

Everything is a pure function of the bars and fills seen so far: no clock,
no environment, no randomness. Prices are handled in USDC (bar closes are
integers at price_scale 7).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("NVDAX", "TSLAX", "QQQX", "SPYX")
BIG = ("NVDAX", "TSLAX")
TOTAL_BARS = 1440
USD = 1_000_000
MAX_SLIP = 500

BO_LOOKBACK = 300
BO_BREAK_BPS = 5
BO_TP_BPS = 300
BO_TRAIL_BPS = 110
BO_MAXHOLD = 480
BO_COOLDOWN = 60

DIP_EMA = 120
DIP_ENTRY_BPS = 70
DIP_EXIT_BPS = 40
DIP_STOP_BPS = 60
DIP_MAXHOLD = 120
DIP_TAIL = 140
DIP_COOLDOWN = 60
DIP_MIN_BAR = 120
DIP_MIN_EQUITY = 990 * USD

MICRO_EMA = 60
MICRO_DIP_BPS = 40
MICRO_SIZE = 5 * USD
MICRO_TP_BPS = 20
MICRO_STOP_BPS = 60


def _usd(raw_price):
    return int(raw_price) / 10_000_000.0


class Sym:
    """Per-symbol history and open-position record."""

    def __init__(self):
        self.closes = []
        self.ema120 = None
        self.ema60 = None
        self.pos = None  # dict(sleeve, entry, peak, bar)
        self.last_bo_exit = -10 ** 9
        self.last_dip_exit = -10 ** 9


class Bot:
    def __init__(self):
        self.syms = {s: Sym() for s in SYMBOLS}
        self.pending_buy = {}  # client_id -> (symbol, sleeve)

    def on_hello(self, state):
        pass

    def on_batch(self, state, batch):
        if state.warming_up:
            # Warm-up batches build indicator history; any order decided
            # on one is rejected, so send none.
            self._ingest(batch)
            return []
        self._apply_fills(state, batch)
        self._ingest(batch)
        orders = []
        sold = set()
        cash_left = state.cash
        # --- exits first ---
        for s in SYMBOLS:
            sym = self.syms[s]
            if sym.pos is None:
                continue
            if self._exit_reason(state, s):
                holding = state.positions.get(s)
                if holding is not None and holding.qty > 0:
                    orders.append({"side": "sell", "client_id": "s%d-%s" % (state.seq, s),
                                   "symbol": s, "qty": str(holding.qty),
                                   "max_slippage_bps": MAX_SLIP})
                    sold.add(s)
        # --- entries ---
        for s in SYMBOLS:
            if state.seq >= TOTAL_BARS - 1:
                break
            sym = self.syms[s]
            close = state.close(s)
            if close is None:
                continue
            close_usd = _usd(close)
            big = self._big_signal(state, s, close_usd)
            if big is not None:
                sleeve, size = big
                if sym.pos is not None:
                    if sym.pos["sleeve"] == "MICRO" and s not in sold:
                        # displace the micro lot: sell it, buy the big sleeve
                        holding = state.positions.get(s)
                        if holding is not None and holding.qty > 0:
                            orders.append({"side": "sell", "client_id": "s%d-%s" % (state.seq, s),
                                           "symbol": s, "qty": str(holding.qty),
                                           "max_slippage_bps": MAX_SLIP})
                            sold.add(s)
                            size = min(size, cash_left, state.weight_room(s))
                            if size >= USD:
                                cid = "v4-%d-%s" % (state.seq, s)
                                self.pending_buy[cid] = (s, sleeve)
                                orders.append({"side": "buy", "client_id": cid,
                                               "symbol": s, "notional_quote_units": str(size),
                                               "max_slippage_bps": MAX_SLIP})
                                cash_left -= size
                    continue
                if s in sold:
                    continue
                size = min(size, cash_left, state.weight_room(s))
                if size >= USD:
                    cid = "v4-%d-%s" % (state.seq, s)
                    self.pending_buy[cid] = (s, sleeve)
                    orders.append({"side": "buy", "client_id": cid,
                                   "symbol": s, "notional_quote_units": str(size),
                                   "max_slippage_bps": MAX_SLIP})
                    cash_left -= size
                continue
            if sym.pos is None and s not in sold:
                if close_usd <= sym.ema60 * (1 - MICRO_DIP_BPS / 10_000.0):
                    size = min(MICRO_SIZE, cash_left, state.weight_room(s))
                    if size >= USD:
                        cid = "v4-%d-%s" % (state.seq, s)
                        self.pending_buy[cid] = (s, "MICRO")
                        orders.append({"side": "buy", "client_id": cid,
                                       "symbol": s, "notional_quote_units": str(size),
                                       "max_slippage_bps": MAX_SLIP})
                        cash_left -= size
        return orders

    def _ingest(self, batch):
        """Fold a batch's bars into history: closes, EMAs, position peaks."""
        for bar in batch["bars"]:
            s = bar["symbol"]
            if s not in self.syms:
                continue
            sym = self.syms[s]
            c = _usd(bar["c"])
            sym.closes.append(c)
            if sym.ema120 is None:
                sym.ema120 = c
                sym.ema60 = c
            else:
                a120 = 2.0 / (DIP_EMA + 1)
                a60 = 2.0 / (MICRO_EMA + 1)
                sym.ema120 = a120 * c + (1 - a120) * sym.ema120
                sym.ema60 = a60 * c + (1 - a60) * sym.ema60
            if sym.pos is not None and c > sym.pos["peak"]:
                sym.pos["peak"] = c

    def _apply_fills(self, state, batch):
        """Record filled buys (entry price, sleeve, fill bar) and sells
        (cooldowns). fill_bar/decided_bar are millisecond timestamps, not
        bar indices, so the bar index is the current seq."""
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                self.pending_buy.pop(fill.get("client_id", ""), None)
                continue
            s = fill["symbol"]
            if s not in self.syms:
                continue
            cid = fill.get("client_id", "")
            if cid.startswith("_"):
                continue
            sym = self.syms[s]
            if fill["side"] == "buy":
                sleeve = self.pending_buy.pop(cid, (s, "MICRO"))[1]
                price = _usd(fill["price"])
                sym.pos = {"sleeve": sleeve, "entry": price, "peak": price,
                           "bar": state.seq}
            else:
                if sym.pos is not None:
                    if sym.pos["sleeve"] == "BO":
                        sym.last_bo_exit = state.seq
                    elif sym.pos["sleeve"] == "DIP":
                        sym.last_dip_exit = state.seq
                    sym.pos = None

    def _exit_reason(self, state, s):
        sym = self.syms[s]
        pos = sym.pos
        raw_close = state.close(s)
        if raw_close is None:
            return None
        close = _usd(raw_close)
        seq = state.seq
        if pos["sleeve"] == "BO":
            if close >= pos["entry"] * (1 + BO_TP_BPS / 10_000.0):
                return "bo_tp"
            if close <= pos["peak"] * (1 - BO_TRAIL_BPS / 10_000.0):
                return "bo_trail"
            if seq - pos["bar"] >= BO_MAXHOLD:
                return "bo_time"
        elif pos["sleeve"] == "DIP":
            if close >= sym.ema120 * (1 + DIP_EXIT_BPS / 10_000.0):
                return "dip_exit"
            if close <= pos["entry"] * (1 - DIP_STOP_BPS / 10_000.0):
                return "dip_stop"
            if seq - pos["bar"] >= DIP_MAXHOLD:
                return "dip_time"
        elif pos["sleeve"] == "MICRO":
            if close >= pos["entry"] * (1 + MICRO_TP_BPS / 10_000.0):
                return "micro_tp"
            if close <= pos["entry"] * (1 - MICRO_STOP_BPS / 10_000.0):
                return "micro_stop"
        return None

    def _big_signal(self, state, s, close_usd):
        """Return (sleeve, size) for a big-sleeve entry, or None."""
        if s not in BIG:
            return None
        sym = self.syms[s]
        seq = state.seq
        size = state.equity // 2
        if seq >= BO_LOOKBACK and seq - sym.last_bo_exit >= BO_COOLDOWN:
            hist = sym.closes[:-1]
            trail = max(hist[-BO_LOOKBACK:])
            if close_usd >= trail * (1 + BO_BREAK_BPS / 10_000.0):
                return ("BO", size)
        if (seq >= DIP_MIN_BAR and seq < TOTAL_BARS - DIP_TAIL
                and seq - sym.last_dip_exit >= DIP_COOLDOWN
                and state.equity >= DIP_MIN_EQUITY
                and close_usd <= sym.ema120 * (1 - DIP_ENTRY_BPS / 10_000.0)):
            return ("DIP", size)
        return None


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


def on_hello(state):
    BOT.on_hello(state)


makefun_bars.run(on_batch, on_hello=on_hello)
