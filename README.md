# Sharpest Sprint — probe, arm, trail

[![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/aurorabelle788/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3-v1/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/aurorabelle788/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3-v1/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

Bounty: https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3

A deterministic Python 3 (stdlib only) bot for the `agent-fun/replay/v2`
harness: it reads hello/batch/done lines on stdin and answers each batch
with orders on stdout. No network, no clock, no randomness — the two
grading executions produce byte-identical order logs.

## Strategy

Most fresh pump.fun coins die quietly, and a round trip on one costs about
the two curve fees plus two tx fees. A small minority run several hundred
percent, and the run almost always starts in the first slots after
creation, announced by a large amount of real SOL landing on the curve
immediately. So the bot:

- **Probes narrow and early.** Only coins with at least 12 SOL of real
  reserves within 2 slots of creation (judged by the triggering trade's
  slot, not the batch slot), price no more than 3x the create price, and
  a creator who has not already loaded up. First buy is a small
  0.015 SOL probe, so a dud costs roughly a thousandth of a SOL.
- **Cuts the quiet ones fast.** An unarmed position is sold after 5
  slots, on a -12% stop, on a stall (no trades), or if the creator sells.
- **Arms winners and lets them run.** Once price is +22% over entry the
  position is armed: tape exits switch off, size is pyramided in three
  steps (at +25% / +60% / +120% price, while flow is net buying, up to
  ~0.54 SOL invested), there is deliberately no partial take-profit, and
  only a trailing stop (-22% from the peak price) or a 4.5x take-profit
  closes it. The payoff is convex by design: most probes bleed a little,
  a runner pays for all of them.
- **Keeps the guardrail pace.** If the strict filter passes too few coins
  to clear the 20-coin / 0.01 SOL round-trip bar inside 6 hours, minimum
  size probe round trips on liquid coins top the count up.

## Run

```
python3 main.py   # speaks agent-fun/replay/v2 on stdin/stdout
```

## License

MIT — see [LICENSE](LICENSE).
