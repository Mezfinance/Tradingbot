"""Offline tests for the funding-carry paper book (fake Bybit). Entry/exit use the backtest rule (12-06): 24 h trailing sum of SETTLED funding."""
from carrybook import carry_paper as cp


class FakeApi:
    def __init__(self):
        self.t = 1_000_000.0
        # settled (ts, rate): 7 prints of -1% every 4 h, the last 60 s ago -> 24 h trail pays the long 6%, 24 h history
        self.rates = {"XUSDT": [(self.t - 60 - 4 * 3600 * k, -0.01) for k in range(6, -1, -1)]}
        self.pred = -0.01               # live rate per 4 h period = -6%/day for the short side, +6%/d to the long
        self.perp_px, self.spot_px = 1.0, 1.0
        self.borrowable = True
        self.brate = 0.0001             # hourly = 0.24%/day

    def perps(self): return {"XUSDT": "X", "YUSDT": "Y"}
    def borrow(self, vip): return {"X": (self.brate, 1e9)} if self.borrowable else {}
    def tickers(self, cat):
        if cat == "linear":
            return {"XUSDT": {"fundingRate": str(self.pred), "fundingIntervalHour": "4", "ask1Price": str(self.perp_px),
                              "bid1Price": str(self.perp_px), "markPrice": str(self.perp_px), "openInterestValue": "1e9",
                              "nextFundingTime": str(int((self.t + 1) * 1000))},
                    "YUSDT": {"fundingRate": "0.0001", "fundingIntervalHour": "8"}}
        return {"XUSDT": {"bid1Price": str(self.spot_px), "ask1Price": str(self.spot_px), "lastPrice": str(self.spot_px),
                          "turnover24h": "1e9"}}
    def funding(self, sym, since):
        return sorted((t, r) for t, r in self.rates.get(sym, []) if t >= since)
    def settle(self, rate, dt=4 * 3600):
        self.t += dt; self.rates["XUSDT"].append((self.t - 1, rate))


def make(tmp_path, **over):
    cfg = dict(cp.CFG, DB=str(tmp_path / "p.db"), **over)
    api = FakeApi()
    return cp.Book(cfg, api, now=lambda: api.t, log=lambda *a: None), api


def test_live_day_uses_the_perps_own_interval():
    assert abs(cp.live_day({"fundingRate": "-0.01", "fundingIntervalHour": "4"}) - 6.0) < 1e-9
    assert abs(cp.live_day({"fundingRate": "-0.02", "fundingIntervalHour": "1"}) - 48.0) < 1e-9


def test_trail_at_is_the_backtest_trailing_sum():
    rows = [(0, -0.01), (4 * 3600, -0.01), (86400, -0.02), (86400 + 60, 0.5)]
    T, tr = cp.trail_at(rows, 86400 + 30)                   # window (T-24h, T]: the 0 print drops out
    assert T == 86400 and abs(tr - 3.0) < 1e-9


def test_opens_on_the_settled_trail_and_not_on_the_live_rate(tmp_path):
    b, api = make(tmp_path)
    b.cycle()
    p = b.open_pos()
    assert len(p) == 1 and p[0]["size_usd"] == 20000 and abs(p[0]["entry_trailing"] + 6.0) < 1e-9
    b2, api2 = make(tmp_path / "b")
    api2.rates["XUSDT"] = []                                 # live rate -6%/d but nothing settled: no entry
    b2.cycle()
    assert not b2.open_pos()


def test_needs_24h_of_funding_history(tmp_path):
    b, api = make(tmp_path)
    api.rates["XUSDT"] = api.rates["XUSDT"][-3:]             # 3 prints = 8 h of history, trail 3% but too young
    b.cycle()
    assert not b.open_pos()


def test_books_funding_and_borrow_and_borrow_alone_does_not_exit(tmp_path):
    b, api = make(tmp_path)
    b.cycle()
    api.settle(-0.01); b.cycle()
    p = b.open_pos()[0]
    assert abs(p["funding_usd"] - 200) < 1e-6
    assert abs(p["borrow_usd"] - 20000 * 0.0001 * 4) < 1e-6
    api.brate = 0.003; b.borrow_map["X"] = (0.003, 1e9)       # borrow 7.2%/d > funding: the backtest doesn't exit
    b.levels = {}
    api.t += 300; b.cycle()
    assert len(b.open_pos()) == 1


