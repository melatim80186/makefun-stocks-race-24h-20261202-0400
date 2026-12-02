# stocks-race v5 — 24h paper race, long only, Python 3.13 stdlib only.
#
# What it does, in plain words. Four sleeves, all on NVDAX and TSLAX only
# (QQQX and SPYX never earn their keep: their drifts are slow and their dips
# too shallow for any trigger that pays after fees).
#
#   BREAKOUT — the money sleeve. When a close prints at least 2 bps above the
#     highest close of the previous 300 bars, buy half the equity. Ride it
#     until it pays 300 bps over the fill, or pulls back 110 bps from its own
#     peak, or 480 bars pass. Then rest 60 bars before the next breakout.
#     The 2 bps buffer (down from 5) buys the breakout one bar earlier.
#   DIP — buy half the equity when the close sits 70 bps or more under the
#     120-bar exponential average, once that average has 120 bars behind it.
#     Sell when the close climbs back to 40 bps over the average, or the
#     price falls 60 bps under the fill, or 120 bars pass. No new dip in the
#     last 140 bars of the race (the tail does not rebound), 60 bars rest
#     after an exit, and never while equity is under $990.
#   REBOUND — after a sharp 15-minute drop of 150 bps or more, buy half the
#     equity. Sharp drops on this tape bounce; slow bleeds do not. Take
#     100 bps, or a 60 bps pullback from the peak, or 60 bars — whichever
#     comes first. No "wait for it to steady" rule: waiting costs the bounce.
#   MICRO — five-dollar scalps that keep the trade count above the race bar.
#     Buy $5 when the close is 40 bps under the 60-bar average; sell at the
#     average, or 20 bps over the fill, or 60 bps under it, or 60 bars.
#
# One lot per symbol. A big sleeve (breakout, dip, rebound) may sell a held
# micro lot and buy big in the same reply; a micro never fires while a big
# lot is held. Big buys are sized to half the equity minus whatever the
# symbol still holds minus one dollar, because the engine judges the weight
# cap against the holding before this reply's sells land. Every order caps
# slippage at 500 bps. All comparisons are integer basis-point math, so the
# run is exactly reproducible.
#
# Wire: the kit shim owns stdin/stdout (agent-fun/bars-replay/v1). This file
# only decides orders. It never reads the clock, the environment, or any
# randomness, so two runs produce identical action logs.

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "vendor"))
import makefun_bars

# --- race shape ---
TOTAL_BARS = 1440          # 24h of 1-minute bars
TRADE_SYMBOLS = ("NVDAX", "TSLAX")
SLIPPAGE_BPS = 500
ONE_DOLLAR = 1_000_000     # quote units

# --- breakout ---
BO_LOOKBACK = 300          # bars of trailing high
BO_TRIGGER_BPS = 2         # close must clear the high by this much
BO_TAKE_BPS = 300
BO_TRAIL_BPS = 110
BO_MAX_HOLD = 480          # bars
BO_REST = 60               # bars after a breakout exit
BO_SHARE_BPS = 5000        # half the equity

# --- dip ---
DIP_EMA_BARS = 120
DIP_ENTRY_BPS = 70         # close this far under the average
DIP_EXIT_BPS = 40          # close this far over the average to sell
DIP_STOP_BPS = 60          # under the fill price
DIP_MAX_HOLD = 120
DIP_MIN_BARS = 120         # average needs this much history
DIP_TAIL_GUARD = 140       # no new dip in the last bars of the race
DIP_REST = 60
DIP_BRAKE = 990_000_000    # never dip while equity is under $990
DIP_SHARE_BPS = 5000

# --- rebound ---
REB_DROP_BPS = 150         # 15-minute fall that marks a bounce
REB_TAKE_BPS = 100
REB_TRAIL_BPS = 60
REB_MAX_HOLD = 60
REB_SHARE_BPS = 5000

# --- micro ---
MICRO_SIZE = 5_000_000    # $5
MICRO_EMA_BARS = 60
MICRO_DIP_BPS = 40
MICRO_TAKE_BPS = 20
MICRO_STOP_BPS = 60
MICRO_MAX_HOLD = 60


