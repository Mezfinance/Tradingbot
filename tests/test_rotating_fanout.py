"""Fan-out canary buys (12-05): one position split across N wallets at once, all sold at the exit; an unsellable leg
in a drained pool is burned and its account closed (rent back)."""
from __future__ import annotations

import pytest

from tradingbot.config import Config
from tradingbot.execution.base import Fill
from tradingbot.execution.rotating import RotatingExecutor


class Sub:
    route = "direct"

    def __init__(self):
        self.last_note = ""
        self.bal: dict[str, float] = {}
        self.fail_buy = self.fail_sell = False
        self.sol = 50.0
        self.burned: list[str] = []
        self.buys = 0

    def remember_pool(self, mint, pool):
        pass

    def buy(self, token, usd, ref):
        self.buys += 1
        if self.fail_buy:
            return Fill(qty=0, price=0, usd=0.0003, fee_usd=0.0003, ok=False, note="reverted")
        self.bal[token] = self.bal.get(token, 0) + usd * 100
        return Fill(qty=usd * 100, price=0.01, usd=usd, fee_usd=0.001, tx=f"b{id(self)}")

    def sell(self, token, qty, ref):
        if self.fail_sell or not self.bal.get(token):
            return Fill(qty=0, price=0, usd=0.0003, fee_usd=0.0003, ok=False, note="reverted")
        q = self.bal.pop(token)
        return Fill(qty=q, price=0.0107, usd=q * 0.0107, fee_usd=0.001, tx=f"s{id(self)}")

    def pool_sol(self, token):
        return self.sol

    def burn_close(self, token):
        self.burned.append(token)
        self.bal.pop(token, None)
        return 0.11

    def token_balance(self, mint):
        return int(self.bal.get(mint, 0))


def test_buy_splits_across_all_wallets_and_sell_closes_the_position():
    subs = [Sub() for _ in range(10)]
    ex = RotatingExecutor(subs, fanout=10)
    f = ex.buy("M", 10.0, 0.01)
    assert f.ok and abs(f.usd - 10.0) < 1e-9 and abs(f.qty - 1000) < 1e-6 and f.note == "10/10 wallets"
    assert all(s.buys == 1 for s in subs) and ex.token_balance("M") == 1000
    assert ex.buy("N", 10.0, 0.01) is None and "free wallets" in ex.last_note  # all 10 busy: next trade waits
    s = ex.sell("M", f.qty, 0.01)
    assert s.ok and abs(s.qty - 1000) < 1e-6 and s.usd > 10.0 and s.note == "10/10 wallets sold"
    assert all(not x.bal for x in subs) and ex.buy("N", 10.0, 0.01).ok  # wallets free again


def test_rugged_leg_is_burned_and_position_still_closes():
    subs = [Sub() for _ in range(3)]
    ex = RotatingExecutor(subs, fanout=3)
    f = ex.buy("M", 3.0, 0.01)
    for x in subs:
        x.fail_sell, x.sol = True, 0.2  # pool pulled
    s = ex.sell("M", f.qty, 0.01)
    assert s.ok and s.qty == f.qty and all(x.burned == ["M"] for x in subs)
    assert s.usd == pytest.approx(3 * 0.11 - 6 * 0.0003)  # rent back minus the failed sells' fees
    assert "3 burned+closed" in s.note


def test_live_pool_leg_is_never_burned():
    subs = [Sub() for _ in range(2)]
    ex = RotatingExecutor(subs, fanout=2)
    f = ex.buy("M", 2.0, 0.01)
    subs[1].fail_sell = True  # transient failure, pool still holds 50 SOL
    s = ex.sell("M", f.qty, 0.01)
    assert s.ok and subs[1].burned == [] and subs[1].bal  # left for the sweep
    assert s.note == "1/2 wallets sold"


def test_partial_buy_keeps_the_landed_legs():
    subs = [Sub() for _ in range(4)]
    subs[2].fail_buy = True
    ex = RotatingExecutor(subs, fanout=4)
    f = ex.buy("M", 4.0, 0.01)
    assert f.ok and f.note == "3/4 wallets" and abs(f.qty - 300) < 1e-6
    assert ex.sell("M", f.qty, 0.01).note == "3/3 wallets sold"


def test_all_legs_fail_releases_wallets():
    subs = [Sub() for _ in range(2)]
    for x in subs:
        x.fail_buy = True
    ex = RotatingExecutor(subs, fanout=2)
    f = ex.buy("M", 2.0, 0.01)
    assert f is not None and not f.ok and ex._multi == {} and ex._assign == {}


def test_state_survives_restart(tmp_path):
    p = str(tmp_path / "rot.json")
    subs = [Sub() for _ in range(2)]
    RotatingExecutor(subs, state_path=p, fanout=2).buy("M", 2.0, 0.01)
    ex2 = RotatingExecutor(subs, state_path=p, fanout=2)
    assert ex2._multi["M"] == [0, 1] and ex2.sell("M", 200, 0.01).note == "2/2 wallets sold"


def test_config_requires_rotation_direct_and_no_clips():
    base = dict(live_confirm="I_ACCEPT_TOTAL_LOSS_RISK", launch_canary_fanout=10)
    with pytest.raises(ValueError):
        Config(**base, launch_canary_route="direct").validate()
    with pytest.raises(ValueError):
        Config(**base, launch_canary_route="direct", launch_canary_rotate=True, launch_canary_clips=5).validate()


def test_sz_fanout_preset(tmp_path):
    from tradingbot import canary_settings as cs

    cfg = Config(db_path=str(tmp_path / "j.db"), live_confirm="I_ACCEPT_TOTAL_LOSS_RISK")
    res = cs.apply(cfg, None, cs.PRESETS["sz_fanout"]["values"])
    assert cfg.launch_canary_fanout == 10 and cfg.launch_canary_rotate and cfg.launch_canary_clips == 1
    assert cfg.launch_canary_flat_usd == 10.0 and cfg.launch_canary_route == "direct"
    assert "launch_canary_fanout" in res["restart_needed"]
    text = " ".join(st["detail"] for st in cs.trade_journey(cs.current(cfg))["steps"])
    assert "split across 10 wallets" in text
