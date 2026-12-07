"""Offline checks for research/washscan/washscan.py: block grouping, pool build, clock rule, CP trade maths."""
import importlib.util
import io
import json
import pathlib

_p = pathlib.Path(__file__).resolve().parents[1] / "research" / "washscan" / "washscan.py"
_spec = importlib.util.spec_from_file_location("washscan", _p)
ws = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ws)

SOL, MINT = ws.SOL, "Tok1111111111111111111111111111111111111pump"
PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"


def _bal(i, mint, owner, amt, dec=9):
    return {"accountIndex": i, "mint": mint, "owner": owner,
            "uiTokenAmount": {"amount": str(amt), "decimals": dec}}


def _swap_tx(payer, q0, b0, dq, fee=0.0025):
    """A buy of dq quote into a constant-product pool (q0, b0) owned by 'pool1'."""
    dx = int(b0 * dq * (1 - fee) / (q0 + dq * (1 - fee)))
    keys = [payer, "vaultQ", "vaultB", "userB", PUMPSWAP]
    tx = {"transaction": {"message": {"accountKeys": keys, "instructions": [{"programIdIndex": 4}]},
                          "signatures": ["s"]},
          "meta": {"err": None, "fee": 5000, "preBalances": [0] * 5, "postBalances": [0] * 5,
                   "innerInstructions": [],
                   "preTokenBalances": [_bal(1, SOL, "pool1", q0), _bal(2, MINT, "pool1", b0, 6),
                                        _bal(3, MINT, payer, 0, 6)],
                   "postTokenBalances": [_bal(1, SOL, "pool1", q0 + dq), _bal(2, MINT, "pool1", b0 - dx, 6),
                                         _bal(3, MINT, payer, dx, 6)]}}
    return tx, q0 + dq, b0 - dx


def _write(tmp, plan):
    """plan: {slot: dq or None}; one window starting at the first slot."""
    q, b = 100 * 10 ** 9, 10 ** 15
    slots = sorted(plan)
    lines = []
    for s in range(slots[0], slots[-1] + 1):
        txs = []
        if plan.get(s):
            tx, q, b = _swap_tx("bot", q, b, plan[s])
            txs.append(tx)
        blk = {"transactions": txs, "blockTime": 1_700_000_000 + s}
        lines.append({"slot": s, "t": blk["blockTime"], "win": 0, "wstart": slots[0], "ntx": len(txs),
                      "g": ws.block_groups(blk)})
    path = tmp / "ws.jsonl"
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return path


def test_groups_and_pool_build(tmp_path):
    path = _write(tmp_path, {100: 3 * 10 ** 9, 101: 3 * 10 ** 9})
    recs = ws.load(str(path))
    pools, win_slots, _t = ws.build(recs)
    assert len(pools) == 1
    pl = next(iter(pools.values()))
    assert pl.qmint == SOL and pl.bmint == MINT and len(pl.swaps) == 2 and pl.swaps[0][2] == 1
    assert ws.venue_of(pl) == "PumpSwap-grad"
    assert abs(statistics_median(pl.fees) - 0.0025) < 1e-3


def statistics_median(xs):
    import statistics
    return statistics.median(xs)


def test_clock_fire_and_trade(tmp_path):
    big = 3 * 10 ** 9                          # 3% of 100 SOL -> ~6% price move per leg
    plan = {s: big for s in (100, 102, 104, 106)}
    plan[108] = big                            # the predicted leg lands
    plan[120] = None
    recs = ws.load(str(_write(tmp_path, plan)))
    pools, _ws, _t = ws.build(recs)
    pl = next(iter(pools.values()))
    ser = ws.Series(pl, True)
    fires = ws.clock_fires(ser)
    assert fires and fires[0][0] == 107 and fires[0][1] == 2 and fires[0][2] > 0.05
    t = ws.trade(ser, 107, 2, 0.002, 0.005, 0, 120)
    assert t is not None and t[2] == 1 and t[0] > 0.03     # caught the next buy leg after fees
    out = io.StringIO()
    ws.report(str(_write(tmp_path, plan)), 100.0, 0.0025, out=out)
    assert "5%+" in out.getvalue() and "PumpSwap-grad" in out.getvalue()


def test_netted_wash_txs_stay_out_of_the_lp_fee():
    class P:
        fees = [0.0025, 0.0026, 0.0024, 0.30, 0.45]
    assert abs(ws.pool_fee(P) - 0.0025) < 1e-4
    assert abs(ws.netted_share(P) - 0.4) < 1e-9
