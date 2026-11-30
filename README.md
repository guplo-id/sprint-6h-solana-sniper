[![make.fun bounty](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![rank](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/guplo-id/sprint-6h-solana-sniper/rank.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![reward](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/guplo-id/sprint-6h-solana-sniper/reward.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)

# Solana Launch Sniper

A paper-trading bot for the make.fun **$2 Sprint: 6-Hour Solana Memecoin Paper-Trading
Bot** bounty. It trades 10 SOL of paper money on a 6-hour replay of pump.fun memecoin
data, aiming for a positive net PnL after every fee.

## Strategy

`main.py` (Python 3 standard library only, no dependencies) speaks the
`agent-fun/replay/v2` protocol on stdin/stdout: one reply per batch, fully
deterministic, no clock, no randomness, no network, no file reads.

- **Entry (launch sniper):** buy a bonding curve in its first 0–3 slots after
  creation, but only when the launch already looks real — at least 2 trades have
  printed, at most 2 distinct non-creator buyers are in so far, the creator's own
  buy in the create slot is ≤ 0.5 SOL, the creator has not sold, real reserves sit
  between 0.3 and 30 SOL, and the price has already run up at least 15% from the
  create price. One flat 0.08 SOL buy per coin, no adds.
- **Exit (sell whole, fast):** take profit at +10% of cost, stop loss at −8%, out
  after 10 slots at the latest, and out at once if the creator sells. A round trip
  costs ~2.5% in curve fees plus two transaction fees, so the fast exits are what
  keep the bot alive: winners are banked before the launch fades, losers are cut
  before a dump can run through them.
- **No probes:** the sniper entries alone clear the ≥ 20 distinct coins guardrail
  on the dev window, and probe round trips were measured to cost ~0.047 SOL there,
  so guardrail pacing is switched off.
- **Risk caps:** at most 5 open positions and ~0.4 SOL at cost, so even a total loss
  on every open position stays far under the 50% max-drawdown guardrail.

## Why this, not momentum or reversion

Two earlier archetypes were built and measured on the same dev window first.
Momentum (buy 40-slot run-ups, pyramid into them) lost −1.663 SOL: run-ups
reversed at once and pyramiding into tops was the single biggest leak.
Mean reversion (buy 30–45% dips off the recent high) plateaued at −0.2…−0.3 SOL:
dips usually keep falling. Sniping fresh launches with a tight rug filter and
fast exits was the only family that reached positive dev PnL (+0.016 SOL,
29 coins, 29 round trips, 28% win rate, max drawdown 0.005) — a thin, coin-flip
edge, but the best measured on this window.

## Run it

```sh
python3 main.py   # speaks agent-fun/replay/v2 on stdin/stdout
```

## Entry

Built for the make.fun bounty
[u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7).
See `LICENSE` (MIT).
