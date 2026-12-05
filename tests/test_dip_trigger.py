"""12-03: live dip-buy trigger (pure logic)."""
from tradingbot.dip_trigger import DipTrigger, tracker_feed
from tradingbot.reserve_tracker import ReserveTracker

SOL = 10**9


def _sell(sol, tok, drop):
    """Constant-product state after a sell that moves the price down by `drop` (k kept)."""
    k = sol * tok
    f = (1 - drop) ** 0.5
    return int(sol * f), int(k / (sol * f))


def _mk(**kw):
    fires, res = [], []
    t = DipTrigger(fires.append, on_result=res.append, **kw)
    return t, fires, res


def test_fires_on_a_25pct_dip_and_sizes_at_0p2pct():
    t, fires, res = _mk()
    t.on_reserve("P", 50 * SOL, 10**12, 100)
    s, k = _sell(50 * SOL, 10**12, 0.25)
    f = t.on_reserve("P", s, k, 101)
    assert f and fires[0]["entry_slot"] == 102 and fires[0]["exit_slot"] == 105
    assert abs(f["move_fire"] + 0.25) < 1e-6
    assert f["size_lamports"] == int(0.002 * s)
    assert t.on_reserve("P", s, k, 101) is None                     # one fire per pool-slot


def test_band_edges_and_up_moves_do_not_fire():
    for drop in (0.15, 0.35):
        t, fires, _ = _mk()
        t.on_reserve("P", 50 * SOL, 10**12, 1)
        t.on_reserve("P", *_sell(50 * SOL, 10**12, drop), 2)
        assert not fires
    t, fires, _ = _mk()
    t.on_reserve("P", 50 * SOL, 10**12, 1)
    t.on_reserve("P", int(60 * SOL), int(50 * 10**12 / 60), 2)    # up move
    assert not fires


def test_guards_min_sol_pull_and_torn_pair():
    t, fires, _ = _mk()
    t.on_reserve("P", 15 * SOL, 10**12, 1)
    t.on_reserve("P", *_sell(15 * SOL, 10**12, 0.25), 2)
    assert not fires and t.stats["skip_min_sol"] == 1
    t, fires, _ = _mk()
    t.on_reserve("P", 50 * SOL, 10**12, 1)
    t.on_reserve("P", 20 * SOL, int(10**12 * 0.5), 2)               # LP pull: both sides out, k collapses
    assert not fires and t.stats["skip_pull"] == 1
    t, fires, _ = _mk()
    t.on_reserve("P", 50 * SOL, 10**12, 1)
    t.on_reserve("P", 42 * SOL, int(1.3 * 10**12), 2)               # torn: k up 9%
    assert not fires and t.stats["skip_torn"] == 1


def test_mid_to_mid_result_and_trap():
    t, fires, res = _mk(cost=0.01)
    t.on_reserve("P", 50 * SOL, 10**12, 10)
    s, k = _sell(50 * SOL, 10**12, 0.25)
    t.on_reserve("P", s, k, 11)
    s2, k2 = _sell(s, k, 0.1)                                       # more selling later in slot 11 -> close -32%?
    t.on_reserve("P", s2, k2, 11)
    up = (int(s2 * 1.05), int(s2 * k2 / (s2 * 1.05)))               # +10.25% by the end of 14
    t.on_reserve("P", *up, 13)
    t.on_reserve("P", *up, 20)                                      # past N+hold: result emitted
    r = res[0]
    assert abs(r["move_close"] - (0.75 * 0.9 - 1)) < 1e-6 and r["in_band_at_close"] is False
    assert abs(r["mid_gross"] - (1.05 ** 2 - 1)) < 1e-3 and not r["trap"]
    assert abs(r["mid_net"] - (r["mid_gross"] - 0.01)) < 1e-12
    t, fires, res = _mk()
    t.on_reserve("P", 50 * SOL, 10**12, 10)
    s, k = _sell(50 * SOL, 10**12, 0.25)
    t.on_reserve("P", s, k, 11)
    t.on_reserve("P", s // 3, k // 3, 12)                           # pull inside the hold
    t.flush(100)
    assert res[0]["trap"] and res[0]["mid_net"] == -1.0


def test_tracker_feed_waits_for_both_sides_of_the_same_slot():
    tr = ReserveTracker()
    tr.watch("P", "SV", "TV")
    t, fires, _ = _mk()
    feed = tracker_feed(tr, t)
    tr.on_vault("SV", 50 * SOL, 1); feed("P")
    tr.on_vault("TV", 10**12, 1); feed("P")
    s, k = _sell(50 * SOL, 10**12, 0.25)
    tr.on_vault("TV", k, 2)
    assert feed("P") is None                                        # sol side still at slot 1
    tr.on_vault("SV", s, 2)
    assert feed("P") is not None and fires


def test_fire_logs_pre_n_activity_and_repeat_dip_gap():
    t, fires, res = _mk(result_wait_slots=1)
    sol, tok = 50 * SOL, 10**12
    for s in (90, 92, 95, 97, 98, 99):                               # 6 active slots in the 10 before 100
        t.on_reserve("P", sol, tok, s)
    sol2, tok2 = _sell(sol, tok, 0.25)
    f = t.on_reserve("P", sol2, tok2, 100)
    assert f["act5"] == 4 and f["act10"] == 6 and f["act20"] == 6 and f["watched_slots"] == 10
    assert f["prev_dip_gap"] is None
    t.on_reserve("P", sol2, tok2, 103)
    sol3, tok3 = _sell(sol2, tok2, 0.25)
    g = t.on_reserve("P", sol3, tok3, 104)
    assert g["prev_dip_gap"] == 4 and g["act5"] == 3                 # slots 99, 100, 103
    t.flush(200)
    assert {r["slot"]: r["act10"] for r in res} == {100: 6, 104: g["act10"]}
    assert all("prev_dip_gap" in r and "watched_slots" in r for r in res)


def test_result_logs_early_exit_nets_for_take_profit():
    """12-05: results carry net_h1 / net_h2 (sell at the end of N+1 / N+2), carried forward, trap-aware."""
    t, fires, res = _mk()
    t.on_reserve("P", 50 * SOL, 10**12, 100)
    s, k = _sell(50 * SOL, 10**12, 0.25)
    t.on_reserve("P", s, k, 101)                                     # fire, N = 101
    kk = s * k
    s2 = int(s * 1.05 ** 0.5)                                        # +5% price at N+1
    t.on_reserve("P", s2, kk // s2, 102)
    t.on_reserve("P", s, k, 104)                                     # back to the N price at N+3
    t.on_reserve("P", s, k, 110)                                     # closes the hold
    r = res[0]
    assert abs(r["net_h1"] - 0.04) < 1e-3 and abs(r["net_h2"] - 0.04) < 1e-3   # N+2 carries N+1's price
    assert abs(r["mid_net"] + 0.01) < 1e-3
    t, fires, res = _mk()
    t.on_reserve("P", 50 * SOL, 10**12, 100)
    t.on_reserve("P", s, k, 101)
    t.on_reserve("P", s // 3, k * 3, 103)                             # pull at N+2
    t.on_reserve("P", s // 3, k * 3, 110)
    assert res[0]["net_h1"] == -0.01 and res[0]["net_h2"] == -1.0 and res[0]["trap"]
