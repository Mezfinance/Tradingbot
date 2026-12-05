"""12-05: live early-momentum trigger (measure only, copybot bucket): fire rule, results per hold, rug guard, age."""
from tradingbot import clock_trigger as ct
from tradingbot import dip_trigger as dt
from tradingbot.mom_trigger import MomTrigger

SOL, TOK = 50e9, 1e15


def _feed(t, pool, start=100, flat=12, rise=10, step=0.01):
    """flat slots, then the price rises `step` per slot (price = sol/tok scales by f)."""
    for s in range(start, start + flat):
        t.on_reserve(pool, int(SOL), int(TOK), s)
    for i, s in enumerate(range(start + flat, start + flat + rise)):
        f = 1 + step * (i + 1)
        t.on_reserve(pool, int(SOL * f ** 0.5), int(TOK / f ** 0.5), s)


def test_fire_and_result_per_hold():
    fires, res = [], []
    t = MomTrigger(fires.append, on_result=res.append, age_of=lambda p: 5.0)
    _feed(t, "P")
    assert len(fires) == 1 and 0.05 < fires[0]["move10"] <= 0.2 and fires[0]["slot"] == 117
    for s in range(122, 175):
        t.on_reserve("P", int(SOL * 1.12), int(TOK / 1.12), s)
    t.flush(300)
    assert len(res) == 1
    # entry = end of N+1 (price 1.07), exit = 1.12^2
    for h in ("20", "30", "40"):
        assert abs(res[0]["mid_net"][h] - (1.2544 / 1.07 - 1 - 0.01)) < 1e-3
        assert res[0]["trap"][h] is False


def test_one_position_per_pool():
    fires = []
    t = MomTrigger(fires.append, age_of=lambda p: 5.0)
    _feed(t, "P", rise=20)
    assert len(fires) == 1                                 # still rising, but the pool is busy until N+41


def test_trap_on_pull():
    fires, res = [], []
    t = MomTrigger(fires.append, on_result=res.append, age_of=lambda p: 3.0)
    _feed(t, "Q")
    t.on_reserve("Q", int(SOL * 0.3), int(TOK * 0.3), 130)
    t.flush(400)
    assert all(res[0]["trap"].values()) and all(v == -1.0 for v in res[0]["mid_net"].values())


def test_old_pool_and_no_age_skip():
    fires = []
    t = MomTrigger(fires.append, age_of=lambda p: 100.0)
    _feed(t, "R")
    t2 = MomTrigger(fires.append)                           # no age source: never fires
    _feed(t2, "R")
    assert not fires and t.stats["skip_old"] > 0


def test_fanout_beside_dip():
    dip_fires, mom_fires = [], []
    d = dt.DipTrigger(dip_fires.append)
    m = MomTrigger(mom_fires.append, age_of=lambda p: 5.0)
    fan = ct.Fanout(d, m)
    _feed(fan, "P")
    assert len(mom_fires) == 1 and not dip_fires and m.mints is d.mints