def test_exits_when_the_trail_cools_under_the_exit_level(tmp_path):
    b, api = make(tmp_path)
    b.cycle()
    api.settle(0.0001); b.cycle()                            # one small positive print: trail still 5%, hold
    assert len(b.open_pos()) == 1
    api.settle(0.05); b.cycle()                              # trail -4% + 5% -> long earns < 1%: exit
    c = b.db.execute("SELECT * FROM positions").fetchone()
    assert c["status"] == "closed" and c["reason"] == "funding cooled"


def test_live_flip_alone_does_not_exit(tmp_path):
    b, api = make(tmp_path)
    b.cycle()
    api.pred = 0.002; api.t += 60; b.cycle()
    assert len(b.open_pos()) == 1


def test_cost_test_off_by_default_and_optional(tmp_path):
    b, api = make(tmp_path, COST_MULT=10.0)                  # 2 prints at 6%/d on 4 h = 2% < 10 x 0.24%
    b.cycle()
    assert not b.open_pos()
    assert any("x cost" in r[0] for r in b.db.execute("SELECT data FROM events WHERE kind='pass'"))


def test_borrowable_needed_but_borrow_rate_does_not_block_entry(tmp_path):
    b, api = make(tmp_path)
    api.brate = 0.003                                        # 7.2%/d: still opens (backtest has no such gate)
    b.cycle()
    assert len(b.open_pos()) == 1
    b2, api2 = make(tmp_path / "b")
    api2.borrowable = False
    b2.cycle()
    assert not b2.open_pos()


def test_blocked_after_a_hot_close_until_the_trail_cools_then_rearms(tmp_path):
    b, api = make(tmp_path, CAP_DAYS=0.1)
    b.cycle()
    api.settle(-0.01); b.cycle()                             # 4 h > 2.4 h cap: hold-cap close with trail still 6%
    assert b.db.execute("SELECT reason FROM positions").fetchone()[0] == "hold cap"
    for _ in range(3):
        api.t += 300; b.cycle()
    assert b.db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1   # trail still hot: no re-entry
    api.settle(0.06); b.cycle()                              # trail cools under 1%: re-armed, no entry
    assert b.db.execute("SELECT COUNT(*) FROM blocked").fetchone()[0] == 0 and not b.open_pos()
    api.settle(-0.05); b.cycle()                             # new episode: trail back over 2% -> opens
    assert len(b.open_pos()) == 1


def test_size_limited_by_free_capital(tmp_path):
    b, api = make(tmp_path, CAPITAL=10000.0)
    b.cycle()
    assert abs(b.open_pos()[0]["size_usd"] - 5000) < 1e-6


def test_tier_from_balance_and_volume():
    assert cp.tier_from(99_999, 0, 0) == 0
    assert cp.tier_from(100_000, 0, 0) == 1
    assert cp.tier_from(100_000, 5e6, 0) == 2          # spot volume beats the balance tier
    assert cp.tier_from(0, 0, 50e6) == 3
    assert cp.tier_from(3e6, 0, 0) == 5
    assert cp.level_num("No VIP") == 0 and cp.level_num("VIP-2") == 2 and cp.level_num("VIP 5") == 5
    assert cp.level_num("PRO-1") is None and cp.level_num("Supreme VIP") is None


class TieredApi(FakeApi):
    def borrow_levels(self):
        return {"No VIP": {"X": (self.brate, 1000.0)}, "VIP-1": {"X": (self.brate, 5000.0)},
                "VIP-2": {"X": (self.brate, 9000.0)}, "PRO-1": {"X": (self.brate, 1e9)}}


