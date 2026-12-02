"""--front-target buy events (12-02): buy_rel / max_buy_rel / net_rel / new_buyers."""
from tradingbot import flurry_study as fl
from tests.test_flurry_study import _cre_front


def _slots():
    return [
        {"slot": 1, "sol": 100.0, "buy_sol": 0.5, "max_buy": 0.5, "sell_sol": 0.0, "buyers": ["a"]},
        {"slot": 2, "sol": 102.0, "buy_sol": 2.0, "max_buy": 1.5, "sell_sol": 0.0, "buyers": ["a", "b"]},
        {"slot": 3, "sol": 103.0, "buy_sol": 3.0, "max_buy": 1.0, "sell_sol": 2.5, "buyers": ["c", "d", "e"]},
        {"slot": 4, "sol": None, "buy_sol": 1.1, "max_buy": 1.1, "sell_sol": 0.0, "buyers": ["a"]},
    ]


def test_buy_rel_uses_the_reserve_before_the_slot():
    # slot 2: 2.0 / 100 = 2%; slot 3: 3.0 / 102 = 2.9%; slot 4: 1.1 / 103 = 1.07%; slot 1: 0.5 / 100
    assert fl._buy_event_slots(_slots(), "buy_rel", 0.02) == [2, 3]
    assert fl._buy_event_slots(_slots(), "buy_rel", 0.01) == [2, 3, 4]


def test_max_buy_and_net_targets():
    assert fl._buy_event_slots(_slots(), "max_buy_rel", 0.012) == [2]       # 1.5/100; slot 4 1.1/103 < 1.2%
    assert fl._buy_event_slots(_slots(), "net_rel", 0.01) == [2, 4]         # slot 3 nets 0.5/102


def test_new_buyers_counts_wallets_never_seen_before():
    assert fl._buy_event_slots(_slots(), "new_buyers", 1) == [1, 2, 3]
    assert fl._buy_event_slots(_slots(), "new_buyers", 3) == [3]


def test_frontrun_runs_on_a_buy_target_and_says_so():
    saved = (fl.USE_VQ, fl.FRONT_TARGET, fl.FRONT_THR)
    try:
        fl.USE_VQ, fl.FRONT_TARGET, fl.FRONT_THR = False, "new_buyers", 1
        metas = [{"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i)} for i in range(6)]
        have = {"P%d" % i: _cre_front(i) for i in range(6)}
        out = fl.frontrun(have, metas, move=0.30, cost=0.01)
        assert out["front_target"] == "new_buyers" and out["front_thr"] == 1
        assert out["events"] > 0
        txt = fl.render_frontrun(out)
        assert "TARGET: new_buyers >= 1" in txt
    finally:
        fl.USE_VQ, fl.FRONT_TARGET, fl.FRONT_THR = saved


def test_sized_target_warns_when_the_merge_has_no_sizes():
    saved = (fl.USE_VQ, fl.FRONT_TARGET, fl.FRONT_THR)
    try:
        fl.USE_VQ, fl.FRONT_TARGET, fl.FRONT_THR = False, "buy_rel", 0.01
        metas = [{"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i)} for i in range(6)]
        have = {"P%d" % i: _cre_front(i) for i in range(6)}
        out = fl.frontrun(have, metas, move=0.30, cost=0.01)
        assert out["sized_pools"] == 0 and "NO SIZES" in fl.render_frontrun(out)
    finally:
        fl.USE_VQ, fl.FRONT_TARGET, fl.FRONT_THR = saved
