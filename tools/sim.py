"""Local replay simulator over the kit dev dataset (approximation).

Rebuilds batches from the kit's frozen dev events and executes the bot's
orders with 2-slot latency against constant-product virtual reserves,
1.25% curve fee, 0.000105 SOL tx fee, 1%-of-real-reserve buy cap, 5 open
positions, completion closes and end-of-window flatten. It is NOT the house
harness; it exists to compare parameter choices on equal footing and to
sanity-check guardrails (20 round-trip coins, drawdown) before submitting.

Usage: python3 tools/sim.py <kit_dir> [hours_offset] [hours] [key=value ...]
"""
import gzip
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vendor"))

import makefun_bot  # noqa: E402
from main import Strategy, SOL, CURVE_FEE  # noqa: E402

TX = 105_000


_CACHE = {}


def load_events(kit):
    if kit in _CACHE:
        return _CACHE[kit]
    events = []
    d = os.path.join(kit, "dataset", "events")
    for name in sorted(os.listdir(d)):
        with gzip.open(os.path.join(d, name), "rt") as f:
            for line in f:
                e = json.loads(line)
                events.append(e)
    events.sort(key=lambda e: (int(e["slot"]), int(e.get("chain_seq", 0))))
    _CACHE[kit] = events
    return events


def convert(e):
    out = {"event": e["event"], "mint": e["mint"], "slot": int(e["slot"]),
           "block_time": int(e["block_time"]) if e.get("block_time") else None}
    if e["event"] in ("CreateEvent", "TradeEvent"):
        out["virtual_token_reserves"] = e["virtual_token_reserves"]
        out["virtual_quote_reserves"] = e["virtual_quote_reserves"]
        out["real_token_reserves"] = e["real_token_reserves"]
    if e["event"] == "CreateEvent":
        out["creator"] = e.get("creator")
        out["user"] = e.get("user")
    if e["event"] == "TradeEvent":
        out["real_quote_reserves"] = e["real_quote_reserves"]
        out["sol_amount"] = e["sol_amount"]
        out["is_buy"] = e["is_buy"] in (True, "True", "true")
        out["user"] = e.get("user")
    return out


