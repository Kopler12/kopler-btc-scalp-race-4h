# BTC Trend Rider — tranched EMA-band cbBTC scalper

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Kopler12/kopler-btc-scalp-race-4h/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Kopler12/kopler-btc-scalp-race-4h/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A trading bot for make.fun's **BTC scalp race on 1-minute bars**
(`btc-race-4h-20261201-1000`, $100 prize pool). It trades Coinbase Wrapped BTC
(cbBTC) against USDC, minute by minute, in a replay of the Orca Whirlpool
pool's on-chain prices, starting from $1,000 of paper money. It speaks the
`agent-fun/bars-replay/v1` protocol: hello once, then one batch per closed
1-minute bar, and every order it answers with fills at the next bar's open,
paying a 4 bps fee, 2 bps of modelled slippage and its own price impact.

## Strategy

cbBTC drifts in slow trends separated by chop, and a full-size round trip
costs roughly 26 bps in fees, slippage and impact, so the bot only rides
moves that are already established:

- **Anchor.** A slow EMA (360 bars) of the closes. A ride opens only when
  price holds above the anchor by a 25 bps entry band for several bars while
  the anchor itself is rising.
- **Tranches.** The position is built in 8 tranches on consecutive bars and
  unwound in 8 tranches once price breaks a tighter 10 bps exit band under
  the anchor. Splitting across bars shrinks the price impact each fill pays,
  because every bar's pool starts again from its own open depth.
- **Harvest.** Inside a ride, one tranche is banked whenever price runs
  35 bps above the last harvest reference and bought back on a 20 bps dip,
  turning the trend's oscillations into extra filled orders.
- **Pace keeper.** If fills fall behind one per twelve bars, the bot buys
  one small tranche on a stabilising dip — never into a waterfall — and
  exits it on a small bounce, a stop, or a timeout, so quiet windows still
  produce the trades the race's guardrails ask for (at least 20 trades,
  maximum drawdown at most 25%).

On the kit's frozen 24-hour dev window the bot clears the dev gate with a
comfortably positive net PnL, dozens of trades and a maximum drawdown far
under the guardrail. It is fully deterministic: no clock, no environment, no
randomness — two executions on the same data answer byte for byte the same.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the kit's `agent-fun/bars-replay/v1` SDK shim,
  copied byte for byte from the competition kit.
- `LICENSE` — MIT.

## Running it

The grader runs the bot as `python3 -P -s /bot/main.py`, feeding it
newline-delimited JSON on stdin and reading one reply per batch on stdout.
Locally, the competition kit grades it on the dev window with
`node cli/makefun.mjs grade-local --kit . --bot <this repo>`.
