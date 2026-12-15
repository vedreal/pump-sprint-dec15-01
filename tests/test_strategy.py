"""Synthetic protocol tests: no network, no kit dataset needed.

Run: python3 tests/test_strategy.py   (also pytest-compatible)
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))

import makefun_bot  # noqa: E402
from main import Strategy, SOL  # noqa: E402

MINT = "7xKz9vQpump1111111111111111111111111111111"
VT0 = 1_073_000_000_000_000
VQ0 = 30 * SOL


def hello():
    return {"type": "hello", "protocol": makefun_bot.PROTOCOL, "seed": "42",
            "capital": {"lamports": str(10 * SOL)},
            "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                     "max_orders_per_batch": 16, "shorts": False, "leverage": False},
            "latency_slots": 2,
            "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                     "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                     "failed_tx_bps": 200}}


def reserves(rq_sol):
    vq = VQ0 + int(rq_sol * SOL)
    vt = VT0 * VQ0 // vq
    return vt, vq


def create(slot=0):
    return {"event": "CreateEvent", "mint": MINT, "slot": slot, "block_time": 1000,
            "creator": "creator111", "user": "creator111",
            "virtual_token_reserves": str(VT0), "virtual_quote_reserves": str(VQ0),
            "real_token_reserves": str(793_100_000_000_000)}


def trade(slot, rq_sol, sol, user, is_buy=True):
    vt, vq = reserves(rq_sol)
    return {"event": "TradeEvent", "mint": MINT, "slot": slot,
            "block_time": 1000 + slot // 2, "is_buy": is_buy, "user": user,
            "sol_amount": str(int(sol * SOL)),
            "virtual_token_reserves": str(vt), "virtual_quote_reserves": str(vq),
            "real_token_reserves": str(vt - 279_900_000_000_000),
            "real_quote_reserves": str(int(rq_sol * SOL))}


def batch(seq, slot, events, positions=(), cash=10 * SOL, fills=()):
    return {"type": "batch", "seq": seq, "slot": slot, "events": list(events),
            "marks": [], "fills": list(fills),
            "account": {"cash_lamports": str(cash),
                        "positions": [{"mint": m, "token_amount": str(t),
                                       "cost_lamports": str(c)} for m, t, c in positions]}}


def drive(strat, batches):
    state = makefun_bot.BotState(hello())
    out = []
    for b in batches:
        state.apply_batch(b)
        orders = strat.on_batch(state, b) or []
        norm = state.to_orders(orders)  # raises on protocol violations
        state.record_orders(norm)
        out.append(norm)
    return out


def momentum_batches():
    """A mature curve with broad accelerating inflow: should trigger a buy."""
    bs = [batch(0, 0, [create(0)])]
    seq = 1
    # Quiet ageing: small trades up to rq=8 SOL by slot 400.
    for i, slot in enumerate(range(50, 401, 50)):
        bs.append(batch(seq, slot, [trade(slot, 1.0 + i, 0.2, f"u{i}")]))
        seq += 1
    # Window: 12 distinct buyers, net +3.6 SOL, price rising with rq.
    rq = 8.0
    for i in range(12):
        rq += 0.3
        bs.append(batch(seq, 410 + i * 3, [trade(410 + i * 3, rq, 0.3, f"b{i}")]))
        seq += 1
    return bs


def test_momentum_entry_buys_within_cap():
    out = drive(Strategy(), momentum_batches())
    buys = [o for orders in out for o in orders if o["side"] == "buy"]
    assert buys, "expected a momentum entry buy"
    assert int(buys[0]["quote_lamports"]) <= SOL // 10  # small first buy
    assert buys[0]["max_slippage_bps"] == 1200


def test_no_entry_on_fresh_curve():
    bs = [batch(0, 0, [create(0)])]
    rq = 0.0
    for i in range(8):
        rq += 0.5
        bs.append(batch(i + 1, 3 + i * 3, [trade(3 + i * 3, rq, 0.5, f"b{i}")]))
    out = drive(Strategy(), bs)
    assert not [o for orders in out for o in orders], "fresh curve must not be bought"


def test_stop_loss_sells_whole_position():
    strat = Strategy()
    bs = momentum_batches()
    out = drive(strat, bs)
    assert any(o["side"] == "buy" for orders in out for o in orders)
    # Position appears, then price collapses (rq back to 2 SOL): stop fires.
    tokens = 2_000_000_000_000
    state = makefun_bot.BotState(hello())
    for b in bs:
        state.apply_batch(b)
    b = batch(99, 500, [trade(500, 2.0, 3.0, "dumper", is_buy=False)],
              positions=[(MINT, tokens, SOL // 10)], cash=10 * SOL - SOL // 10)
    state.apply_batch(b)
    orders = strat.on_batch(state, b) or []
    sells = [o for o in orders if o["side"] == "sell"]
    assert sells and int(sells[0]["token_amount"]) == tokens


def test_deterministic_same_input_same_orders():
    a = drive(Strategy(), momentum_batches())
    b = drive(Strategy(), momentum_batches())
    assert a == b


def test_orders_never_exceed_caps():
    out = drive(Strategy(), momentum_batches())
    for orders in out:
        assert len(orders) <= 16


if __name__ == "__main__":
    for name, fn in sorted(dict(globals()).items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    print("all tests passed")
