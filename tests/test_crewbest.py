"""crewbest.py (01-01): the sweep's run() must equal crewreplay.replay() at every exit setting replay knows."""
import argparse
import itertools
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "gradfilter"))
import crewbest as cb  # noqa: E402
import crewreplay as cr  # noqa: E402


def _args(**kw):
    a = dict(size=0.5, hold=900.0, sl=25.0, sl_delay=2.0, trail=25.0, arm=110.0, lag=1, entry_pos="front",
             sell_lag=2, fee_bps=125.0, boost=17.6, decimals=6, fixed=0.0015, nobag_fee=0.0005)
    a.update(kw)
    return argparse.Namespace(**a)


def _path(rng, n=260):
    q, b, slot, bt = 67.6, 206.9e6, 1000, 1700000000
    bias = rng.uniform(-0.4, 0.9)
    st = [[bt, slot, q, b]]
    for i in range(n):
        slot += rng.choice((0, 1, 1, 2, 5))
        bt += rng.choice((0, 1, 2, 4, 9))
        x = (rng.uniform(-1.5, 1.5) + bias) * (3 if rng.random() < 0.05 else 1)
        if x > 0:
            b -= b * x / (q + 17.4 + x)
            q += x
        else:
            out = b * (-x) / max(q + 17.4 + x, 1)
            b += out
            q = max(q + x, 1.0)
        st.append([None if rng.random() < 0.03 else bt, slot, q, b])
    return st


def test_run_matches_replay_every_setting():
    rng = random.Random(7)
    checked, kinds = 0, set()
    for k in range(25):
        rec = {"states": _path(rng)}
        j = {"pool": "p%d" % k, "mint": "m%d" % k, "mig_slot": 1000, "t": k * 100.0, "min_out": None, "live": False}
        t, why = cb.prep(j, rec, _args())
        assert t is not None, why
        for h, s, tr in itertools.product((30, 120, 300, 900), (0, 10, 25, 40), cb.TRAILS[::3]):
            a = _args(hold=float(h), sl=float(s), trail=float(tr[0]) if tr else 0.0, arm=float(tr[1]) if tr else 0.0)
            res, _ = cr.replay(j, rec, a)
            got = cb.run(t, (h, s, 0, tr), _args())
            assert got is not None
            assert abs(got[0] - res["net"]) < 1e-9, (k, h, s, tr, got, res["net"])
            checked += 1
            kinds.add(got[1])
    assert checked > 1000
    assert {"sl", "trail", "hold"} <= kinds, kinds


def test_cut_path_refuses_cells_past_the_saved_prices():
    rng = random.Random(3)
    st = _path(rng, 400)
    j = {"pool": "p", "mint": "m", "mig_slot": 1000, "t": 0.0, "min_out": None, "live": False}
    a = _args(hold=900.0, sl=10.0, sl_delay=0.0, trail=0.0, arm=0.0)
    res, _ = cr.replay(j, {"states": st}, a)
    if res.get("trip_slot") is None:
        return
    k = next(i for i, s in enumerate(st) if s[1] >= res["trip_slot"])
    rec = {"states": st[:k + 1], "cut": {"sl": 10}}   # saved up to the trip state, fill state missing
    t, _ = cb.prep(j, rec, _args(hold=900.0, sl=10.0, sl_delay=0.0, trail=0.0, arm=0.0))
    if t is None:
        return
    assert cb.run(t, (900, 10, 0, None), _args(sl_delay=0.0)) is None
    assert cb.run(t, (900, 0, 0, None), _args(sl_delay=0.0)) is None   # hold 900 past the cover
