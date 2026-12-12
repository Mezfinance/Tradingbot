import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import preT  # noqa: E402


def test_grid_funding_only_when_held_through_T():
    T = 1_800_000_000
    op = {T + m * 60: 100.0 for m in range(-3, 16)}
    op[T] = 101.0                            # price up into T
    g = preT.grid_from_bars(op, T, -0.01, 0.0, -1)     # short before negative funding
    assert abs(g[(1, 0)] - (-0.01)) < 1e-9             # exit at T: lost the 1% run-up, no funding
    assert abs(g[(1, 5)] - (-0.01)) < 1e-9             # flat price, short pays the 1% negative funding
    gl = preT.grid_from_bars(op, T, -0.01, 0.0, 1)     # long receives it
    assert abs(gl[(1, 5)] - 0.01) < 1e-9
    assert preT.lo90([(0.01, T + d * 86400) for d in range(5)]) > 0