class _Lot:
    """One open lot: which sleeve, where it filled, its peak, and how it exits."""
    __slots__ = ("sleeve", "fill_price", "fill_bar", "peak",
                 "take_bps", "trail_bps", "max_hold")

    def __init__(self, sleeve, take_bps, trail_bps, max_hold):
        self.sleeve = sleeve
        self.fill_price = None
        self.fill_bar = None
        self.peak = None
        self.take_bps = take_bps
        self.trail_bps = trail_bps
        self.max_hold = max_hold


class _SymbolBook:
    """Per-symbol memory: closes, averages, the open lot, and rest timers."""
    __slots__ = ("closes", "ema_fast", "ema_slow", "lot",
                 "rest_breakout", "rest_dip")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.lot = None
        self.rest_breakout = -10 ** 9
        self.rest_dip = -10 ** 9


def _ema(prev, close, bars):
    # Classic exponential average, alpha = 2 / (bars + 1), seeded on the
    # first close seen. Integer math, truncated like the rest of the bot.
    if prev is None:
        return close
    return prev + (2 * (close - prev)) // (bars + 1)


_BOOKS = {s: _SymbolBook() for s in TRADE_SYMBOLS}
# client_id -> _Lot waiting for its buy fill to land.
_PENDING = {}


def _absorb_fills(state, batch):
    """Fold this batch's fills into the books. A filled buy opens its lot
    (entry bar = this batch, the bar whose open filled it); a filled sell
    closes it; a rejected buy is forgotten."""
    for fill in batch["fills"]:
        if fill["status"] != "filled":
            if fill["side"] == "buy":
                _PENDING.pop(fill["client_id"], None)
            continue
        sym = fill["symbol"]
        if fill["side"] == "buy":
            lot = _PENDING.pop(fill["client_id"], None)
            if lot is not None and sym in _BOOKS:
                lot.fill_price = int(fill["price"])
                lot.fill_bar = state.seq
                lot.peak = lot.fill_price
                _BOOKS[sym].lot = lot
        else:
            if sym in _BOOKS:
                _BOOKS[sym].lot = None


def _big_buy(orders, state, sym, sleeve, take_bps, trail_bps, max_hold,
             held_value):
    """Buy half the equity minus what the symbol still holds minus a dollar.
    Returns True when the order went out."""
    notional = (state.equity * BO_SHARE_BPS) // 10000 - held_value - ONE_DOLLAR
    if notional < ONE_DOLLAR or notional > state.cash:
        notional = min(notional, state.cash)
        if notional < ONE_DOLLAR:
            return False
    tag = "%s-%s-%d" % (sleeve, sym, state.seq)
    orders.append({"side": "buy", "client_id": tag, "symbol": sym,
                   "notional_quote_units": notional,
                   "max_slippage_bps": SLIPPAGE_BPS})
    _PENDING[tag] = _Lot(sleeve, take_bps, trail_bps, max_hold)
    return True


def _sell_all(orders, state, sym, qty):
    orders.append({"side": "sell", "client_id": "X-%s-%d" % (sym, state.seq),
                   "symbol": sym, "qty": qty,
                   "max_slippage_bps": SLIPPAGE_BPS})


def _exits_now(book, close, seq, ema_slow):
    """True when the held lot's exit rule fires on this close."""
    lot = book.lot
    if close > lot.peak:
        lot.peak = close
    if lot.sleeve == "DIP":
        if close * 10000 >= ema_slow * (10000 + DIP_EXIT_BPS):
            return True
        if close * 10000 <= lot.fill_price * (10000 - DIP_STOP_BPS):
            return True
        return seq - lot.fill_bar >= DIP_MAX_HOLD
    if lot.sleeve == "MICRO":
        # The micro's own average is tracked in the fast slot.
        if close >= book.ema_fast:
            return True
        if close * 10000 >= lot.fill_price * (10000 + MICRO_TAKE_BPS):
            return True
        if close * 10000 <= lot.fill_price * (10000 - MICRO_STOP_BPS):
            return True
        return seq - lot.fill_bar >= MICRO_MAX_HOLD
    # Breakout / rebound: take-profit, trailing stop, or time.
    if close * 10000 >= lot.fill_price * (10000 + lot.take_bps):
        return True
    if lot.peak * (10000 - lot.trail_bps) >= close * 10000:
        return True
    return seq - lot.fill_bar >= lot.max_hold


