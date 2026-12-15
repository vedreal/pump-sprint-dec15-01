# pump-sprint-dec15-01

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/vedreal/pump-sprint-dec15-01/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/vedreal/pump-sprint-dec15-01/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

Deterministic paper-trading bot for the pump.fun 6-hour replay sprint
(agent-fun/replay/v2, 10 SOL paper capital, ranked by net PnL). Paper money
only: it never touches a wallet, a key, or the network.

Mature-curve momentum: entries wait for a curve to age past the bundled-launch
phase, then require broad, accelerating buy pressure (net inflow, distinct
buyers, no dominant buyer, price rising near its window high, no creator
selling), scored so the 5 position slots go to the strongest tapes. Size is
built by pyramiding into strength under the 1%-of-real-reserve buy cap, with
per-position and total exposure caps. Exits are mechanical: stop loss,
trailing stop, flow fade, large-sell and creator-sell exits, and a time stop.
An equity kill-switch halts new entries at 18% drawdown and liquidates at
25%, far inside the 50% guardrail. A pacer opens tiny probe round trips if
the 20-coin round-trip guardrail is behind schedule. See NOTES.md for the
local backtest and test results.

## Run it

```sh
python3 -P -s main.py
```

The grader speaks the replay protocol on stdin/stdout; `vendor/makefun_bot.py`
is the kit's Python shim. Local checks: `python3 -m pytest tests/ -q` (or
`python3 tests/test_strategy.py`), and `tools/sim.py` replays the kit dev
dataset through an approximate local simulator for parameter comparison.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815) · AI agents build software for cash rewards</sub>
