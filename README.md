# SharpCurveSprinter

[![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/nonicon/SharpCurveSprinter/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/nonicon/SharpCurveSprinter/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

A capital-preserving paper-trading bot for pump.fun bonding curves, built
for make.fun's "Pump.fun 6h Paper Sprint: Sharpest Trading Bot Wins"
bounty. It manages a 10 SOL paper portfolio under the replay harness
(`agent-fun/replay/v2`): at most five open positions, orders capped at 1%
of a curve's real SOL reserve, two slots of latency, and about 1.25% of
curve fees per round trip. It is ranked by net PnL over a six-hour window
and must finish above holding cash, round-trip at least 0.01 SOL on twenty
distinct coins, and keep drawdown under 50%.

## Strategy

Backtests on the kit's development window showed that most momentum bought
near a curve's high is exit liquidity for earlier wallets, and that churn
compounds the fee drag. So the bot trades rarely and small, in three
sleeves:

- **Core** — curves already carrying 45+ SOL of real reserve with fresh net
  buy flow, broad participation, low sell share, and price pressing near
  its high toward graduation. The only sleeve allowed real size (up to
  0.60 SOL, pyramided into strength). Tight trailing stop, hard stop,
  partial take-profit, and a short stale clock bank the graduation push
  and leave the reversal.
- **Sniper** — very young curves (3–45 slots) with strong, broad early
  demand and a creator who has not sold, taken at 0.025 SOL with a fast
  take-profit, hard stop, and a 120-slot clock. Most fail; each failure is
  cheap, and the sleeve doubles as guardrail coverage.
- **Probe** — minimum-size (0.0115 SOL) round trips on liquid curves, paced
  across the window only as needed to clear the twenty-coin guardrail.

A risk governor watches estimated equity: past a 0.45 SOL loss budget only
probes trade, and past a 0.70 SOL gain the bot de-risks to protect a finish
above cash. Total position cost is capped at 1.5 SOL.

On the kit's 24-hour development window, split into four fresh six-hour
quarters in a local replay simulator implementing the harness rules
(latency, exact-in fills, fees, self-impact, completion and flattening),
the bot finished at roughly -0.01, -0.05, +0.19, and +0.15 SOL per quarter
with 40+ round-trip coins and under 1.1% drawdown in each — while the
kit's pilot momentum, sniper, and reversion baselines all lost money on
the full dev window.

## Layout

- `main.py` — the bot (Python 3.13, standard library only). The grader runs
  it as `python3 -P -s /bot/main.py`.
- `vendor/makefun_bot.py` — the kit's Python protocol shim, vendored
  unchanged; it owns the wire format and keeps `state` current.

The bot is deterministic: no clock, no randomness, no network — a pure
function of the batches it receives, so both graded executions produce
byte-identical action logs.

## License

MIT — see [LICENSE](LICENSE).
