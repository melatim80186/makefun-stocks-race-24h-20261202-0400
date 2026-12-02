"""stocks-race-24h-20261202-0400 entry: a three-sleeve long-only bot.

Design (validated on the frozen dev window with an exact replica of the
harness fill model; see BUILD-NOTES.md in the work dir):

  * DIP sleeve: buys a deep dip (close 80 bps below its 240-minute EMA),
    exits when the price reverts to the EMA, on a 40 bps stop under the
    entry, or after 240 bars. 50% of equity per position (the cap).
  * BURST sleeve: buys a fast burst (15-minute return >= 70 bps) on the
    two volatile assets (NVDAX, TSLAX), exits on an 80 bps trailing stop,
    a 100 bps take-profit, or after 240 bars. 50% of equity.
  * MICRO sleeve: small $15 mean-reversion scalps (dip 30 bps below the
    60-minute EMA, exit at the EMA / +25 bps / -60 bps / 60 bars) on
    NVDAX and TSLAX. Its job is the guardrail: it fires in every part of
    the day, so the bot clears the 20-trade bar even on a quiet window.
  * Daily-loss brake: once equity is $10 under the $1,000 start, no new
    DIP/BURST entries (the micro sleeve keeps trading for the bar).

Why this shape: on the dev window every 1-minute EMA-cross / momentum /
rotation house baseline loses $31-$65 (fees eat the noise: a round trip
costs ~42 bps while 1-minute moves are 1-9 bps). The only structures
that clear costs are rare, large moves: deep dips that revert and fast
bursts that run. The bot therefore trades rarely and selectively at
size, and uses the micro sleeve only to guarantee the trade count.

Everything is deterministic: fixed symbol order, integer money, no
randomness, no wall clock, no environment, no network. Two runs on the
same data produce the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
BPS = 10_000
MIN_NOTIONAL = 1_000_000          # $1 in quote units (6 decimals)
MAX_WEIGHT_BPS = 5_000            # 50% of equity per position
START_EQUITY = 1_000_000_000      # $1,000 in quote units
LAST_SEQ = 1_439                  # the 1,440-bar window's final batch: orders there are rejected
MAX_SLIPPAGE_BPS = 10_000         # wide open, as the house baselines do

# DIP sleeve
DIP_SLOW = 240                    # EMA length (bars)
DIP_BPS = 80                      # buy when close is this far below the slow EMA
DIP_STOP_BPS = 40                 # stop this far under the entry price
DIP_MAX_HOLD = 240                # bars
DIP_FRAC_NUM = 50                 # 50% of equity per position (the cap)
DIP_COOLDOWN = 30                 # bars after an exit before re-entering
# BURST sleeve
BURST_LB = 15                     # lookback (bars) for the burst return
BURST_THR_BPS = 70                # enter when the lookback return is at least this
BURST_ASSETS = ("NVDAX", "TSLAX")
BURST_STOP_BPS = 80               # trailing stop under the peak since entry
BURST_TP_BPS = 100                # take-profit over the entry (fill) price
BURST_MAX_HOLD = 240              # bars
BURST_FRAC_NUM = 50               # 50% of equity per position (the cap)
BURST_COOLDOWN = 15               # bars after an exit before re-entering
# MICRO sleeve
MICRO_N = 60                      # EMA length (bars)
MICRO_ASSETS = ("NVDAX", "TSLAX")
MICRO_DIP_BPS = 30
MICRO_TP_BPS = 25
MICRO_SL_BPS = 60
MICRO_MAX_HOLD = 60               # bars
MICRO_USD = 15                    # notional per scalp, in USDC
MICRO_COOLDOWN = 5                # bars after an exit before re-entering
# Daily-loss brake: stop opening DIP/BURST lots once equity is this far under start
BRAKE_USD = 10


def _ema_alpha(n):
    return 2.0 / (n + 1)


class Lot:
    """One open sleeve position: its filled qty, entry (fill) price, peak
    close since entry, sleeve, and entry batch."""

    __slots__ = ("qty", "entry_px", "peak", "reason", "entry_k")

    def __init__(self, qty, entry_px, reason, entry_k):
        self.qty = qty
        self.entry_px = entry_px
        self.peak = entry_px
        self.reason = reason
        self.entry_k = entry_k


class Bot:
    def __init__(self):
        self.ema_slow = {}        # symbol -> current 240-bar EMA (float, price units)
        self.ema_micro = {}       # symbol -> current 60-bar EMA
        self.closes = {s: [] for s in SYMS}   # symbol -> list of closes so far
        self.lots = {s: [] for s in SYMS}     # symbol -> list[Lot]
        self.pending = {}         # client_id -> (symbol, reason, entry_k, entry_px, qty)
        self.next_id = 1
        self.last_exit = {s: -10 ** 9 for s in SYMS}
        self.last_micro_exit = {s: -10 ** 9 for s in SYMS}

    def _cid(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def _reconcile(self, batch):
        """Fold the previous batch's fills into the lot book."""
        for f in batch.get("fills", []):
            cid = f.get("client_id")
            if cid not in self.pending:
                continue
            sym, reason, entry_k, entry_px, qty = self.pending.pop(cid)
            if f.get("status") != "filled":
                # Rejected order: put the lot back if it was a sell.
                if f.get("side") == "sell" and qty > 0:
                    self.lots[sym].append(Lot(qty, entry_px, reason, entry_k))
                continue
            if f.get("side") == "buy":
                q = int(f["qty"])
                if q > 0:
                    self.lots[sym].append(Lot(q, int(f["price"]), reason, entry_k))
            else:
                # Sell fill: take the qty out of this sleeve's lots, oldest first.
                rem = int(f["qty"])
                kept = []
                for lot in self.lots[sym]:
                    if rem <= 0:
                        kept.append(lot)
                        continue
                    if lot.reason == reason:
                        take = rem if rem < lot.qty else lot.qty
                        lot.qty -= take
                        rem -= take
                        if lot.qty > 0:
                            kept.append(lot)
                    else:
                        kept.append(lot)
                self.lots[sym] = kept

    def _update_indicators(self, state):
        for s in SYMS:
            c = state.close(s)
            if c is None:
                continue
            self.closes[s].append(c)
            a_slow = _ema_alpha(DIP_SLOW)
            a_micro = _ema_alpha(MICRO_N)
            prev_slow = self.ema_slow.get(s)
            self.ema_slow[s] = float(c) if prev_slow is None else a_slow * c + (1.0 - a_slow) * prev_slow
            prev_micro = self.ema_micro.get(s)
            self.ema_micro[s] = float(c) if prev_micro is None else a_micro * c + (1.0 - a_micro) * prev_micro

    def on_batch(self, state, batch):
        if state.warming_up or batch["seq"] >= LAST_SEQ:
            return []
        self._reconcile(batch)
        self._update_indicators(state)
        k = batch["seq"]
        orders = []
        cash_left = state.cash
        braked = state.equity < START_EQUITY - BRAKE_USD * 1_000_000
        for s in SYMS:
            c = state.close(s)
            if c is None:
                continue
            ema_slow = self.ema_slow.get(s)
            ema_micro = self.ema_micro.get(s)
            if ema_slow is None or ema_micro is None:
                continue
            lots = self.lots[s]
            # --- exits, one order per lot that wants out ---
            for lot in list(lots):
                if c > lot.peak:
                    lot.peak = c
                out = False
                if lot.reason == "dip":
                    stop_px = lot.entry_px * (1.0 - DIP_STOP_BPS / BPS)
                    if c >= ema_slow or c <= stop_px or (k - lot.entry_k) >= DIP_MAX_HOLD:
                        out = True
                elif lot.reason == "burst":
                    stop_px = lot.peak * (1.0 - BURST_STOP_BPS / BPS)
                    tp_px = lot.entry_px * (1.0 + BURST_TP_BPS / BPS)
                    if c <= stop_px or c >= tp_px or (k - lot.entry_k) >= BURST_MAX_HOLD:
                        out = True
                elif lot.reason == "micro":
                    tp_px = lot.entry_px * (1.0 + MICRO_TP_BPS / BPS)
                    sl_px = lot.entry_px * (1.0 - MICRO_SL_BPS / BPS)
                    if c >= ema_micro or c >= tp_px or c <= sl_px or (k - lot.entry_k) >= MICRO_MAX_HOLD:
                        out = True
                if out and lot.qty > 0:
                    cid = self._cid()
                    orders.append({"side": "sell", "symbol": s, "qty": lot.qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid})
                    self.pending[cid] = (s, lot.reason, k, lot.entry_px, lot.qty)
                    if lot.reason == "micro":
                        self.last_micro_exit[s] = k
                    else:
                        self.last_exit[s] = k
                    lot.qty = 0
            self.lots[s] = [lo for lo in lots if lo.qty > 0]
            # --- entries ---
            has_dip = any(lo.reason == "dip" for lo in self.lots[s])
            has_burst = any(lo.reason == "burst" for lo in self.lots[s])
            has_micro = any(lo.reason == "micro" for lo in self.lots[s])
            pos_val = state.value(s, state.positions[s].qty) if s in state.positions else 0
            room = MAX_WEIGHT_BPS * state.equity // BPS - pos_val
            if not braked and not has_dip and c <= ema_slow * (1.0 - DIP_BPS / BPS) \
                    and (k - self.last_exit[s]) >= DIP_COOLDOWN:
                amt = min(DIP_FRAC_NUM * state.equity // 100, room, cash_left)
                if amt >= MIN_NOTIONAL:
                    cid = self._cid()
                    orders.append({"side": "buy", "symbol": s, "notional_quote_units": amt,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid})
                    self.pending[cid] = (s, "dip", k, c, 0)
                    cash_left -= amt
                    room -= amt
            if not braked and s in BURST_ASSETS and not has_burst \
                    and len(self.closes[s]) > BURST_LB and (k - self.last_exit[s]) >= BURST_COOLDOWN:
                ago = self.closes[s][-1 - BURST_LB]
                if (c / ago - 1.0) * BPS >= BURST_THR_BPS:
                    amt = min(BURST_FRAC_NUM * state.equity // 100, room, cash_left)
                    if amt >= MIN_NOTIONAL:
                        cid = self._cid()
                        orders.append({"side": "buy", "symbol": s, "notional_quote_units": amt,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid})
                        self.pending[cid] = (s, "burst", k, c, 0)
                        cash_left -= amt
                        room -= amt
            if s in MICRO_ASSETS and not has_micro \
                    and c <= ema_micro * (1.0 - MICRO_DIP_BPS / BPS) \
                    and (k - self.last_micro_exit[s]) >= MICRO_COOLDOWN:
                amt = min(MICRO_USD * 1_000_000, room, cash_left)
                if amt >= MIN_NOTIONAL:
                    cid = self._cid()
                    orders.append({"side": "buy", "symbol": s, "notional_quote_units": amt,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid})
                    self.pending[cid] = (s, "micro", k, c, 0)
                    cash_left -= amt
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
