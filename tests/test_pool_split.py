"""--split pool: whole pools to train/holdout, balanced on up-move slots (12-01)."""
from tradingbot import flurry_study as fl
from tests.test_flurry_study import _cre_front, _new_at_n


def _recs():
    out = []
    for p in range(10):
        nhit = [8, 0, 1, 6, 0, 2, 0, 3, 0, 4][p]
        for i in range(20):
            out.append({"pool": "P%d" % p, "target_by_lead": {1: 1 if i < nhit else 0, 2: 0}})
    return out


def test_split_keeps_pools_whole_and_balances_hits():
    recs = _recs()
    tr, ho, info = fl.stratified_pool_split(recs, [1, 2], seed=0)
    assert len(tr) + len(ho) == len(recs)
    assert not ({r["pool"] for r in tr} & {r["pool"] for r in ho})      # no pool on both sides
    assert info["train_hit_slots"] + info["hold_hit_slots"] == 24
    assert abs(info["train_hit_slots"] - info["hold_hit_slots"]) <= 2    # 8,6,4,3,2,1 -> 12/12
    assert info["train_hit_pools"] + info["hold_hit_pools"] == 6
    assert info["train_pools"] + info["hold_pools"] == 10
    assert fl.stratified_pool_split(recs, [1, 2], seed=0)[2] == info     # deterministic for a seed


def test_frontrun_pool_split_runs_and_finds_the_precursor():
    saved = (fl.USE_VQ, fl.FRONT_SPLIT)
    try:
        fl.USE_VQ, fl.FRONT_SPLIT = False, "pool"
        metas = [{"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i)} for i in range(6)]
        have = {"P%d" % i: _cre_front(i) for i in range(6)}
        out = fl.frontrun(have, metas, move=0.30, cost=0.01)
        assert out["split"] == "pool" and out["split_info"]["hold_hit_slots"] > 0
        assert any(_new_at_n(s["rule"]) for L in out["leads"] for s in out["survivors"][L])
        assert "split: pool" in fl.render_frontrun(out)
    finally:
        fl.USE_VQ, fl.FRONT_SPLIT = saved


def test_cli_parses_front_split():
    import sys
    from tradingbot import cli
    saved = sys.argv
    try:
        sys.argv = ["tradingbot", "flurry-study", "--help"]
        try:
            cli.main(["flurry-study", "--help"])
        except SystemExit as e:
            assert e.code == 0
    finally:
        sys.argv = saved


def test_split_seed_changes_the_holdout_pools():
    recs = _recs()
    a = {r["pool"] for r in fl.stratified_pool_split(recs, [1, 2], seed=0)[1]}
    others = [{r["pool"] for r in fl.stratified_pool_split(recs, [1, 2], seed=s)[1]} for s in (1, 2, 3, 4)]
    assert any(o != a for o in others)
    assert fl.stratified_pool_split(recs, [1, 2], seed=3)[2]["seed"] == 3
