"""Offline checks for research/washscan/washscan.py: block grouping, pool build, clock rule, CP trade maths."""
import importlib.util
import io
import json
import pathlib
import sys

_p = pathlib.Path(__file__).resolve().parents[1] / "research" / "washscan" / "washscan.py"
_spec = importlib.util.spec_from_file_location("washscan", _p)
ws = importlib.util.module_from_spec(_spec)
sys.modules["washscan"] = ws          # worker processes pickle functions by module name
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


def _lp_tx(q0, b0, q1, b1):
    """A non-swap tx moving both vaults the same way (LP withdraw), possibly not in proportion."""
    keys = ["lp", "vaultQ", "vaultB", PUMPSWAP]
    return {"transaction": {"message": {"accountKeys": keys, "instructions": [{"programIdIndex": 3}]},
                            "signatures": ["s"]},
            "meta": {"err": None, "fee": 5000, "innerInstructions": [],
                     "preTokenBalances": [_bal(1, SOL, "pool1", q0), _bal(2, MINT, "pool1", b0, 6)],
                     "postTokenBalances": [_bal(1, SOL, "pool1", q1), _bal(2, MINT, "pool1", b1, 6)]}}


def _write(tmp, plan):
    """plan: {slot: dq | None | ("hidden", dq) | ("lp", q_frac, b_frac)}; one window starting at the first slot.
    'hidden' = a real swap the scan never recorded; 'lp' = withdraw q_frac of quote and b_frac of base."""
    q, b = 100 * 10 ** 9, 10 ** 15
    slots = sorted(plan)
    lines = []
    for s in range(slots[0], slots[-1] + 1):
        txs = []
        v = plan.get(s)
        if isinstance(v, tuple) and v[0] == "hidden":
            _tx, q, b = _swap_tx("bot", q, b, v[1])
        elif isinstance(v, tuple) and v[0] == "lp":
            q1, b1 = int(q * (1 - v[1])), int(b * (1 - v[2]))
            txs.append(_lp_tx(q, b, q1, b1))
            q, b = q1, b1
        elif v:
            tx, q, b = _swap_tx("bot", q, b, v)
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


def test_fetch_with_worker_processes_and_resume(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake_call(self, method, params, tries=6):
        self.credits += 1
        if method == "getSlot":
            return {"result": 10_000_000}
        return {"result": 1_700_000_000 + params[0] // 4}

    def fake_block(rpc, slot):
        rpc.credits += 1
        if slot % 97 == 0:
            return None, {"code": -32007}
        tx, _q, _b = _swap_tx("bot", 100 * 10 ** 9, 10 ** 15, 10 ** 9)
        return {"transactions": [tx], "blockTime": 1_700_000_000 + slot}, None

    monkeypatch.setattr(ws.Rpc, "call", fake_call)
    monkeypatch.setattr(ws, "fetch_block", fake_block)
    monkeypatch.setenv("HELIUS_API_KEY", "x")
    out = tmp_path / "f.jsonl"
    args = ["--windows", "3", "--window-slots", "50", "--hours", "1", "--procs", "2", "--threads", "2",
            "--max-credits", "1000", "--out", str(out)]
    assert ws.main(args) == 0
    lines = out.read_text().splitlines()
    slots = {json.loads(x)["slot"] for x in lines}
    assert 140 <= len(slots) <= 150 and all(json.loads(x)["g"] for x in lines)
    # resume: nothing new to fetch, same windows kept
    assert ws.main(args + ["--resume"]) == 0
    assert len(out.read_text().splitlines()) == len(lines)


def _fire_plan():
    big = 3 * 10 ** 9
    plan = {s: big for s in (100, 102, 104, 106)}
    plan[108] = big
    plan[120] = None
    return plan


def test_stale_entry_from_an_unrecorded_swap_is_dropped(tmp_path):
    plan = _fire_plan()
    plan[107] = ("hidden", 3 * 10 ** 9)        # price moved at 107 but we never saw it: the N state is stale
    pools, _w, _t = ws.build(ws.load(str(_write(tmp_path, plan))))
    pl = next(iter(pools.values()))
    assert any(x[4] for x in pl.bal)           # the swap at 108 starts from balances we never saw
    ser = ws.Series(pl, True)
    assert 108 not in ser.ls                   # a move across a gap is not a leg
    assert ser.stale(107)
    assert ws.trade(ser, 107, 2, 0.002, 0.005, 0, 120) == ("x", "stale entry")


def test_non_swap_jump_in_the_hold_is_dropped(tmp_path):
    plan = _fire_plan()
    plan[108] = ("lp", 0.1, 0.5)               # 10% of quote, 50% of base leave: vault price +80%
    pools, _w, _t = ws.build(ws.load(str(_write(tmp_path, plan))))
    pl = next(iter(pools.values()))
    ser = ws.Series(pl, True)
    assert 108 in ser.nsj and 108 not in ser.ls
    assert ws.trade(ser, 107, 2, 0.002, 0.005, 0, 120) == ("x", "non-swap jump")
    assert pl.fees and all(-0.005 <= f <= 0.03 for f in pl.fees)   # the swaps themselves fit CP maths


def test_report_dump_and_clip(tmp_path):
    out = io.StringIO()
    ws.report(str(_write(tmp_path, _fire_plan())), 100.0, 0.0025, out=out, min_pool_usd=0, dump="PumpSwap-grad")
    txt = out.getvalue()
    assert "clip100" in txt and "(B2)" in txt and "(D) dump: PumpSwap-grad" in txt and "end of N 107" in txt


def test_exec_vs_vault_flags_fixed_price_sales():
    class P:
        swaps = [(1, 0, 1, 10, 1, 1000, 100, 1010, 99)]      # exec 10/1 = 10 vs vault 1000/100 = 10: match
    assert abs(ws.exec_vs_vault(P) - 1.0) < 1e-9
    P.swaps = [(1, 0, 1, 1, 1000, 1000, 100, 1001, 99)]      # fixed-price sale: exec 0.001 vs vault 10
    assert ws.exec_vs_vault(P) < 0.01
