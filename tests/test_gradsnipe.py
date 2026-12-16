import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "creationbuy"))
import gradsnipe as gs  # noqa: E402

NS = argparse.Namespace(seed_lo=50.0, seed_hi=100.0, tok_lo=1.9e8, tok_hi=2.2e8, max_sol_x=5.0)


def _mig(extra):
    return [[0, 100, "MIG", 2.069e8, 67.4, 2.069e8, 67.4, True, False]] + extra


def test_classify_and_trades():
    assert gs.classify_pool([[0, 100, "x", 1e9, 0.5, 1e9, 0.5, True, False]], NS)[0] == "not a migration"
    big = _mig([[0, 100, "B", -2.0e8, 3000.0, 6.9e6, 3067.4, True, False]])
    assert gs.classify_pool(big, NS)[0] == "suspect"
    # dump in slot 101 (SOL halves): old rule = -100%, new rule = priced at reserves
    rows = _mig([[0, 100, "a", -3.0e6, 1.0, 2.039e8, 68.4, True, False],
                 [0, 101, "d", 2.0e8, -40.0, 4.039e8, 28.4, True, False]])
    kind, info = gs.classify_pool(rows, NS)
    assert kind == "ok"
    new, n_c = gs.pool_trades(rows, info, 3, False)
    old, _ = gs.pool_trades(rows, info, 3, True)
    assert n_c == 1
    assert old["N first"][0] == -1.0
    assert -1.0 < new["N first"][0] < 0


def test_position_trades():
    # migration, migrator's own row, then outside buys a, b in slot C; later buys push price up
    rows = _mig([[0, 100, "MIG", 0.0, 0.0, 2.069e8, 67.4, True, False],
                 [0, 100, "a", -3.0e6, 1.0, 2.039e8, 68.4, True, False],
                 [0, 100, "b", -3.0e6, 1.0, 2.009e8, 69.4, True, False],
                 [0, 102, "c", -6.0e6, 2.1, 1.949e8, 71.5, True, False]])
    slotc = [[0, "MIG", 5000, 0, False, None], [0, "MIG", 5000, 0, False, None],
             [0, "x", 5000, 2000000, True, None],
             [0, "a", 6000, 1000000, False, None], [0, "b", 7000, 0, False, None]]
    kind, info = gs.classify_pool(rows, NS)
    res = gs.position_trades(rows, info, slotc, 4)
    assert res["behind outside #1"][1] == 0.001 and res["behind outside #2"][1] == 0.0
    assert res["behind outside #3"][0] is None
    g_mig, g1, g2 = (res[k][0][0] for k in ("behind migration", "behind outside #1", "behind outside #2"))
    assert g_mig > g1 > g2 > 0
    assert res["N+0.25"][0] is not None and res["N+0.5"][0] is not None


def test_size_trade():
    rows = _mig([[0, 100, "a", -3.0e6, 1.0, 2.039e8, 68.4, True, False],
                 [0, 101, "b", -3.0e7, 11.0, 1.739e8, 79.4, True, False]])
    kind, info = gs.classify_pool(rows, NS)
    small, big = (gs.size_trade(rows, info["ci"], 101, S, cost=0.0) for S in (0.5, 50.0))
    assert small > 0 and big / 50.0 < small / 0.5          # impact eats the % at size
    pulled = rows + [[0, 101, "p", -1.0e8, -40.0, 0.739e8, 39.4, True, False]]
    assert gs.size_trade(pulled, info["ci"], 101, 1.0) == -1.0


def test_jump_diag():
    x0, y0 = 67.4, 2.069e8
    sd = 45.0
    out = y0 - x0 * y0 / (x0 + sd)                       # real CP buy, price x ~2.8
    real = _mig([[0, 100, "a", -out, sd, y0 - out, x0 + sd, True, False]])
    fake = _mig([[0, 100, "MIG", -1.4e8, 0.0, y0 - 1.4e8, x0, True, False]])   # token side drops, no SOL in
    pools = []
    for n, (rows, ts) in enumerate(((real, 1), (fake, 2))):
        kind, info = gs.classify_pool(rows, NS)
        assert kind == "ok"
        pools.append((f"P{n}", ts, rows, info))
    txt = "\n".join(gs.jump_diag(pools, tmed=1))
    assert "time half 1: pools 1, with a jump 1" in txt and "buy 1" in txt
    assert "median 1.000" in txt                           # CP ratio of the real buy
    assert "time half 2: pools 1, with a jump 1" in txt and "other 1" in txt and "by the migrator's payer 1" in txt
    assert "pool P0" in txt and "pool P1" in txt
