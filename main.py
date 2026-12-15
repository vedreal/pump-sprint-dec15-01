"""Pump.fun 6H paper sprint bot (agent-fun/replay/v2). Paper money only.

Strategy: mature-curve momentum with scored entries, pyramiding into strength,
hard risk caps and a guardrail pacer.

Why this shape (10 SOL capital, max 5 open positions, each buy capped at 1% of
the curve's real SOL reserve, 2-slot latency, ~1.25% curve fee + 0.000105 SOL
tx fee per order, ranked by net PnL over a fresh 6-hour window, guardrail:
round trips of >= 0.01 SOL on >= 20 coins, max drawdown 50%):

* Fresh launches are mostly bundled clusters that dump, so entries wait until
  a curve is mature (>= 350 slots old) and already holds real SOL. The signal
  then demands broad, accelerating buy pressure in a short window: net inflow,
  several distinct buyers, no single dominant buyer, price rising but not
  already vertical, price near its window high, and no creator selling.
  Candidates are scored and only the best few per batch are taken, so the 5
  position slots go to the strongest tapes rather than the first ones seen.
* The 1%-of-reserve cap means size must be built over many batches. The first
  buy is small (false starts stay cheap); adds follow only while price steps
  up, the position is not underwater and net flow stays positive, up to a
  per-position stake cap and a total exposure cap well under capital.
* Exits are mechanical: stop loss vs cost, trailing stop once armed, flow
  fade, a single large sell, creator selling, and a time stop that only
  extends while the position is clearly winning. Sells go out whole with
  wide slippage: on a bonding curve, getting out beats getting a price.
* Risk kill-switch: marked equity is tracked against its peak; past an 18%
  drawdown no new entries open, past 25% everything is sold and the bot
  stands down. That keeps the 50% guardrail far away even in a bad window.
* Guardrail pacer: filled round-trip coins are counted against a pace line
  over the 6 hours. If main entries are not covering the 20-coin bar, tiny
  probe round trips (0.02 SOL buy, sell as soon as it lands) on liquid
  curves fill the gap; their expected cost is a few ten-thousandths of SOL.

Deterministic: no clock, no randomness, no network, no environment reads.
Iteration is over insertion-ordered dicts and explicitly sorted candidates,
so the two graded executions produce byte-identical action logs.
Standard library only; the wire shim is vendored in vendor/makefun_bot.py.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
CURVE_FEE = 0.0125  # 95 bps protocol + 30 bps creator fallback

PARAMS = dict(
    # entry signal
    window=40,            # slots of tape the signal reads
    min_age=350,          # slots since CreateEvent before entry
    min_rq=6.0,           # real SOL reserve bounds at entry
    max_rq=35.0,
    min_net=1.5,          # net SOL inflow over the window
    min_buys=4,
    min_buyers=8,
    min_up=0.04,          # price rise over the window
    max_up=1.20,
    near_high=0.94,       # price >= this share of window high
    accel=0.8,            # newer-half net >= accel * older-half net
    max_buyer_share=0.55, # largest buyer share of window buy SOL
    max_sell_ratio=0.45,  # sell SOL / buy SOL in window
    max_new_per_batch=2,
    # sizing
    initial_sol=0.02,
    add_sol=0.10,
    add_delay=5,          # slots between adds
    add_step=0.01,        # price must step up this much since last add
    stake_sol=0.5,        # per-position cap at cost
    stake_rq_ref=0.0,     # optional reserve scaling; off (hurt in backtest)
    max_exposure=4.0,     # total at-cost cap across positions
    min_buy_sol=0.02,
    buy_slip_bps=1200,
    # exits
    stop_loss=0.10,
    take_profit=0.35,     # sell whole position at this gain vs cost
    trail_arm=0.12,
    trail=0.22,
    fade_window=25,
    fade_net=-4.0,        # exit if net flow below this and not well up
    big_sell_sol=2.5,
    max_hold=280,         # slots; extends while up > hold_if_up
    hold_if_up=0.20,
    ride_rq=80.0,         # near completion: no fade/trail exit
    cooldown=250,
    max_entries=2,
    # risk kill-switch (fractions of the 10 SOL capital / peak equity)
    dd_no_new=0.18,
    dd_liquidate=0.25,
    # guardrail pacer
    target_coins=24,
    pace_secs=18000,      # reach the coin target by hour 5 of 6
    probe_sol=0.02,
    probe_min_rq=4.0,
)


class Tape:
    __slots__ = ("created", "creator", "trades", "entries", "last_exit",
                 "stopped_out", "creator_sold_at")

    def __init__(self):
        self.created = None
        self.creator = None
        self.trades = deque()  # (slot, is_buy, sol, user, price)
        self.entries = 0
        self.last_exit = -10**12
        self.stopped_out = False
        self.creator_sold_at = -10**12


class Held:
    __slots__ = ("opened", "peak_value", "invested", "exiting", "filled",
                 "last_add_slot", "last_add_price", "last_value", "is_probe",
                 "stake_cap")

    def __init__(self, slot, invested, price, is_probe=False, stake_cap=0.0):
        self.opened = slot
        self.peak_value = 0.0
        self.invested = invested
        self.exiting = False
        self.filled = False
        self.last_add_slot = slot
        self.last_add_price = price
        self.last_value = 0.0
        self.is_probe = is_probe
        self.stake_cap = stake_cap


class Strategy:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.tapes = {}
        self.held = {}
        self.probes = set()
        self.bought_coins = set()   # mints with a filled buy >= 0.01 SOL
        self.closed_coins = set()   # of those, fully exited (round trip)
        self.first_time = None
        self.last_time = None
        self.first_slot = None
        self.peak_equity = None
        self.halted = False
        self.batch_no = 0

    # -- tape helpers -----------------------------------------------------
    def tape_of(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = Tape()
            self.tapes[mint] = t
        return t

    def flow(self, tape, now, window):
        net = 0.0
        for slot, is_buy, sol, _user, _price in reversed(tape.trades):
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net

    def signal_score(self, tape, now, rq_sol):
        """Return a score > 0 when the entry signal holds, else None."""
        p = self.p
        if rq_sol < p["min_rq"] or rq_sol > p["max_rq"]:
            return None
        if tape.created is None or now - tape.created < p["min_age"]:
            return None
        if now - tape.creator_sold_at <= p["window"]:
            return None
        window = p["window"]
        mid = now - window / 2.0
        buy_sol = sell_sol = net_old = net_new = 0.0
        buys = 0
        start_price = -1.0
        high = 0.0
        last = 0.0
        by_user = {}
        for slot, is_buy, sol, user, price in tape.trades:
            if slot <= now - window:
                start_price = price
                continue
            if start_price < 0:
                start_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buys += 1
                by_user[user] = by_user.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buys < p["min_buys"] or len(by_user) < p["min_buyers"]:
            return None
        net = buy_sol - sell_sol
        if net < p["min_net"] or start_price <= 0 or last <= 0:
            return None
        if buy_sol > 0 and sell_sol / buy_sol > p["max_sell_ratio"]:
            return None
        up = last / start_price - 1.0
        if up < p["min_up"] or up > p["max_up"]:
            return None
        if last < high * p["near_high"]:
            return None
        if net_new <= 0 or net_new < p["accel"] * net_old:
            return None
        top = max(by_user.values()) if by_user else 0.0
        if buy_sol > 0 and top / buy_sol > p["max_buyer_share"]:
            return None
        # Score: flow strength and breadth, discounted for a late entry.
        score = (net * 1.0 + len(by_user) * 0.15 + buys * 0.05
                 + min(up, 0.6) * 1.5 - max(0.0, up - 0.6) * 1.0
                 + (net_new / (abs(net_old) + 0.5)) * 0.3)
        return score

    # -- main callback ----------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        now = batch["slot"]
        self.batch_no += 1
        if self.first_slot is None:
            self.first_slot = now
        capital = int(state.hello["capital"]["lamports"]) / SOL
        tx = state.tx_fee_lamports() / SOL
        max_orders = state.hello["caps"]["max_orders_per_batch"]
        max_open = state.hello["caps"]["max_open_positions"]

        for f in batch["fills"]:
            cid = f["client_id"]
            if cid.startswith("_"):
                # Harness close (complete/flatten/writeoff): round trip done.
                if f["mint"] in self.bought_coins:
                    self.closed_coins.add(f["mint"])
                continue
            if f["status"] == "filled" and f["side"] == "buy":
                if int(f["quote_lamports"]) >= SOL // 100:
                    self.bought_coins.add(f["mint"])

        traded = []
        traded_set = set()
        big_sell = set()
        creator_sell = set()
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is not None:
                bt = int(bt)
                if self.first_time is None:
                    self.first_time = bt
                if self.last_time is None or bt > self.last_time:
                    self.last_time = bt
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                t = self.tape_of(mint)
                t.created = e["slot"]
                t.creator = e.get("creator") or e.get("user")
            elif kind == "TradeEvent":
                t = self.tape_of(mint)
                sol = int(e["sol_amount"]) / SOL
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                price = vq / vt if vt > 0 else 0.0
                is_buy = bool(e["is_buy"])
                t.trades.append((e["slot"], is_buy, sol, e.get("user"), price))
                if mint not in traded_set:
                    traded_set.add(mint)
                    traded.append(mint)
                if not is_buy:
                    if sol >= p["big_sell_sol"]:
                        big_sell.add(mint)
                    if t.creator is not None and e.get("user") == t.creator:
                        t.creator_sold_at = e["slot"]
                        creator_sell.add(mint)
        # Prune tapes: drop trades older than the signal needs, and forget
        # long-dead curves we do not hold (keeps memory and scans bounded).
        keep_from = now - (p["window"] + p["fade_window"] + 10)
        for mint in traded:
            t = self.tapes[mint]
            while t.trades and t.trades[0][0] <= keep_from:
                t.trades.popleft()
        if self.batch_no % 2000 == 0 and len(self.tapes) > 3000:
            dead = [m for m, t in self.tapes.items()
                    if m not in self.held and m not in self.probes
                    and (not t.trades or t.trades[-1][0] < now - 3000)]
            for m in dead:
                del self.tapes[m]

        pending_by_mint = {}
        for po in state.pending.values():
            pending_by_mint.setdefault(po.order["mint"], []).append(po.order["side"])

        # Marked equity for the kill-switch.
        equity = state.cash / SOL
        values = {}
        for mint, pos in state.positions.items():
            curve = state.curves.get(mint)
            if curve is None or curve.virtual_token_reserves <= 0:
                values[mint] = pos.cost_lamports / SOL
            else:
                tokens = pos.token_amount
                gross = tokens * curve.virtual_quote_reserves / (
                    curve.virtual_token_reserves + tokens) / SOL
                values[mint] = gross * (1.0 - CURVE_FEE) - tx
            equity += values[mint]
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 0.0
        if self.peak_equity and self.peak_equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
        if drawdown >= p["dd_liquidate"] or equity <= capital * (1.0 - p["dd_liquidate"]):
            self.halted = True

        orders = []

        # 1) Exits first: stops, trailing, fade, big/creator sell, time,
        #    probe unwind, and the kill-switch liquidation.
        for mint in list(self.held.keys()):
            h = self.held[mint]
            pos = state.positions.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.held[mint]
                    self.probes.discard(mint)
                    t = self.tape_of(mint)
                    if h.filled:
                        t.last_exit = now
                        if mint in self.bought_coins:
                            self.closed_coins.add(mint)
                    else:
                        t.entries = max(0, t.entries - 1)
                continue
            h.filled = True
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            value = values.get(mint, 0.0)
            cost = pos.cost_lamports / SOL
            if value > h.peak_value:
                h.peak_value = value
            h.last_value = value
            rq_sol = curve.real_quote_reserves / SOL
            riding = rq_sol >= p["ride_rq"]
            exit_now = h.exiting or h.is_probe or self.halted
            if not exit_now and cost > 0 and value < cost * (1.0 - p["stop_loss"]):
                exit_now = True
                self.tape_of(mint).stopped_out = True
            if not exit_now and cost > 0 and value >= cost * (1.0 + p["take_profit"]):
                exit_now = True
            if (not exit_now and not riding and cost > 0
                    and h.peak_value >= cost * (1.0 + p["trail_arm"])
                    and value < h.peak_value * (1.0 - p["trail"])):
                exit_now = True
            if not exit_now and not riding:
                t = self.tape_of(mint)
                if (self.flow(t, now, p["fade_window"]) < p["fade_net"]
                        and value < cost * 1.05):
                    exit_now = True
                elif mint in big_sell and value < h.peak_value * 0.92:
                    exit_now = True
                elif mint in creator_sell and value < cost * 1.10:
                    exit_now = True
            if (not exit_now and now - h.opened > p["max_hold"]
                    and value < cost * (1.0 + p["hold_if_up"])):
                exit_now = True
            if not exit_now:
                continue
            h.exiting = True
            if "sell" in pending_by_mint.get(mint, ()):
                continue
            if len(orders) >= max_orders:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": 10_000})

        # Positions the harness opened that we do not track (should not
        # happen): adopt them so exits still apply.
        for mint, pos in state.positions.items():
            if mint not in self.held and mint not in pending_by_mint:
                curve = state.curves.get(mint)
                price = 0.0
                if curve is not None and curve.virtual_token_reserves > 0:
                    price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                self.held[mint] = Held(now, pos.cost_lamports / SOL, price)

        if self.halted:
            return orders

        # 2) Entries and pyramid adds, best signal first.
        free = state.free_cash_lamports() / SOL
        # Account for orders already queued this batch.
        for o in orders:
            free -= tx
        slots_left = max_open - state.committed_position_count()
        exposure = sum(max(h.invested,
                           state.positions[m].cost_lamports / SOL
                           if m in state.positions else 0.0)
                       for m, h in self.held.items() if not h.is_probe)
        # Reserve one slot for guardrail probes until the coin bar is met
        # and the window is well under way.
        elapsed = self.elapsed_secs(now)
        coins_done = len(self.closed_coins)
        reserve_probe = 1 if (coins_done < 20 and elapsed > 3600
                              and slots_left > 0) else 0
        main_slots = slots_left - reserve_probe
        no_new = drawdown >= p["dd_no_new"]

        candidates = []
        for mint in traded:
            if mint in pending_by_mint or mint in self.probes:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            rq_sol = curve.real_quote_reserves / SOL
            h = self.held.get(mint)
            if h is not None:
                if h.is_probe or h.exiting or not h.filled:
                    continue
                if h.invested >= (h.stake_cap or p["stake_sol"]) - p["min_buy_sol"]:
                    continue
                if now - h.last_add_slot < p["add_delay"]:
                    continue
                if rq_sol > p["max_rq"] + 15.0:
                    continue
                price = (curve.virtual_quote_reserves
                         / curve.virtual_token_reserves
                         if curve.virtual_token_reserves > 0 else 0.0)
                if price < h.last_add_price * (1.0 + p["add_step"]):
                    continue
                pos = state.positions.get(mint)
                if pos is None:
                    continue
                if h.last_value < pos.cost_lamports / SOL * 0.98:
                    continue
                if self.flow(self.tape_of(mint), now, p["window"]) < 0.3:
                    continue
                candidates.append((1e6, mint, True))  # adds before new entries
            else:
                if no_new or main_slots <= 0:
                    continue
                t = self.tape_of(mint)
                if t.stopped_out or t.entries >= p["max_entries"]:
                    continue
                if now - t.last_exit < p["cooldown"]:
                    continue
                score = self.signal_score(t, now, rq_sol)
                if score is None:
                    continue
                candidates.append((score, mint, False))
        candidates.sort(key=lambda c: (-c[0], c[1]))

        new_opened = 0
        for _score, mint, is_add in candidates:
            if len(orders) >= max_orders:
                break
            curve = state.curves.get(mint)
            cap_sol = state.max_buy_lamports(mint) / SOL
            if is_add:
                h = self.held[mint]
                want = min(p["add_sol"], (h.stake_cap or p["stake_sol"]) - h.invested)
            else:
                if new_opened >= p["max_new_per_batch"] or main_slots <= 0:
                    continue
                want = p["initial_sol"]
            amount = min(cap_sol, want, p["max_exposure"] - exposure,
                         free - tx)
            if amount < p["min_buy_sol"]:
                continue
            lamports = int(amount * SOL)
            if lamports < int(p["min_buy_sol"] * SOL):
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": lamports,
                           "max_slippage_bps": p["buy_slip_bps"]})
            spent = lamports / SOL
            free -= spent + tx
            exposure += spent
            price = (curve.virtual_quote_reserves / curve.virtual_token_reserves
                     if curve.virtual_token_reserves > 0 else 0.0)
            if is_add:
                h = self.held[mint]
                h.invested += spent
                h.last_add_slot = now
                h.last_add_price = price
            else:
                rq_now = curve.real_quote_reserves / SOL
                scale = (min(2.0, max(0.6, rq_now / p["stake_rq_ref"]))
                         if p["stake_rq_ref"] > 0 else 1.0)
                self.held[mint] = Held(now, spent, price,
                                       stake_cap=p["stake_sol"] * scale)
                self.tape_of(mint).entries += 1
                main_slots -= 1
                slots_left -= 1
                new_opened += 1

        # 3) Guardrail pacer: tiny probe round trips if coin pace lags.
        if (not no_new and slots_left > 0 and len(orders) < max_orders
                and elapsed >= 900):
            pace = min(1.0, elapsed / p["pace_secs"]) if elapsed > 0 else 0.0
            need = int(p["target_coins"] * pace)
            # Coins already bought but not yet closed will count when sold.
            in_flight = len(self.bought_coins - self.closed_coins)
            if coins_done + in_flight < need and not self.probes:
                for mint in traded:
                    if mint in self.held or mint in pending_by_mint:
                        continue
                    if mint in self.bought_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / SOL < p["probe_min_rq"]:
                        continue
                    if state.max_buy_lamports(mint) < int(p["probe_sol"] * SOL):
                        continue
                    if free < p["probe_sol"] + 2 * tx:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(p["probe_sol"] * SOL),
                                   "max_slippage_bps": p["buy_slip_bps"]})
                    self.probes.add(mint)
                    self.held[mint] = Held(now, p["probe_sol"], 0.0,
                                           is_probe=True)
                    break
        return orders

    def elapsed_secs(self, now):
        if self.first_time is not None and self.last_time is not None:
            return max(0, self.last_time - self.first_time)
        if self.first_slot is not None:
            return max(0.0, (now - self.first_slot) * 0.4)
        return 0.0


_STRATEGY = Strategy()


def on_batch(state, batch):
    return _STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
