"""R3 paper book (12-07): new listing adapters, bStocks filter, trade venues, own-venue age evidence, stop, stop
profiles, the extra-book environment and the multi-book launcher. Offline fakes only."""
from shortbook import leverage, multi
from shortbook.book import Book
from shortbook.config import Config, book_env
from shortbook.store import Store
from shortbook.venues import BinanceSpot, Bithumb, KrakenSpot, OKXSpot, is_bstock
from tests.test_shortbook import Clock, FakeListing, FakePerp, q, DAY


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, params=None):
        self.calls.append((url, params))
        for k, v in self.routes.items():
            if url.endswith(k):
                return v(params) if callable(v) else v
        return None


class Ages:
    def __init__(self, d):
        self.d = d

    def ages(self):
        return self.d


def mk(clock, venue="upbit", markets=None, perps=None, ages=None, **cfg):
    c = Config(db_path=":memory:", cash_usd=1_000_000, **cfg)
    lst = FakeListing(markets or {"BTC": "X-BTC"})
    return Book(c, Store(":memory:"), {venue: lst}, perps or {}, ages=ages, now=clock), lst


def listed(book, lst, base, sym, clock):
    book.detect()
    lst.m[base] = sym
    lid = book.detect()[0]
    lst.trades[sym] = clock.t - 60
    book.check_pending()
    return book.s.q("SELECT * FROM listings WHERE id=?", (lid,))[0]


def test_is_bstock():
    assert is_bstock("binance", "IBITB", False)
    assert is_bstock("binance", "TENCENTB", False)
    assert not is_bstock("binance", "IBITB", True)      # has a perp: a real token, let the normal checks decide
    assert not is_bstock("upbit", "IBITB", False)
    assert not is_bstock("binance", "BNB", False)       # too short


def test_bstock_listing_is_skipped_with_reason():
    clock = Clock()
    book, lst = mk(clock, venue="binance", groups="A:binance")
    r = listed(book, lst, "SOXXB", "SOXXBUSDT", clock)
    assert r["status"] == "skipped" and "tokenized stock" in r["reason"]


def test_trade_venues_restrict_the_short_venue():
    clock = Clock()
    perps = {"binance": FakePerp("binance", {"XYZ": clock.t - 30 * DAY}, {"XYZ": q(2.0, oi=90e6)}),
             "bybit": FakePerp("bybit", {"XYZ": clock.t - 30 * DAY}, {"XYZ": q(2.0, oi=20e6)})}
    book, lst = mk(clock, perps=perps, groups="B:upbit", trade_venues="bybit,gate")
    r = listed(book, lst, "XYZ", "KRW-XYZ", clock)
    assert r["status"] == "entered"
    assert book.open_positions()[0]["venue"] == "bybit"


def test_trade_venues_without_a_perp_skip_but_age_uses_all_perps():
    clock = Clock()
    perps = {"binance": FakePerp("binance", {"XYZ": clock.t - 30 * DAY}, {"XYZ": q(2.0)})}
    book, lst = mk(clock, perps=perps, groups="B:upbit", trade_venues="bybit,gate")
    r = listed(book, lst, "XYZ", "KRW-XYZ", clock)
    assert r["kind"] == "B"                              # Binance perp launch still counts as age evidence
    assert r["status"] == "skipped" and r["reason"] == "no perp on bybit/gate"


def test_own_venue_spot_listing_time_is_not_age_evidence():
    clock = Clock()
    perps = {"bybit": FakePerp("bybit", {"NEW": clock.t + 10}, {"NEW": q(1.0)})}   # perp launches after listing
    ages = Ages({"NEW": {"okx": clock.t - 2 * 3600}})   # OKX instrument listTime before the first trade
    book, lst = mk(clock, venue="okx", perps=perps, ages=ages, groups="A:okx")
    r = listed(book, lst, "NEW", "NEW-USDT", clock)
    assert r["kind"] == "A"


def test_stop_closes_at_or_above_the_stop():
    clock = Clock()
    pp = FakePerp("bybit", {"XYZ": clock.t - 30 * DAY}, {"XYZ": q(2.0)})
    book, lst = mk(clock, perps={"bybit": pp}, groups="B:upbit", stop_pct=25)
    listed(book, lst, "XYZ", "KRW-XYZ", clock)
    pp.qs["XYZ"] = q(2.4)
    book.manage()
    assert book.open_positions()                        # +20%: still open
    pp.qs["XYZ"] = q(2.6)
    book.manage()
    p = book.s.q("SELECT * FROM positions")[0]
    assert p["status"] == "closed" and p["exit_px"] == 2.6
    assert book.s.q("SELECT data FROM events WHERE kind='short_close'") is not None


