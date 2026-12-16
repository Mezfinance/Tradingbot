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
