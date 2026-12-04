"""12-04: live clock-buys trigger (measure only) - study parity, early g=1 fires, rug guard, Fanout beside dip."""
from tradingbot import clock_trigger as ct
from tradingbot import dip_trigger as dt
from tradingbot import flurry_study as fl
from tradingbot import wash_rhythm as wr

L = 10**9


def _path(legs, sol=100.0, tok=1e6):
    """legs: [(slot, dsol)] buys (+) / sells (-) on a constant-product pool -> [(slot, sol_lam, tok_units)]."""
    out, k = [], sol * tok
    out.append((0, int(sol * L), int(tok)))
    for slot, d in legs:
        sol += d
        tok = k / sol
        out.append((slot, int(sol * L), int(tok)))
    return out


def _run(trig, path, tail=60):
    fires, by_slot = [], {}
    for s, so, to in path:
        by_slot.setdefault(s, []).append((so, to))
    last = max(by_slot) + tail
    for s in range(0, last + 1):
        trig.flush(s)
        for so, to in by_slot.get(s, ()):
            r = trig.on_reserve("P", so, to, s)
            if r:
                fires.append(r)
    return fires


def test_gap2_fires_at_the_predicted_slot_minus_one_and_scores_the_hold():
    fires, res = [], []
    trig = ct.ClockTrigger(fires.append, on_result=res.append)
    assert trig.lo == 0.02                                  # logs every predicted leg >= 2%; cutoff picked later
    # buys of 6 SOL on ~100 SOL every 2 slots (each ~ +12%), then the bot's next buy at 10, then quiet
    _run(trig, _path([(2, 6), (4, 6), (6, 6), (8, 6), (10, 6)]))
    first = fires[0]
    assert first["leg_slot"] == 8 and first["slot"] == 9 and first["g"] == 2 and not first["early"]
    assert first["entry_slot"] == 10 and first["exit_slot"] == 13 and first["pred_impact"] > 0.05
    r = [x for x in res if x["slot"] == 9][0]
    assert r["next_leg_up"] and not r["trap"] and r["mid_net"] > 0.05 and not r["leg_between"]


def test_matches_the_study_rule_on_the_same_path():
    path = _path([(2, 6), (4, 6), (6, 6), (8, 6), (10, 6), (20, -4), (23, 5), (26, 5), (29, 5), (32, 5)])
    fires = []
    _run(ct.ClockTrigger(fires.append), path)
    rec = {"create_ts": 1.0, "txs": [[0.0, s, "w", 0.0, 0.0, to, so / L] for s, so, to in path]}
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, 20.0
        ser = wr.Series(fl.slot_flow(rec))
        study = {n for n in wr.pool_fires(ser, rec)["clock buys"] if (wr.predicted_impact(ser, n) or 0) >= 0.05}
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    assert {f["slot"] for f in fires} == study and study


def test_gap1_fires_early_inside_the_fourth_leg_slot():
    fires = []
    trig = ct.ClockTrigger(fires.append)
    _run(trig, _path([(1, 6), (2, 6), (3, 6), (4, 6)]))
    assert fires[0]["slot"] == 4 and fires[0]["early"] and fires[0]["g"] == 1 and fires[0]["entry_slot"] == 5


def test_small_legs_pulls_and_thin_pools_do_not_fire():
    fires = []
    _run(ct.ClockTrigger(fires.append), _path([(2, 0.5), (4, 0.5), (6, 0.5), (8, 0.5)]))   # ~1% legs < lo
    assert not fires
    _run(ct.ClockTrigger(fires.append), _path([(2, .8), (4, .8), (6, .8), (8, .8)], sol=8.0, tok=8e4))  # < 20 SOL
    assert not fires
    trig = ct.ClockTrigger(fires.append)
    path = _path([(2, 6), (4, 6), (6, 6)])
    s, so, to = path[-1]
    path.append((8, so // 3, to // 3))                                               # LP pull: both sides leave
    _run(trig, path)
    assert not fires and trig.stats["skip_pull"] >= 1


def test_fanout_leaves_the_dip_trigger_unchanged_and_shares_mints():
    dfires, cfires = [], []
    dip = dt.DipTrigger(dfires.append)
    clk = ct.ClockTrigger(cfires.append)
    fan = ct.Fanout(dip, clk)
    fan.mints["P"] = "MINT"
    path = _path([(2, 6), (4, 6), (6, 6), (8, 6), (12, -30)])                         # clock fire, then a ~25%+ dip
    alone = []
    _run(dt.DipTrigger(alone.append), path)
    _run(fan, path)
    assert [f["slot"] for f in dfires] == [f["slot"] for f in alone]
    assert cfires and cfires[0]["token_mint"] == "MINT"
    assert "[dip]" in fan.summary() and "[clock]" in fan.summary()


def test_lo_cut_and_pred_logged():
    fires = []
    _run(ct.ClockTrigger(fires.append), _path([(2, 1.5), (4, 1.5), (6, 1.5), (8, 1.5)]))   # ~3% legs
    assert fires and 0.025 < fires[0]["pred_impact"] < 0.035
    hi = []
    _run(ct.ClockTrigger(hi.append, lo=0.05), _path([(2, 1.5), (4, 1.5), (6, 1.5), (8, 1.5)]))
    assert not hi