def test_no_stop_by_default():
    clock = Clock()
    pp = FakePerp("bybit", {"XYZ": clock.t - 30 * DAY}, {"XYZ": q(2.0)})
    book, lst = mk(clock, perps={"bybit": pp}, groups="B:upbit")
    listed(book, lst, "XYZ", "KRW-XYZ", clock)
    pp.qs["XYZ"] = q(3.0)
    book.manage()
    assert book.open_positions()


def test_stop_profiles_only_below_liquidation_and_cap_the_loss():
    clock = Clock()
    pp = FakePerp("bybit", {"XYZ": clock.t - 30 * DAY}, {"XYZ": q(2.0)})
    book, lst = mk(clock, perps={"bybit": pp}, groups="B:upbit", stop_profiles="25,50", leverage_profiles="1,2,3")
    combos = leverage.combos(book.cfg)
    assert (2.0, 0.25) in combos and (3.0, 0.25) in combos and (1.0, 0.5) in combos
    assert (2.0, 0.5) not in combos                     # 2x liquidates at +47.5%, before a +50% stop
    listed(book, lst, "XYZ", "KRW-XYZ", clock)
    pp.qs["XYZ"] = q(2.7)                               # +35%
    book.manage()
    prof = {p["label"]: p for p in leverage.profiles(book)["profiles"]}
    assert prof["1x stop +25%"]["stopped"] == 1
    assert prof["1x stop +25%"]["nav_usd"] > prof["1x"]["nav_usd"]
    assert prof["3x"]["liquidated"] == 1 and prof["3x stop +25%"]["liquidated"] == 0
    book.snapshot()
    assert book.s.q("SELECT COUNT(*) AS n FROM lev_equity_s")[0]["n"] == 4


def test_book_env_overrides_and_never_live():
    env = {"SB_GROUPS": "B:upbit", "SB_R3_GROUPS": "B:bithumb", "SB_LIVE": "1", "SB_LIVE_CONFIRM": "x", "SB_HEALTH_PORT": "8080"}
    e = book_env(env, "r3")
    assert e["SB_GROUPS"] == "B:bithumb" and e["SB_LIVE"] == "0" and "SB_LIVE_CONFIRM" not in e
    assert e["SB_DB_PATH"] == "/data/shortbook_r3.db" and e["SB_HEALTH_PORT"] == "8081"
    cfg = Config.from_env(env, book="r3")
    assert cfg.groups == "B:bithumb" and cfg.live == 0
    assert Config.from_env(env).groups == "B:upbit"     # the main book is unchanged


class P:
    def __init__(self, rc_after=None):
        self.n, self.rc_after, self.returncode, self.terminated = 0, rc_after, None, False

    def poll(self):
        self.n += 1
        if self.rc_after is not None and self.n > self.rc_after:
            self.returncode = 1
        return self.returncode

    def terminate(self):
        self.terminated = True


def test_multi_restarts_an_extra_book_and_stops_with_the_main_book(monkeypatch):
    started = []
    procs = iter([P(rc_after=6), P(rc_after=1), P()])
    def popen(env):
        started.append(env.get("SB_DB_PATH")); return next(procs)
    monkeypatch.setattr(multi, "RESTART_S", 0.0)
    monkeypatch.setattr(multi, "START_DELAY_S", 0.0)
    rc = multi.main({"SB_EXTRA_BOOKS": "r3", "SB_DB_PATH": "/data/shortbook.db"}, popen=popen, sleep=lambda s: None, max_loops=20)
    assert started[0] == "/data/shortbook.db" and started.count("/data/shortbook_r3.db") == 2
    assert rc == 1


def test_bithumb_price_at_uses_korea_time():
    h = FakeHttp({"/candles/minutes/1": lambda p: [{"trade_price": 1400.0 if p["market"] == "KRW-X" else 1400.0 / 2,
                                                    "candle_date_time_utc": "2026-01-01T00:00:00"}]})
    b = Bithumb(h)
    assert b.price_at("KRW-X", 1_767_225_600) == 2.0
    assert h.calls[0][1]["to"] == "2026-01-01 09:01:00"