def test_book_uses_the_borrow_caps_of_the_tier_it_earns(tmp_path):
    cfg = dict(cp.CFG, DB=str(tmp_path / "p.db"))
    api = TieredApi()
    b = cp.Book(cfg, api, now=lambda: api.t, log=lambda *a: None)
    b.cycle()
    p = b.open_pos()[0]
    assert b.tier == 1 and b.level_name == "VIP-1" and abs(p["size_usd"] - 5000) < 1e-6   # VIP-1 max borrow x $1
    cfg2 = dict(cfg, DB=str(tmp_path / "q.db"), CAPITAL=50_000.0)
    b2 = cp.Book(cfg2, TieredApi(), now=lambda: api.t, log=lambda *a: None)
    b2.cycle()
    assert b2.tier == 0 and abs(b2.open_pos()[0]["size_usd"] - 1000) < 1e-6
    b2.db.execute("INSERT INTO positions (base, perp, opened, size_usd, status, closed, pnl_usd) VALUES "
                  "('Z','ZUSDT',?,2600000,'closed',?,0)", (api.t - 86400, api.t - 3600))
    b2.set_tier(api.t)                                   # 2 x 2.6M = 5.2M 30-day volume -> VIP 2 by volume
    assert b2.tier == 2 and b2.level_name == "VIP-2"


def test_pinned_vip_and_flat_fee_still_work(tmp_path):
    cfg = dict(cp.CFG, DB=str(tmp_path / "p.db"), VIP="No VIP", FEE=0.25)
    api = TieredApi()
    b = cp.Book(cfg, api, now=lambda: api.t, log=lambda *a: None)
    b.cycle()
    p = b.open_pos()[0]
    assert b.level_name == "No VIP" and abs(p["size_usd"] - 1000) < 1e-6 and abs(p["fee_usd"] - 1.25) < 1e-9


def test_walk_and_round_trip_slip():
    asks = [(1.0, 1000), (1.1, 1000)]
    assert cp.walk_usd(asks, 500) == (500, 1.0)
    q, px = cp.walk_usd(asks, 1550)
    assert abs(q - 1500) < 1e-9 and abs(px - 1550 / 1500) < 1e-12
    assert cp.walk_usd(asks, 5000) is None
    assert abs(cp.walk_qty(asks, 1500) - 1550 / 1500) < 1e-12
    flat = ([(1.0, 1e6)], [(1.0, 1e6)])
    assert cp.round_trip_slip((flat, flat), 10_000) == 0.0


class BookApi(FakeApi):
    """Deep perp book, thin spot book: the spot bid side has $1,000 at 1.00 then $1e6 at 0.95."""
    def orderbook(self, cat, sym):
        if cat == "linear":
            return [(self.perp_px, 1e9)], [(self.perp_px, 1e9)]
        return [(self.spot_px, 1e9)], [(self.spot_px, 1000.0), (self.spot_px * 0.95, 1e6)]


def test_entry_is_capped_by_depth_and_fills_at_the_vwap(tmp_path):
    cfg = dict(cp.CFG, DB=str(tmp_path / "p.db"), SLIP_MAX=0.5)
    api = BookApi()
    b = cp.Book(cfg, api, now=lambda: api.t, log=lambda *a: None)
    b.cycle()
    p = b.open_pos()[0]
    # 0.5% beyond touch on the spot bid side: x with (1000 + 0.95 (x-1000)/0.95 ...) -> size just over $1,000
    assert 1000 < p["size_usd"] < 1200
    slip = (1 - p["spot_px"]) * 100
    assert 0 < slip <= 0.5 + 1e-6
    ev = [r[0] for r in b.db.execute("SELECT data FROM events WHERE kind='open'")]
    assert '"limit": "depth"' in ev[0]


def test_close_fills_at_the_book_vwap_for_the_held_quantities(tmp_path):
    cfg = dict(cp.CFG, DB=str(tmp_path / "p.db"))
    api = BookApi()
    b = cp.Book(cfg, api, now=lambda: api.t, log=lambda *a: None)
    b.cycle()
    p = b.open_pos()[0]
    api.settle(0.06); b.cycle()                              # trail cools -> close
    c = b.db.execute("SELECT * FROM positions").fetchone()
    assert c["status"] == "closed" and c["exit_perp_px"] == 1.0 and c["exit_spot_px"] == 1.0
    assert abs(c["spot_qty"] - p["spot_qty"]) < 1e-9


def test_capital_tier_holds_when_realized_dips_below_zero(tmp_path):
    b, api = make(tmp_path)
    b.db.execute("INSERT INTO positions (base, perp, opened, size_usd, status, closed, pnl_usd) VALUES "
                 "('Z','ZUSDT',?,500,'closed',?,-0.3)", (api.t - 7200, api.t - 3600))
    b.set_tier(api.t)
    assert b.tier == 1                                  # $100k capital = VIP 1 even at NAV $99,999.70
