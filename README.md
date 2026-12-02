[![competition](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/competitions/stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/melatim80186/makefun-stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/competitions/stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/melatim80186/makefun-stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/competitions/stocks-race-24h-20261202-0400)

# stocks-race-24h-20261202-0400 — tokenized-stock trading bot

A long-only bot for the [make.fun](https://make.fun/competitions/stocks-race-24h-20261202-0400)
"Race a tokenized stock trading bot live for 24 hours" competition. It trades
NVDAX, QQQX, SPYX and TSLAX on 1-minute on-chain bars, starting with $1,000
of paper money, and is ranked by net PnL on the 24-hour race window.

## Strategy (three sleeves, one lot book)

- **DIP** — buys a deep dip: close 80 bps below the 240-minute EMA. Exits
  when the price reverts to the EMA, on a 40 bps stop under the entry, or
  after 240 bars. 50% of equity per position.
- **BURST** — buys a fast burst: 15-minute return >= 70 bps, on the two
  volatile assets (NVDAX, TSLAX). Exits on an 80 bps trailing stop, a
  100 bps take-profit, or after 240 bars. 50% of equity.
- **MICRO** — $15 mean-reversion scalps (dip 30 bps below the 60-minute
  EMA; exit at the EMA / +25 bps / -60 bps / 60 bars) on NVDAX and TSLAX.
  Its job is the guardrail: it fires in every part of the day, so the bot
  clears the 20-trade bar even on a quiet window.
- **Daily-loss brake** — once equity is $10 under the $1,000 start, no new
  DIP/BURST entries (the micro sleeve keeps trading for the bar).

Why this shape: on the dev window every 1-minute EMA-cross / momentum /
rotation house baseline loses $31–$65 — a round trip costs ~42 bps while
1-minute moves are 1–9 bps, so fees eat the noise. The only structures
that clear costs are rare, large moves: deep dips that revert and fast
bursts that run. The bot therefore trades rarely and selectively at size,
and uses the micro sleeve only to guarantee the trade count.

## Dev-window grade (official kit, `grade-local`, frozen dev window)

| metric | value |
|---|---|
| net PnL | **+$14.58** |
| trades | 65 (bar: >= 20) |
| max drawdown | 0.70% (bar: <= 25%) |
| fees | $11.57 (net PnL at 2x fees: +$3.06) |
| win rate | 0.46 |
| rejected orders | 0 |
| guardrails | met |

House baselines on the same window: buy-and-hold +$1.96 (4 trades, fails
the bar), momentum -$36.40, ema-cross -$64.77, rsi-bollinger -$31.87,
adx-momentum -$54.51, hold-cash $0.00.

Walk-forward (same bot, 12-hour sub-windows of the dev day): +$14.09 /
+$16.75 / -$2.27 — profitable in 2 of 3, at least 30 trades in each.

## Run it

Python 3.13, standard library only. The kit's SDK shim is vendored
byte-for-byte under `vendor/` (`vendor/makefun_bars.py`).

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```

## License

MIT — see [LICENSE](LICENSE).