def test_okx_spot_adapter():
    h = FakeHttp({"/public/instruments": {"data": [
        {"instId": "NEW-USDC", "baseCcy": "NEW", "quoteCcy": "USDC", "state": "live"},
        {"instId": "NEW-USDT", "baseCcy": "NEW", "quoteCcy": "USDT", "state": "live"},
        {"instId": "OLD-EUR", "baseCcy": "OLD", "quoteCcy": "EUR", "state": "live"}]},
        "/market/candles": {"data": [["1767225720000", "1", "1", "1", "1.1"], ["1767225660000", "1", "1", "1", "1.0"]]},
        "/market/history-candles": {"data": [["1767225660000", "1", "1", "1", "1.05"]]},
        "/market/ticker": {"data": [{"last": "1.2"}]}})
    o = OKXSpot(h)
    assert o.markets() == {"NEW": "NEW-USDT"}
    assert o.first_trade("NEW-USDT") == 1767225660
    assert o.price_at("NEW-USDT", 1767225700) == 1.05
    assert o.price_usd("NEW-USDT") == 1.2


def test_kraken_spot_adapter():
    h = FakeHttp({"/AssetPairs": {"result": {
        "XXBTZUSD": {"wsname": "XBT/USD"}, "XBTUSDT": {"wsname": "XBT/USDT"}, "NEWEUR": {"wsname": "NEW/EUR"},
        "NEWUSDT": {"wsname": "NEW/USDT"}, "NEWUSD.d": {"wsname": "NEW/USD"}}},
        "/Trades": {"result": {"NEWUSDT": [["1.0", "5", 1767225660.5, "b", "m", ""]], "last": "1"}},
        "/Ticker": {"result": {"NEWUSDT": {"c": ["1.3", "1"]}}},
        "/OHLC": {"result": {"NEWUSDT": [[1767225600, "1", "1", "1", "1.01"], [1767225660, "1", "1", "1", "1.02"],
                                         [1767225720, "1", "1", "1", "1.09"]], "last": 1}}})
    k = KrakenSpot(h)
    assert k.markets() == {"BTC": "XXBTZUSD", "NEW": "NEWUSDT"}
    assert k.first_trade("NEWUSDT") == 1767225660.5
    assert k.price_usd("NEWUSDT") == 1.3
    assert k.price_at("NEWUSDT", 1767225700) == 1.02


def test_binance_spot_asks_for_slim_exchangeinfo_and_falls_back():
    slim = {"symbols": [{"symbol": "NEWUSDT", "baseAsset": "NEW"}]}
    h = FakeHttp({"/exchangeInfo": lambda p: slim if p and p.get("showPermissionSets") == "false" else None,
                  "/ticker/price": []})
    assert BinanceSpot(h).markets() == {"NEW": "NEWUSDT"}
    assert h.calls[0][1] == {"showPermissionSets": "false"}
    h2 = FakeHttp({"/exchangeInfo": lambda p: None if p else slim, "/ticker/price": []})   # mirror refuses the param
    assert BinanceSpot(h2).markets() == {"NEW": "NEWUSDT"}


def test_multi_oom_adj_is_fail_soft():
    class X: pid = 999999999
    multi.oom_adj(X(), 800)   # no such /proc entry: must not raise


def test_r3_feed_carries_its_own_groups_research_backtest_and_venues():
    """12-07: the R3 view showed the main book's research, backtest and universe."""
    from shortbook import cli
    from tests.test_shortbook import make
    clock = Clock()
    groups = "B:upbit,B:binance,B:bithumb,A:upbit,A:binance,A:okx,A:bithumb,A:kraken"
    book, _ = make(clock, book="r3", groups=groups, trade_venues="bybit,gate")
    f = cli.feed(book, now=clock.t)
    g = f["strategies"][0]["groups"]
    assert len(g) == 8 and g["A okx"]["research_pct"] == 12.0 and g["B bithumb"]["open"] == 0
    assert "Bybit/Gate" in f["strategies"][0]["about"] and "OKX" in f["strategies"][0]["about"] and f["book"] == "r3"
    lev = f["leverage"]
    assert lev["backtest"]["1"] == [149, -29] and len(lev["backtest_cols"]) == 2 and "R3" in lev["backtest_note"]
    main, _ = make(clock)
    m = cli.feed(main, now=clock.t)
    assert m["leverage"]["backtest"]["1"][0] == 1.27 and m["strategies"][0]["groups"]["B upbit"]["research_pct"] == 13.3
    assert book_env({}, "r3")["SB_BOOK"] == "r3"
