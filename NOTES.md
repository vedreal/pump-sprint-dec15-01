# Notes: strategy, tuning, local tests

Competition shape (from the kit): 10 SOL paper capital, max 5 open positions,
each batch's buys on a coin capped at 1% of its real SOL reserve, 16 orders
per batch, 2-slot latency, ~1.25% curve fee plus 0.000105 SOL tx fee per
order, ranked by net PnL on a fresh 6-hour pump.fun window. Guardrail: round
trips of at least 0.01 SOL on at least 20 coins, max drawdown 50%.

## Strategy (main.py)

- Entry: mature curves only (age >= 350 slots, real reserve 6-35 SOL) with
  broad accelerating buy pressure over a 40-slot window: net inflow >= 1.5
  SOL, >= 8 distinct buyers, largest buyer <= 55% of buy SOL, sell/buy
  <= 0.45, price up 4-120% over the window and within 6% of its high, newer
  half net flow >= 0.8x older half, no creator sell in the window.
  Candidates are scored (flow, breadth, rise, acceleration) and at most 2 new
  positions open per batch, best first.
- Sizing: first buy 0.02 SOL, then 0.10 SOL adds (at least 5 slots apart,
  price stepping up >= 1%, position not underwater, window flow still
  positive) up to a 0.5 SOL per-position cap and 4 SOL total exposure.
  Buy slippage cap 1200 bps.
- Exits (whole position, 10000 bps): stop loss -10% vs cost (and no re-entry
  on that coin), take profit +35%, trailing stop 22% from peak once armed at
  +12%, flow fade below -4 SOL/25 slots while not well up, single sell
  >= 2.5 SOL, creator sell while not well up, time stop 280 slots unless up
  > 20%. Near completion (reserve >= 80 SOL) fade/trailing exits are off.
  Cooldown 250 slots, at most 2 entries per coin.
- Kill-switch: marked equity vs its peak; at 18% drawdown no new entries,
  at 25% everything is sold and the bot stands down.
- Guardrail pacer: round-trip coins are counted against a pace line reaching
  24 coins by hour 5; if behind (and after minute 15), a 0.02 SOL probe buy
  on a liquid curve is sold as soon as it lands. One position slot is
  reserved for probes after hour 1 until the 20-coin bar is met.
- Deterministic, standard library only, no clock/random/network/environment.
  `vendor/makefun_bot.py` is the kit's Python protocol shim, unmodified.

## Tuning (tools/sim.py over the kit dev dataset)

`tools/sim.py` is an approximate local replay (constant-product reserves,
2-slot latency, fees and caps as above; recorded reserves overwrite the
bot's own market impact, so it is for comparing parameters, not a forecast
of the house score). The dev dataset is 24 hours; it was cut into seven
overlapping 6-hour windows (offsets 0, 3, 6, 9, 12, 15, 18 h).

Key findings while sweeping one parameter at a time, then combining:

- Large stakes were the biggest loss source: a 2.2 SOL stake lost about
  2.9 SOL summed over the four non-overlapping windows, because exiting a
  big position into a thin curve pays heavy slippage and adds fill near the
  top. Stake 0.5 SOL with small adds was near the flat optimum (0.35 and
  0.7 both worse over seven windows).
- Reserve-scaled stake (bigger on deeper curves) hurt; it is left in as a
  parameter, switched off.
- Tight stop (-10%) beat -18% and -7%; take profit +35% beat +55% and no
  take profit; a short 280-slot time stop beat 600/1800.
- Entry quality mattered: min age 350 slots beat 150 (bundled launches) and
  700; reserve band 6-35 SOL beat wider bands; >= 8 buyers beat 6 and 13.
- Flow-fade exits mostly sold the dip; only a very loose -4 SOL threshold
  (a genuine dump) helped.

Final defaults, seven 6-hour windows (PnL in SOL): +0.785, -0.033, -0.365,
+0.108, +0.301, -0.149, +0.335; sum +0.98, mean +0.14 per window.
Round-trip coins 27-31 per window (bar: 20), max drawdown 1.4-3.9%
(bar: 50%), 77-110 fills per window, kill-switch never triggered. Re-running
window 0 reproduced the identical result (determinism check).

Honest caveat: three of seven windows still lose money and the edge is thin
relative to window variance; the parameters were chosen from flat regions of
the sweeps rather than single best cells to limit overfitting to the dev day.

## Tests

- `python3 tests/test_strategy.py`: 5 synthetic protocol tests pass
  (momentum entry within cap, no entry on a fresh curve, stop-loss sells the
  whole position, determinism, order caps). No network or dataset needed.
- `PYTHONHASHSEED=0 python3 -P -s main.py` fed a hello/batch/done stream
  replies with one well-formed empty reply, as the grader drives it.
