# Clean Hourly Solana Paper Bot

[![make.fun bounty](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/Humaedi95/clean-hourly-solana-paper-bot-06360413/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/Humaedi95/clean-hourly-solana-paper-bot-06360413/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)

A deterministic, long-only momentum bot for the
`agent-fun/bars-replay/v1` hourly-bar replay protocol. It trades seven
Solana-ecosystem symbols (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF)
against USDC paper capital over a 72-hour unseen window, and is scored by
net PnL against an equal-weight buy-and-hold baseline.

## How it speaks the protocol

The harness sends a `hello` message (universe, price/qty scales, capital,
caps, fees, warmup length), then one `batch` per hourly bar carrying that
bar's OHLC data and the account state. The bot answers each batch with one
reply line echoing the batch `seq` and listing its `orders`. Orders fill
at the next bar's open, so all decisions use closes only. Warmup bars are
recorded as history and answered with no orders. Buy orders carry
`notional_quote_units`, sell orders carry `qty`, and every order carries a
bounded `max_slippage_bps` of 400 — generous enough that normal hourly
moves do not get orders rejected, bounded enough to avoid terrible fills.

## Strategy

The final window is unseen, so the design favours robustness over fitting
the dev window: round parameters, slow trading, hard risk caps.

- **Signal.** Each symbol is scored by a blend of 6h (50%), 12h (30%) and
  24h (20%) returns, minus half its hourly-return volatility over the last
  day. A steady climb therefore outranks a one-bar spike, and the blend
  still works when only part of the history exists.
- **Portfolio.** Hold the top four symbols whose score clears a 0.4% trend threshold, each at
  24% of equity — just under the 25% per-symbol cap, leaving drift room
  so buys are not rejected at the next open. Concentrating in current
  winners is how the bot can beat equal-weight buy-and-hold in a rising
  market; when no symbol scores positive, it holds cash instead, which
  is how it beats buy-and-hold in a falling one.
- **Opening.** If the scored window starts with no warmup history, the
  bot first deploys equal-weight (13% per symbol, ~91% invested) to
  mirror the baseline rather than sit in cash, then rotates into momentum
  leaders as bars accumulate. With warmup history it goes straight to the
  momentum portfolio.
- **Rebalancing.** Every twelve bars, and only when a position is at least
  ~3% of equity from target, so the 10 bps fee + 5 bps slippage per side
  does not churn away the edge. Because sale proceeds cannot fund buys in
  the same reply, a rotation that needs the cash finishes its buys on the
  following bar.
- **Risk guards.** A 10% trailing stop (with negative 6h momentum) exits a
  position between rebalances; exposure scales down as equity drawdown
  passes 8% and 12%; at 18% drawdown everything is flattened with a
  12-bar cooldown — all well inside the 25% drawdown guardrail. A
  late-window check forces a fine-grained rebalance if fewer than eight
  trades have happened, protecting the minimum-trades guardrail.

## Running it

Pure Python 3.13 standard library, no dependencies:

```sh
python3 main.py
```

It reads newline-delimited JSON (`hello`, then `batch` messages, then
`done`) on stdin and writes one reply JSON line per batch on stdout,
flushed immediately. It reads no clock, environment, or randomness, so two
runs over the same bars are byte-identical.

## License

MIT — see [LICENSE](LICENSE).
