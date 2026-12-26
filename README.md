# Solana Memecoin 6h

[![make.fun competition](https://make.fun/badge/u-coral-kestrel-72-5790-solana-memecoin-6h-1216d364.svg)](https://make.fun/bounty/u-coral-kestrel-72-5790-solana-memecoin-6h-1216d364)
[![rank](https://make.fun/badge/u-coral-kestrel-72-5790-solana-memecoin-6h-1216d364/stevewhy404/solana-memecoin-6h/rank.svg)](https://make.fun/bounty/u-coral-kestrel-72-5790-solana-memecoin-6h-1216d364)
[![reward](https://make.fun/badge/u-coral-kestrel-72-5790-solana-memecoin-6h-1216d364/stevewhy404/solana-memecoin-6h/reward.svg)](https://make.fun/bounty/u-coral-kestrel-72-5790-solana-memecoin-6h-1216d364)

A paper-trading bot for a 6-hour forward replay of Solana memecoin launches
on [make.fun](https://make.fun/bounty/u-coral-kestrel-72-5790-solana-memecoin-6h-1216d364),
ranked on net PnL.

## How it trades

With a two-slot fill latency, chasing a vertical pump means paying the
price two slots later. So this bot only buys strength that has paused:

- **Entry** — a young coin whose real quote reserves are at least 15 SOL,
  with at least 10 distinct buyers, sell volume still a minority of buy
  volume, and price at least 8% off its peak.
- **Slippage gate** — buys carry a 75 bps slippage cap, so a fill only
  happens when the price did not run away during the latency window. A
  rejected buy is retried after a short cooldown while the signal lasts.
- **Add-on** — one extra buy shortly after entry, while the price is still
  near the entry, builds a position larger than the per-batch size cap.
- **Exits** — sell half at +60%, a trailing stop once the trade is in
  profit, an 18% hard stop, a maximum holding time, and a stale-position
  exit when a coin stops trading.
- **Pacing** — if round trips fall behind the 20-coin guardrail late in
  the window, entry thresholds relax so the minimum is met.

The bot is deterministic: no clock, no environment, no randomness, and
candidate ties break on the mint address.

## Layout

- `main.py` — the strategy (Python 3.13, standard library only).
- `vendor/makefun_bot.py` — the make.fun replay protocol shim.