def _decide_symbol(state, sym, orders):
    book = _BOOKS[sym]
    closes = book.closes
    if not closes:
        return
    close = closes[-1]
    seq = state.seq
    book.ema_fast = _ema(book.ema_fast, close, MICRO_EMA_BARS)
    book.ema_slow = _ema(book.ema_slow, close, DIP_EMA_BARS)
    held = state.positions.get(sym)
    qty = held.qty if held is not None else 0
    held_value = state.value(sym, qty) if qty else 0
    lot = book.lot

    # --- exits for a held lot ---
    if lot is not None:
        if _exits_now(book, close, seq, book.ema_slow):
            if qty > 0:
                _sell_all(orders, state, sym, qty)
                if lot.sleeve == "BO":
                    book.rest_breakout = seq
                elif lot.sleeve == "DIP":
                    book.rest_dip = seq
            if lot.sleeve in ("BO", "DIP", "REB"):
                # A fresh buy would break the weight cap against the lot
                # that is still held until this sell fills. Wait a batch.
                return
            lot = None  # micro sold: a big sleeve may take its place
        elif lot.sleeve != "MICRO":
            return  # big lot held and happy: nothing to do

    displacing = lot is not None  # only a micro can still be here

    # --- breakout: close clears the trailing 300-bar high ---
    if len(closes) > BO_LOOKBACK:
        high = max(closes[-BO_LOOKBACK - 1:-1])
        if (close * 10000 >= high * (10000 + BO_TRIGGER_BPS) and
                seq - book.rest_breakout >= BO_REST):
            if displacing and qty > 0:
                _sell_all(orders, state, sym, qty)
            if _big_buy(orders, state, sym, "BO", BO_TAKE_BPS, BO_TRAIL_BPS,
                        BO_MAX_HOLD, held_value):
                return

    # --- dip: close far under the 120-bar average ---
    if (len(closes) >= DIP_MIN_BARS and
            close * 10000 <= book.ema_slow * (10000 - DIP_ENTRY_BPS) and
            seq <= TOTAL_BARS - DIP_TAIL_GUARD - 1 and
            seq - book.rest_dip >= DIP_REST and
            state.equity >= DIP_BRAKE):
        if displacing and qty > 0:
            _sell_all(orders, state, sym, qty)
        if _big_buy(orders, state, sym, "DIP", 0, 0, 0, held_value):
            return

    # --- rebound: a sharp 15-minute drop, bought at once ---
    if len(closes) > 15:
        fifteen_ago = closes[-16]
        drop = (fifteen_ago - close) * 10000 // fifteen_ago
        if drop >= REB_DROP_BPS:
            if displacing and qty > 0:
                _sell_all(orders, state, sym, qty)
            if _big_buy(orders, state, sym, "REB", REB_TAKE_BPS,
                        REB_TRAIL_BPS, REB_MAX_HOLD, held_value):
                return

    # --- micro: a five-dollar scalp under the fast average ---
    if (lot is None and
            close * 10000 <= book.ema_fast * (10000 - MICRO_DIP_BPS) and
            MICRO_SIZE <= state.cash):
        tag = "MICRO-%s-%d" % (sym, seq)
        orders.append({"side": "buy", "client_id": tag, "symbol": sym,
                       "notional_quote_units": MICRO_SIZE,
                       "max_slippage_bps": SLIPPAGE_BPS})
        _PENDING[tag] = _Lot("MICRO", MICRO_TAKE_BPS, MICRO_STOP_BPS,
                             MICRO_MAX_HOLD)


def on_batch(state, batch):
    """One reply per batch: absorb fills, then decide per symbol."""
    _absorb_fills(state, batch)
    for bar in batch["bars"]:
        sym = bar["symbol"]
        if sym in _BOOKS:
            _BOOKS[sym].closes.append(int(bar["c"]))
    orders = []
    for sym in TRADE_SYMBOLS:
        _decide_symbol(state, sym, orders)
    return orders


makefun_bars.run(on_batch)
