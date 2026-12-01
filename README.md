# Slope-Gated Rider — BTC scalp race 4h entry

A long-only trading bot for make.fun's BTC scalp race on 1-minute bars
(competition `btc-race-4h-20261201-1000`), speaking
agent-fun/bars-replay/v1 through the kit's Python shim
(`vendor/makefun_bars.py`, a byte-for-byte copy of the kit SDK).

## Strategy

- **Trend rider (core).** While the close holds above the 120-bar EMA, the
  30-bar EMA is above it too, and the 120-bar EMA has actually risen over
  the last 30 bars (a slope gate that keeps the rider out of sideways
  ranges), stay long with 90% of equity — entered on a shallow pullback or
  a fresh 60-bar high. Exit only on a confirmed regime break, a wide
  trailing exit, or a catastrophe stop. The dev window drifts up
  (buy-and-hold makes about +2.9%); this leg is what captures it without
  the churn that kills crossover bots on the same window.
- **Trim ladder.** The race guardrail needs at least 20 filled orders in
  240 bars, so while riding, the bot trims a fifth of the position into
  small gains and buys the slice back on a small pullback (or after 20
  bars in the trend): real fills that keep the position on.
- **Dip-ladder (off-trend).** Outside an uptrend, buy deep pullbacks versus
  the 30-bar EMA once the fall stops, top up once if it dips further, and
  exit fast — at one-minute horizons the quick rebounds are the ones that
  pay. A pacer that tracks the guardrail's fill pace adds small, quick
  pace scalps on shallow dips when fills fall badly behind.

Everything is integer bps arithmetic on closed bars: no clock, no
environment, no randomness — the two graded executions are byte-identical.

## Local grade (dev window, kit grade-local, driver process)

- Net PnL **+18.73 USDC**, at 2x fees **+13.35 USDC**
- 59 trades, max drawdown 0.73%, exposure 43.4%
- Per 4-hour block: −2.11 / +1.05 / +1.15 / +3.57 / +11.12 / +5.33 USDC
  (replica accounting; official total above)

## Run

The grader runs `python3 -P -s /bot/main.py` (Python 3.13, stdlib only).
Locally: `node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot <this repo>`.
