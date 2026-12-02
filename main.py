"""v3: BREAKOUT + DIP + MICRO xStocks trader.

Three sleeves, one lot per symbol, standard library only, deterministic
(integer arithmetic plus one float EMA pair whose update is fixed).

  BREAKOUT (NVDAX, TSLAX only): when the close breaks the trailing 300-bar
    (5h) high by at least 5 bps, buy to 50% of equity. The long lookback is
    the point: a 5h high only breaks when a real rally starts, while the
    choppy midday range never makes a new 5h high. Exit at +150 bps over the
    entry, or a 110 bps trailing stop under the lot peak, or after 240 bars.
  DIP: when the close sits 90 bps below the trailing 240-bar EMA, buy to 50%
    of equity. Exit when the close recovers to the EMA + 30 bps, or a stop
    60 bps under the entry, or after 240 bars. No new DIP in the last 140
    bars of the window (the illiquid overnight tail grinds down), a 60-bar
    cooldown after a DIP exit, and a brake: no new DIP while equity is under
    $990 (mean-reversion bleed guard; BREAKOUT is unaffected, it simply does
    not fire in a downtrend).
  MICRO (NVDAX, TSLAX only): when flat, buy $5 on a 30 bps dip below the
    trailing 60-bar EMA. Its only job is clearing the 20-trade bar cheaply;
    it costs about $0.02 a round trip. Exit at the EMA, or +25 bps, or
    -60 bps, or after 60 bars.

A big buy into a MICRO lot tops the position up to the 50% weight room and
upgrades the lot's owner (the lot keeps the MICRO lot's entry bar, entry
price and peak). A big lot held in a symbol blocks new big signals there.
A symbol sold on a batch is not re-entered on the same batch.

Bar index is the batch sequence number (state.seq). The protocol's
fill_bar / decided_bar are millisecond timestamps, never bar indices, so
they are never used for cooldown or hold arithmetic.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMS = ("NVDAX", "TSLAX", "QQQX", "SPYX")
BO_SYMS = ("NVDAX", "TSLAX")
MICRO_SYMS = ("NVDAX", "TSLAX")

BO_H = 300
BO_X = 5
BO_TP = 150
BO_TRAIL = 110
BO_MAXHOLD = 240

DIP_BPS = 90
DIP_EXIT = 30
DIP_STOP = 60
DIP_TAIL = 140
DIP_CD = 60
BRAKE_EQUITY = 990_000_000

MICRO_NOTIONAL = 5_000_000
MICRO_DIP = 30
MICRO_TP = 25
MICRO_STOP = 60
MICRO_MAXHOLD = 60

SLIP = 500
WINDOW_BARS = 1440
BIG_OWNERS = ("BREAKOUT", "DIP")


class Trader:
    """One lot per symbol plus the indicator state. All arithmetic mirrors
    the offline backtester: float EMAs seeded at the first close, integer
    trailing highs and integer bps comparisons everywhere else."""

    def __init__(self):
        self.closes = {s: [] for s in SYMS}
        self.ema60 = {s: None for s in SYMS}
        self.ema240 = {s: None for s in SYMS}
        self.th = {s: None for s in SYMS}
        self.lot = {}
        self.pend = {}
        self.micro_cd = {s: -1 for s in SYMS}
        self.dip_cd = {s: -1 for s in SYMS}
        self.cid = 0

    def _next_cid(self):
        self.cid += 1
        return "v3-%d" % self.cid

    def _update_indicators(self, state, fresh):
        """Fold this batch's bars into the per-symbol histories. The EMA is
        updated with the current close; the trailing high is read from the
        closes BEFORE this bar, so a bar never breaks its own high."""
        for s in fresh:
            c = int(state.latest[s]["c"])
            self.th[s] = max(self.closes[s][-BO_H:]) if self.closes[s] else None
            a60 = 2.0 / 61
            a240 = 2.0 / 241
            if self.ema60[s] is None:
                self.ema60[s] = float(c)
                self.ema240[s] = float(c)
            self.ema60[s] = a60 * c + (1 - a60) * self.ema60[s]
            self.ema240[s] = a240 * c + (1 - a240) * self.ema240[s]
            self.closes[s].append(c)

    def _trailing_high(self, s):
        return self.th[s]

    def _sync_fills(self, state, batch):
        """Fold the fills of the previous reply's orders into the lot book.
        A buy that filled creates the lot (entry bar = this batch's seq,
        entry price = this bar's open, peak = this bar's close) or, when a
        MICRO lot is already held, only upgrades the lot's owner. A sell
        that filled drops the lot. A rejected buy only drops its pending
        record. Fills carry millisecond decided_bar/fill_bar: ignored."""
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                self.pend.pop(fill.get("client_id"), None)
                continue
            sym = fill["symbol"]
            side = fill["side"]
            if side == "sell":
                self.lot.pop(sym, None)
                continue
            rec = self.pend.pop(fill.get("client_id"), None)
            if rec is None:
                continue
            owner = rec[1]
            bar = state.latest.get(sym)
            if bar is None:
                continue
            if sym in self.lot:
                self.lot[sym]["owner"] = owner
            else:
                self.lot[sym] = {
                    "owner": owner,
                    "entry_bar": state.seq,
                    "entry_px": int(bar["o"]),
                    "peak": int(bar["c"]),
                }
        for s in SYMS:
            lot = self.lot.get(s)
            if lot is not None:
                c = state.close(s)
                if c is not None and c > lot["peak"]:
                    lot["peak"] = c

    def _exits(self, state, i, fresh):
        """Decide sells for the lots held. Returns (orders, sold_syms)."""
        orders = []
        sold = set()
        for s in SYMS:
            if s not in fresh:
                continue
            lot = self.lot.get(s)
            if lot is None:
                continue
            c = int(state.latest[s]["c"])
            owner = lot["owner"]
            entry = lot["entry_px"]
            sell = False
            if owner == "BREAKOUT":
                if c <= lot["peak"] * (10000 - BO_TRAIL) // 10000:
                    sell = True
                elif c >= entry * (10000 + BO_TP) // 10000:
                    sell = True
                elif i - lot["entry_bar"] >= BO_MAXHOLD:
                    sell = True
            elif owner == "DIP":
                if c >= self.ema240[s] * (10000 + DIP_EXIT) // 10000:
                    sell = True
                elif c <= entry * (10000 - DIP_STOP) // 10000:
                    sell = True
                elif i - lot["entry_bar"] >= 240:
                    sell = True
            elif owner == "MICRO":
                if c >= self.ema60[s]:
                    sell = True
                elif c >= entry * (10000 + MICRO_TP) // 10000:
                    sell = True
                elif c <= entry * (10000 - MICRO_STOP) // 10000:
                    sell = True
                elif i - lot["entry_bar"] >= MICRO_MAXHOLD:
                    sell = True
            if sell:
                qty = state.positions[s].qty if s in state.positions else 0
                if qty > 0:
                    orders.append({
                        "side": "sell",
                        "client_id": self._next_cid(),
                        "symbol": s,
                        "qty": qty,
                        "max_slippage_bps": SLIP,
                    })
                    sold.add(s)
                    if owner == "DIP":
                        self.dip_cd[s] = i + DIP_CD
                    self.lot.pop(s, None)
        return orders, sold

    def _entries(self, state, i, fresh, sold):
        """Decide buys: BREAKOUT first, then DIP, then MICRO when flat. A
        big buy is sized to the weight room minus $1 (a same-reply sell does
        not free room, and the cap is checked against the pre-batch
        holding); a big buy into a MICRO lot tops it up and upgrades its
        owner on fill."""
        orders = []
        for s in SYMS:
            if s in sold or s not in fresh:
                continue
            lot = self.lot.get(s)
            if lot is not None and lot["owner"] in BIG_OWNERS:
                continue
            c = int(state.latest[s]["c"])
            e60 = self.ema60[s]
            e240 = self.ema240[s]
            if e60 is None or e240 is None:
                continue
            tail_ok = i < WINDOW_BARS - DIP_TAIL
            brake = state.equity < BRAKE_EQUITY
            big = None
            th = self._trailing_high(s)
            if (s in BO_SYMS and i >= BO_H and th is not None
                    and c >= th * (10000 + BO_X) // 10000):
                big = "BREAKOUT"
            elif (c * 10000 <= e240 * (10000 - DIP_BPS) and tail_ok
                    and not brake and i >= self.dip_cd[s]):
                big = "DIP"
            if big is not None:
                room = state.weight_room(s)
                notional = room - 1_000_000
                if notional >= 1_000_000 and notional <= state.cash:
                    cid = self._next_cid()
                    orders.append({
                        "side": "buy",
                        "client_id": cid,
                        "symbol": s,
                        "notional_quote_units": notional,
                        "max_slippage_bps": SLIP,
                    })
                    self.pend[cid] = (s, big)
                continue
            if (lot is None and s in MICRO_SYMS and i >= self.micro_cd[s]
                    and c * 10000 <= e60 * (10000 - MICRO_DIP)):
                if MICRO_NOTIONAL <= state.cash:
                    cid = self._next_cid()
                    orders.append({
                        "side": "buy",
                        "client_id": cid,
                        "symbol": s,
                        "notional_quote_units": MICRO_NOTIONAL,
                        "max_slippage_bps": SLIP,
                    })
                    self.pend[cid] = (s, "MICRO")
                    self.micro_cd[s] = i + 1
        return orders


_TRADER = Trader()


def on_batch(state, batch):
    i = state.seq
    fresh = [bar["symbol"] for bar in batch.get("bars", [])]
    _TRADER._update_indicators(state, fresh)
    if state.warming_up:
        return []
    _TRADER._sync_fills(state, batch)
    orders, sold = _TRADER._exits(state, i, fresh)
    orders.extend(_TRADER._entries(state, i, fresh, sold))
    return orders


makefun_bars.run(on_batch)
