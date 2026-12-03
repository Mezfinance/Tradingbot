"""Offline tests for the funding-carry paper book (fake Bybit)."""
from carrybook import carry_paper as cp


class FakeApi:
    def __init__(self):
        self.t = 1_000_000.0
        self.rates = {"XUSDT": []}      # settled (ts, rate)
        self.pred = -0.01
        self.perp_px, self.spot_px = 1.0, 1.0
        self.borrowable = True

    def perps(self): return {"XUSDT": "X", "YUSDT": "Y"}
    def borrow(self, vip): return {"X": (0.0001, 1e9)} if self.borrowable else {}
    def tickers(self, cat):
        if cat == "linear":
            return {"XUSDT": {"fundingRate": str(self.pred), "fundingIntervalHour": "4", "ask1Price": str(self.perp_px),
                              "bid1Price": str(self.perp_px), "markPrice": str(self.perp_px), "openInterestValue": "1e9"},
                    "YUSDT": {"fundingRate": "0.0001", "fundingIntervalHour": "8"}}
        return {"XUSDT": {"bid1Price": str(self.spot_px), "ask1Price": str(self.spot_px), "lastPrice": str(self.spot_px),
                          "turnover24h": "1e9"}}
    def funding(self, sym, since):
        return [(t, r) for t, r in self.rates.get(sym, []) if t >= since]


def make(tmp_path, **over):
    cfg = dict(cp.CFG, DB=str(tmp_path / "p.db"), **over)
    api = FakeApi()
    return cp.Book(cfg, api, now=lambda: api.t, log=lambda *a: None), api


def test_trailing_counts_last_24h_only():
    assert abs(cp.trailing([(0, -0.01), (50_000, -0.01), (90_000, -0.005)], 100_000) - (-1.5)) < 1e-9


def test_opens_on_extreme_funding_books_funding_and_borrow_then_closes(tmp_path):
    b, api = make(tmp_path)
    for k in range(6):                       # 6 x -1% over the last 24 h = -6%/d
        api.rates["XUSDT"].append((api.t - 20 * 3600 + k * 4 * 3600, -0.01))
    b.cycle()
    p = b.open_pos()
    assert len(p) == 1 and p[0]["size_usd"] == 20000      # capped by MAX_USD
    api.t += 4 * 3600; api.rates["XUSDT"].append((api.t - 1, -0.01))
    b.cycle()
    p = b.open_pos()[0]
    assert abs(p["funding_usd"] - 200) < 1e-6              # long receives 1% of $20k
    assert abs(p["borrow_usd"] - 20000 * 0.0001 * 4) < 1e-6
    api.t += 30 * 3600                                      # nothing new settles: trailing goes to 0 -> exit
    b.cycle()
    assert not b.open_pos()
    c = b.db.execute("SELECT * FROM positions").fetchone()
    assert c["reason"] == "funding cooled"
    assert abs(c["pnl_usd"] - (200 - c["borrow_usd"] - 50)) < 1e-6   # fees 0.25% of 20k


def test_skips_when_not_borrowable_and_ignores_positive(tmp_path):
    b, api = make(tmp_path)
    api.borrowable = False
    for k in range(6):
        api.rates["XUSDT"].append((api.t - 20 * 3600 + k * 4 * 3600, -0.01))
    b.cycle()
    assert not b.open_pos()
    assert b.db.execute("SELECT COUNT(*) FROM events WHERE kind='pass'").fetchone()[0] == 1


def test_size_limited_by_free_capital(tmp_path):
    b, api = make(tmp_path, CAPITAL=10000.0)
    for k in range(6):
        api.rates["XUSDT"].append((api.t - 20 * 3600 + k * 4 * 3600, -0.01))
    b.cycle()
    assert abs(b.open_pos()[0]["size_usd"] - 5000) < 1e-6   # both legs: capital / 2


def _open(tmp_path):
    b, api = make(tmp_path)
    for k in range(6):
        api.rates["XUSDT"].append((api.t - 20 * 3600 + k * 4 * 3600, -0.01))
    b.cycle()
    assert len(b.open_pos()) == 1
    return b, api


def test_closes_at_once_when_a_settlement_turns_positive(tmp_path):
    b, api = _open(tmp_path)
    api.t += 4 * 3600; api.rates["XUSDT"].append((api.t - 1, 0.0001))
    b.cycle()
    assert not b.open_pos()
    assert b.db.execute("SELECT reason FROM positions").fetchone()[0] == "funding turned positive"


def test_closes_when_borrow_exceeds_funding_income(tmp_path):
    b, api = _open(tmp_path)
    api.t += 4 * 3600; api.rates["XUSDT"].append((api.t - 1, -0.0001))   # 0.06%/d at 4 h interval
    b.borrow_map["X"] = (0.0001, 1e9)                                     # 0.24%/d
    b.cycle()
    assert b.db.execute("SELECT reason FROM positions").fetchone()[0] == "borrow exceeds funding"


def test_no_entry_when_borrow_costs_more_than_funding(tmp_path):
    b, api = make(tmp_path)
    api.borrow = lambda vip: {"X": (0.03, 1e9)}                           # 72%/d
    for k in range(6):
        api.rates["XUSDT"].append((api.t - 20 * 3600 + k * 4 * 3600, -0.01))
    b.cycle()
    assert not b.open_pos()


def test_no_churn_after_borrow_exit(tmp_path):
    """12-03 bug: MEME reopened every poll (trailing still extreme) and closed at once on borrow > latest funding."""
    b, api = _open(tmp_path)
    api.t += 4 * 3600; api.rates["XUSDT"].append((api.t - 1, -0.0001))
    b.borrow_map["X"] = (0.0001, 1e9)
    b.cycle()
    assert not b.open_pos()
    for _ in range(5):                       # trailing still <= -2%/d: must not reopen
        api.t += 300; b.cycle()
    assert b.db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1


def test_entry_needs_latest_settlement_above_borrow(tmp_path):
    b, api = make(tmp_path)
    for k in range(5):
        api.rates["XUSDT"].append((api.t - 20 * 3600 + k * 4 * 3600, -0.01))
    api.rates["XUSDT"].append((api.t - 1, -0.0001))   # trailing -4%/d but the latest pays 0.06%/d < 0.24%/d borrow
    b.cycle()
    assert not b.open_pos()


def test_rearms_after_cooling_and_cooldown(tmp_path):
    b, api = _open(tmp_path)
    api.t += 4 * 3600; api.rates["XUSDT"].append((api.t - 1, 0.0001))   # positive -> close, blocked
    b.cycle()
    assert not b.open_pos()
    api.t += 30 * 3600                                                    # cools (no settlements), cooldown passed
    b.cycle()
    assert b.db.execute("SELECT COUNT(*) FROM blocked").fetchone()[0] == 0
    for k in range(6):                                                    # a new extreme episode
        api.rates["XUSDT"].append((api.t + 1 + k * 4 * 3600, -0.01))
    api.t += 21 * 3600
    b.cycle()
    assert len(b.open_pos()) == 1
