"""12-04: live clock fires checked against Helius truth (research/clockcheck/check_live.py)."""
import importlib.util
import os

from tradingbot import flurry_study as fl
from tradingbot import wash_rhythm as wr

_P = os.path.join(os.path.dirname(__file__), "..", "research", "clockcheck", "check_live.py")
_spec = importlib.util.spec_from_file_location("check_live", _P)
cl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cl)


def _buy_rec(n=20, size=2.0, sol=100.0, tok=1e6):
    rows = []
    for slot in range(n):                       # one buy per slot: a clock-buys bot, g = 1, ~4% legs
        k = sol * tok
        new_sol = sol + size
        dtok = tok - k / new_sol
        sol, tok = new_sol, k / new_sol
        rows.append([0.0, slot, "bot", -dtok, size, tok, sol])
    return {"create_ts": 1.0, "txs": rows}


def test_compare_splits_study_fires_from_misses():
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, 20.0
        rec = _buy_rec()
        ser = wr.Series(fl.slot_flow(rec))
        sf = sorted(wr.pool_fires(ser, rec)["clock buys"])
        assert 8 in sf
        fires = [{"pool": "P", "slot": 8, "leg_slot": 8, "gaps": [1, 1, 1], "legs": [0.04] * 4},
                 {"pool": "P", "slot": 2, "leg_slot": 2, "gaps": [1, 1, 1], "legs": [0.04] * 4}]
        mids = {("P", 8): {"mid_net": -0.01, "next_leg_up": False}}
        out = "\n".join(cl.compare(fires, mids, {"P": rec}))
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    assert "judged on Helius 2" in out
    assert "same N 1 (50%)" in out and "study does not fire 1" in out
    assert "same fires, live WS result                   n    1" in out
    assert "next leg up 100%" in out                # Helius: the bot keeps buying
