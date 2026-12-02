"""stocks-race v6: breakout + dip + micro + rebound xStocks trader (stdlib only).

v6 = v5 + breakout take-profit 300 -> 330 bps. The 315-345 bps band is a
plateau in the lab (dev $44.29 at both 315 and 330, $44.65 at 345), and the
longer hold also lifts walk-forward window 1, so 330 is the plateau centre.

Sleeves (all sizes in micro quote units; $1 = 1,000,000):
  BREAKOUT (NVDAX, TSLAX): enter when the close is at least 2 bps above the
    trailing 300-minute high; exit at take-profit +330 bps, a 110 bps
    trailing stop, or after 480 bars; 60-bar cooldown after any breakout
    exit; uses half of equity.
  DIP (NVDAX, TSLAX): buy when the close is 70 bps below the 120-minute
    EMA; exit at EMA +40 bps, a 60 bps stop, or after 120 bars; only once
    the EMA has 120 bars of history; no entries in the last 140 bars;
    60-bar cooldown; no new DIP while equity is below $990.
  MICRO (NVDAX, TSLAX): $5 scalps buying 40 bps below the 60-minute EMA;
    take-profit +20 bps, stop -60 bps, max hold 60 bars, or exit when the
    close rises back to the EMA.
  REBOUND (NVDAX, TSLAX): after a sharp 15-minute drop of at least 150
    bps, buy half of equity at once; exit at take-profit +100 bps, a
    60 bps trailing stop, or after 60 bars.

Rules of the road: exits are decided before entries each bar; one lot per
symbol; a big sleeve's buy displaces a MICRO lot in the same reply; a big
exit blocks a re-entry in the same symbol that bar, while a MICRO exit
still allows a same-bar MICRO re-buy. Entry prices are taken from the
fills the engine delivers, so take-profit and stop levels are measured
from what was actually paid. No orders are sent on the final bar of the
1440-bar window (they could never fill).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10000
WINDOW_BARS = 1440            # bars per window, per the public competition rules
LAST_BAR = WINDOW_BARS - 1

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
BIG_SYMBOLS = ("NVDAX", "TSLAX")

BO_LOOKBACK = 300
BO_TRIGGER_BPS = 2
BO_TAKE_PROFIT_BPS = 330
BO_TRAIL_BPS = 110
BO_MAX_HOLD = 480
BO_COOLDOWN = 60

DIP_EMA_LEN = 120
DIP_DEPTH_BPS = 70
DIP_EXIT_BPS = 40
DIP_STOP_BPS = 60
DIP_MAX_HOLD = 120
DIP_COOLDOWN = 60
DIP_TAIL_GUARD = 140
DIP_MIN_BAR = 120
DIP_EQUITY_FLOOR = 990_000_000

MICRO_EMA_LEN = 60
MICRO_DEPTH_BPS = 40
MICRO_TAKE_PROFIT_BPS = 20
MICRO_STOP_BPS = 60
MICRO_MAX_HOLD = 60
MICRO_NOTIONAL = 5_000_000

RB_DROP_BPS = 150
RB_WINDOW = 15
RB_TAKE_PROFIT_BPS = 100
RB_TRAIL_BPS = 60
RB_MAX_HOLD = 60

HALF_EQUITY_MARGIN = 1_000_000   # $1 safety margin under the 50% weight cap
MAX_SLIPPAGE_BPS = 500

closes = {s: [] for s in SYMBOLS}
ema = {}        # (symbol, length) -> float
lots = {}       # symbol -> {entry, entry_bar, peak, sleeve}
cool = {}       # (symbol, sleeve) -> bar index of the last exit
pending_buy = {}  # client_id -> (symbol, sleeve)


def ema_now(symbol, length, close):
    key = (symbol, length)
    alpha = 2.0 / (length + 1)
    if key not in ema:
        ema[key] = float(close)
    else:
        ema[key] = close * alpha + ema[key] * (1.0 - alpha)
    return ema[key]


def on_batch(state, batch):
    if state.warming_up:
        return []
    k = state.seq
    if k >= LAST_BAR:
        return []
    orders = []
    cash = state.cash
    equity = state.equity

    # Fold in the fills delivered with this batch: learn what each lot
    # actually cost and which bar it filled on.
    for fill in batch.get("fills", []):
        if fill.get("status") != "filled" or fill.get("side") != "buy":
            continue
        info = pending_buy.pop(fill.get("client_id"), None)
        if info is None:
            continue
        symbol, sleeve = info
        lots[symbol] = {
            "entry": int(fill["price"]),
            "entry_bar": k,
            "peak": int(fill["price"]),
            "sleeve": sleeve,
        }

    # Drop records for lots that are gone (sold, or flattened at the end).
    for symbol in list(lots):
        if symbol not in state.positions:
            lots.pop(symbol)

    # Update indicators and the running peak of each held lot.
    for symbol in SYMBOLS:
        close = state.close(symbol)
        if close is None:
            continue
        closes[symbol].append(close)
        ema_now(symbol, DIP_EMA_LEN, close)
        ema_now(symbol, MICRO_EMA_LEN, close)
        lot = lots.get(symbol)
        if lot is not None and close > lot["peak"]:
            lot["peak"] = close

    def sell_all(symbol):
        lot = lots[symbol]
        cid = state.client_id()
        orders.append({
            "side": "sell",
            "symbol": symbol,
            "qty": int(state.positions[symbol].qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": cid,
        })
        cool[(symbol, lot["sleeve"])] = k
        return lot["sleeve"]

    def buy_big(symbol, sleeve, held):
        if held is not None and held["sleeve"] == "MICRO":
            # Displace the scalp lot in this same reply: sell it first.
            sell_all(symbol)
            amount = equity // 2 - state.value(symbol, int(state.positions[symbol].qty)) - HALF_EQUITY_MARGIN
        else:
            amount = equity // 2 - HALF_EQUITY_MARGIN
        if amount < 1_000_000:
            return False
        if amount > cash:
            amount = cash
        cid = state.client_id()
        orders.append({
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": int(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": cid,
        })
        pending_buy[cid] = (symbol, sleeve)
        return True

    def buy_micro(symbol):
        amount = MICRO_NOTIONAL
        if amount > cash:
            amount = cash
        if amount < 1_000_000:
            return False
        cid = state.client_id()
        orders.append({
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": int(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": cid,
        })
        pending_buy[cid] = (symbol, "MICRO")
        return True

    # ---- exits, before any entries ----
    big_sold = set()
    sold = set()
    for symbol in SYMBOLS:
        lot = lots.get(symbol)
        if lot is None:
            continue
        close = state.close(symbol)
        if close is None:
            continue
        sleeve = lot["sleeve"]
        entry = lot["entry"]
        done = False
        if sleeve == "BO":
            if (close * BPS >= entry * (BPS + BO_TAKE_PROFIT_BPS)
                    or close * BPS <= lot["peak"] * (BPS - BO_TRAIL_BPS)
                    or k - lot["entry_bar"] >= BO_MAX_HOLD):
                done = True
        elif sleeve == "DIP":
            if (close * BPS >= ema[(symbol, DIP_EMA_LEN)] * (BPS + DIP_EXIT_BPS)
                    or close * BPS <= entry * (BPS - DIP_STOP_BPS)
                    or k - lot["entry_bar"] >= DIP_MAX_HOLD):
                done = True
        elif sleeve == "RB":
            if (close * BPS >= entry * (BPS + RB_TAKE_PROFIT_BPS)
                    or close * BPS <= lot["peak"] * (BPS - RB_TRAIL_BPS)
                    or k - lot["entry_bar"] >= RB_MAX_HOLD):
                done = True
        else:  # MICRO
            if (close * BPS >= entry * (BPS + MICRO_TAKE_PROFIT_BPS)
                    or close * BPS <= entry * (BPS - MICRO_STOP_BPS)
                    or close * BPS >= ema[(symbol, MICRO_EMA_LEN)] * BPS
                    or k - lot["entry_bar"] >= MICRO_MAX_HOLD):
                done = True
        if done:
            sell_all(symbol)
            sold.add(symbol)
            if sleeve != "MICRO":
                big_sold.add(symbol)

    # ---- entries ----
    bought = set()
    for symbol in SYMBOLS:
        if symbol in big_sold or symbol in bought:
            continue
        close = state.close(symbol)
        if close is None:
            continue
        held = lots.get(symbol) if symbol not in sold else None
        if held is not None and held["sleeve"] != "MICRO":
            continue
        hist = closes[symbol]
        if symbol in BIG_SYMBOLS:
            # BREAKOUT: close at least 2 bps above the trailing 300-minute high.
            if (len(hist) > BO_LOOKBACK
                    and k - cool.get((symbol, "BO"), -10 ** 9) >= BO_COOLDOWN
                    and close * BPS >= max(hist[:-1][-BO_LOOKBACK:]) * (BPS + BO_TRIGGER_BPS)):
                if buy_big(symbol, "BO", held):
                    bought.add(symbol)
                continue
            # REBOUND: sharp 15-minute drop of at least 150 bps.
            if len(hist) > RB_WINDOW:
                drop_from = hist[-RB_WINDOW - 1]
                if close * BPS <= drop_from * (BPS - RB_DROP_BPS):
                    if buy_big(symbol, "RB", held):
                        bought.add(symbol)
                    continue
            # DIP: close 70 bps below the 120-minute EMA.
            if (k >= DIP_MIN_BAR
                    and k <= LAST_BAR - DIP_TAIL_GUARD
                    and equity >= DIP_EQUITY_FLOOR
                    and k - cool.get((symbol, "DIP"), -10 ** 9) >= DIP_COOLDOWN
                    and close * BPS <= ema[(symbol, DIP_EMA_LEN)] * (BPS - DIP_DEPTH_BPS)):
                if buy_big(symbol, "DIP", held):
                    bought.add(symbol)
                continue
        # MICRO: $5 scalp 40 bps below the 60-minute EMA.
        if held is None:
            if close * BPS <= ema[(symbol, MICRO_EMA_LEN)] * (BPS - MICRO_DEPTH_BPS):
                if buy_micro(symbol):
                    bought.add(symbol)

    return orders


makefun_bars.run(on_batch)