def run(kit, offset_h=0.0, hours=6.0, overrides=None, verbose=False):
    raw = load_events(kit)
    t0 = int(raw[0]["block_time"])
    lo, hi = t0 + offset_h * 3600, t0 + (offset_h + hours) * 3600
    raw = [e for e in raw if lo <= int(e["block_time"]) < hi]
    by_slot = defaultdict(list)
    for e in raw:
        by_slot[int(e["slot"])].append(e)
    slots = sorted(by_slot)
    if not slots:
        return None

    hello = {"type": "hello", "protocol": makefun_bot.PROTOCOL, "seed": "42",
             "capital": {"lamports": str(10 * SOL)},
             "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                      "max_orders_per_batch": 16, "shorts": False, "leverage": False},
             "latency_slots": 2,
             "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                      "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                      "failed_tx_bps": 200}}
    state = makefun_bot.BotState(hello)
    strat = Strategy(overrides)

    # Market truth: reserves per mint, advanced by recorded events and by
    # our own fills.
    mkt = {}          # mint -> [vt, vq, rq, complete]
    cash = 10 * SOL
    positions = {}    # mint -> [tokens, cost]
    pending_exec = []  # (exec_slot, order, decision_price)
    fills_next = []
    seq = 0
    peak_eq = 10.0
    max_dd = 0.0
    n_fills = 0
    rt_coins = set()
    bought = set()
    cid_n = 0
    last_tick = slots[0]

    def equity():
        eq = cash / SOL
        for mint, (tok, _c) in positions.items():
            vt, vq, _rq, _done = mkt[mint]
            eq += tok * vq / (vt + tok) / SOL * (1 - CURVE_FEE)
        return eq

    def execute(order, slot, decision_price):
        nonlocal cash, n_fills
        mint = order["mint"]
        fill = {"client_id": order["client_id"], "mint": mint, "side": order["side"],
                "status": "rejected", "reason": None, "decided_slot": slot - 2,
                "slot": slot, "quote_lamports": "0", "token_amount": "0",
                "fee_lamports": "0", "tx_fee_lamports": str(TX)}
        cash -= TX
        if mint not in mkt or mkt[mint][3]:
            fill["reason"] = "token_complete"
            return fill
        vt, vq, rq, _ = mkt[mint]
        price = vq / vt if vt else 0.0
        if order["side"] == "buy":
            q = int(order["quote_lamports"])
            if mint not in positions and len(positions) >= 5:
                fill["reason"] = "max_open_positions"; return fill
            if q > rq // 100 + q:  # cap checked at decision; allow drift
                pass
            if decision_price > 0 and price > decision_price * (1 + order["max_slippage_bps"] / 10000):
                fill["reason"] = "max_slippage"; return fill
            if cash < q:
                fill["reason"] = "insufficient_cash"; return fill
            net = q * (1 - CURVE_FEE)
            new_vq = vq + net
            new_vt = vt * vq / new_vq
            tokens = int(vt - new_vt)
            if tokens <= 0:
                fill["reason"] = "zero_amount"; return fill
            mkt[mint] = [new_vt, new_vq, rq + net, False]
            cash -= q
            pos = positions.setdefault(mint, [0, 0])
            pos[0] += tokens; pos[1] += q + TX
            if q >= SOL // 100:
                bought.add(mint)
            fill.update(status="filled", quote_lamports=str(q),
                        token_amount=str(tokens), fee_lamports=str(int(q * CURVE_FEE)))
        else:
            pos = positions.get(mint)
            if not pos or pos[0] <= 0:
                fill["reason"] = "insufficient_tokens"; return fill
            tokens = min(int(order["token_amount"]), pos[0])
            gross = tokens * vq / (vt + tokens)
            net = gross * (1 - CURVE_FEE)
            mkt[mint] = [vt + tokens, vq - gross, max(0.0, rq - gross), False]
            cash += int(net)
            pos[0] -= tokens
            if pos[0] == 0:
                del positions[mint]
                if mint in bought:
                    rt_coins.add(mint)
            fill.update(status="filled", quote_lamports=str(int(net)),
                        token_amount=str(tokens), fee_lamports=str(int(gross * CURVE_FEE)))
        n_fills += 1
        return fill

    batch_slots = []
    s = slots[0]
    slot_set = set(slots)
    while s <= slots[-1]:
        if s in slot_set or s - last_tick >= 25:
            batch_slots.append(s)
            last_tick = s
        s += 1

    for slot in batch_slots:
        # Execute due orders against reserves as of just before this slot's
        # recorded events (approximation of latency).
        due = [x for x in pending_exec if x[0] <= slot]
        pending_exec = [x for x in pending_exec if x[0] > slot]
        for _es, order, dprice in due:
            fills_next.append(execute(order, slot, dprice))
        events = []
        for e in by_slot.get(slot, []):
            ce = convert(e)
            events.append(ce)
            mint = e["mint"]
            if e["event"] == "CreateEvent":
                mkt[mint] = [float(e["virtual_token_reserves"]),
                             float(e["virtual_quote_reserves"]), 0.0, False]
            elif e["event"] == "TradeEvent":
                # Recorded reserves are truth, but keep our own impact if we
                # traded this mint: blend by taking recorded + our delta is
                # complex; recorded wins (our size is small vs the curve).
                prev = mkt.get(mint)
                mkt[mint] = [float(e["virtual_token_reserves"]),
                             float(e["virtual_quote_reserves"]),
                             float(e["real_quote_reserves"]),
                             prev[3] if prev else False]
            elif e["event"] == "CompleteEvent":
                if mint in mkt:
                    mkt[mint][3] = True
                if mint in positions:
                    tok, _c = positions.pop(mint)
                    vt, vq, rq, _ = mkt[mint]
                    cash += int(tok * vq / (vt + tok) * (1 - CURVE_FEE)) - TX
                    if mint in bought:
                        rt_coins.add(mint)
                    fills_next.append({"client_id": "_complete_1", "mint": mint,
                                       "side": "sell", "status": "filled", "reason": None,
                                       "decided_slot": slot, "slot": slot,
                                       "quote_lamports": "0", "token_amount": str(tok),
                                       "fee_lamports": "0", "tx_fee_lamports": str(TX)})
        marks = []
        for mint in positions:
            vt, vq, rq, _ = mkt[mint]
            marks.append({"mint": mint, "slot": slot,
                          "virtual_token_reserves": str(int(vt)),
                          "virtual_quote_reserves": str(int(vq)),
                          "real_token_reserves": str(int(vt)),
                          "real_quote_reserves": str(int(rq))})
        acct = {"cash_lamports": str(int(cash)),
                "positions": [{"mint": m, "token_amount": str(t), "cost_lamports": str(c)}
                              for m, (t, c) in positions.items()]}
        batch = {"type": "batch", "seq": seq, "slot": slot, "events": events,
                 "marks": marks, "fills": fills_next, "account": acct}
        fills_next = []
        seq += 1
        state.apply_batch(batch)
        orders = strat.on_batch(state, batch) or []
        # Validate + register like the shim, then queue for execution.
        norm = state.to_orders(orders)
        state.record_orders(norm)
        for o in norm:
            cid_n += 1
            curve = state.curves.get(o["mint"])
            dprice = (curve.virtual_quote_reserves / curve.virtual_token_reserves
                      if curve is not None and curve.virtual_token_reserves else 0.0)
            pending_exec.append((slot + 2, o, dprice))
        eq = equity()
        peak_eq = max(peak_eq, eq)
        if peak_eq > 0:
            max_dd = max(max_dd, 1 - eq / peak_eq)

    # Flatten whatever is left.
    for mint, (tok, _c) in list(positions.items()):
        vt, vq, rq, _ = mkt[mint]
        cash += int(tok * vq / (vt + tok) * (1 - CURVE_FEE)) - TX
        if mint in bought:
            rt_coins.add(mint)
    pnl = cash / SOL - 10.0
    return dict(pnl_sol=round(pnl, 4), max_dd=round(max_dd, 4),
                rt_coins=len(rt_coins), fills=n_fills, batches=seq,
                halted=strat.halted)


if __name__ == "__main__":
    kit = sys.argv[1]
    offset = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0
    hours = float(sys.argv[3]) if len(sys.argv) > 3 else 6.0
    ov = {}
    for a in sys.argv[4:]:
        k, v = a.split("=", 1)
        try:
            ov[k] = int(v)
        except ValueError:
            ov[k] = float(v)
    print(run(kit, offset, hours, ov))
