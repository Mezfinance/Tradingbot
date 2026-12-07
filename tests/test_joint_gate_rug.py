"""joint_gate --rug-floor (12-07): rug only when SOL falls below x of SOL at N; else exit priced on real reserves."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "tenx"))
import joint_gate as jg  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402


def _rec(keep):
    rows, tok, sol = [], 1e9, 100.0
    for i in range(12):
        slot = 100 + i
        if slot == 106:                                   # LP pull: both sides out, price unchanged
            dt, ds = -tok * (1 - keep), -sol * (1 - keep)
            tok, sol = tok * keep, sol * keep
            rows.append([float(i), slot, "op", dt, ds, tok, sol, True])
            continue
        tok -= 1e6 * keep
        sol += 0.1 * keep
        rows.append([float(i), slot, "w%d" % i, -1e6 * keep, 0.1 * keep, tok, sol, True])
    return {"create_ts": 0.0, "txs": rows}


def _ret_at(rows, slot):
    for f, r, rs, n, trap in rows:
        if n == slot:
            return r, rs, trap
    return None


def test_rug_floor_prices_a_partial_pull_instead_of_minus_100(monkeypatch):
    monkeypatch.setattr(fl, "PULL_GUARD", True)
    rec = _rec(0.10)                                       # pull leaves 10% of the SOL
    old, _ = jg.pool_rows("P", rec, 0.0, {}, None, 3, 0.01, 0.005, 20.0)
    new, _ = jg.pool_rows("P", rec, 0.0, {}, None, 3, 0.01, 0.005, 20.0, rug_floor=0.05)
    r_old = _ret_at(old, 104)
    r_new = _ret_at(new, 104)
    assert r_old[0] == -1.0 and r_old[2]
    assert not r_new[2] and -1.0 < r_new[1] < r_new[0]    # sized exit pays impact in the thinner pool


def test_rug_floor_still_traps_a_near_total_pull(monkeypatch):
    monkeypatch.setattr(fl, "PULL_GUARD", True)
    rec = _rec(0.03)                                       # pull leaves 3% < 5%
    new, _ = jg.pool_rows("P", rec, 0.0, {}, None, 3, 0.01, 0.005, 20.0, rug_floor=0.05)
    r = _ret_at(new, 104)
    assert r[0] == -1.0 and r[2]
