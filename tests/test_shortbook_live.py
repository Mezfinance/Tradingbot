"""Live mirror of the short book (shortbook/live.py). Offline only: fake venues and a mock HTTP transport."""
import hashlib, hmac, json
import httpx
from shortbook.config import Config
from shortbook.live import BybitLive, GateLive, LiveBook, LiveError, LIVE_CONFIRM, floor_step
from shortbook.store import Store

REAL = {"SB_LIVE_CONFIRM": LIVE_CONFIRM}


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def paper(store, pid, base, entry_ts, perps, px=1.0, status="open", exit_px=None):
    store.x("INSERT INTO listings (id, venue, base, symbol, status, data) VALUES (?, 'upbit', ?, ?, 'entered', ?)",
            (pid, base, "KRW-" + base, json.dumps({"perps": perps})))
    store.x("INSERT INTO positions (id, listing_id, group_name, base, venue, symbol, mult, size_usd, entry_px, entry_ts,"
            " due_ts, fees_usd, status, exit_px) VALUES (?, ?, 'B upbit', ?, 'gate', ?, 1, 100000, ?, ?, ?, 0, ?, ?)",
            (pid, pid, base, base + "USDT", px, entry_ts, entry_ts + 7 * 86400, status, exit_px))


class FakeVenue:
    def __init__(self, name, equity=1000.0, px=2.0, fail_open=False):
        self.name, self.eq, self.px, self.fail_open = name, equity, px, fail_open
        self.opens, self.covers, self.short = [], [], {}

    def equity(self):
        return self.eq

    def open_short(self, symbol, usd, link):
        if self.fail_open:
            raise LiveError("rejected")
        self.opens.append((symbol, usd, link))
        units = usd / self.px
        self.short[symbol] = units
        return {"status": "Filled", "qty": units, "units": units, "px": self.px, "fee": 0.05}

    def cover(self, symbol, link):
        self.covers.append((symbol, link))
        u = self.short.pop(symbol, 0)
        return {"status": "Filled", "qty": u, "units": u, "px": self.px * 0.8, "fee": 0.04}

    def short_qty(self, symbol):
        return self.short.get(symbol, 0)

    def find(self, symbol, link):
        return None


def live(clock, venues=None, env=REAL, **cfg):
    s = Store(":memory:")
    lb = LiveBook(Config(db_path=":memory:", live=1, **cfg), s, venues=venues, env=env, now=clock, arm=True)
    return lb, s


def test_dry_run_copies_only_new_paper_shorts_and_needs_no_keys():
    c = Clock()
    lb, s = live(c, env={})
    assert lb.mode == "dry" and lb.venues == {}
    paper(s, 1, "OLD", c.t - 60, {"bybit": {"symbol": "OLDUSDT", "price": 1.0}})     # before arming: never copied
    c.t += 100
    paper(s, 2, "NEW", c.t - 10, {"gate": {"symbol": "NEW_USDT", "price": 2.0}})
    lb.sync()
    rows = {r["base"]: r for r in lb.rows()}
    assert "OLD" not in rows
    assert rows["NEW"]["status"] == "dry" and rows["NEW"]["venue"] == "gate" and rows["NEW"]["usd"] == 100.0
    lb.sync()
    assert len(lb.rows()) == 1                                   # one live row per paper short
    s.x("UPDATE positions SET status='closed', exit_px=1.6 WHERE id=2")
    lb.sync()
    r = lb.rows()[0]
    assert r["status"] == "dry_closed" and abs(r["pnl_usd"] - (50 * 0.4 - 0.2)) < 1e-9


def test_real_prefers_bybit_then_gate_sizes_and_caps():
    c = Clock()
    by, ga = FakeVenue("bybit"), FakeVenue("gate", equity=500)
    lb, s = live(c, {"bybit": by, "gate": ga}, live_max_trade_usd=120)
    c.t += 10
    paper(s, 1, "AAA", c.t, {"bybit": {"symbol": "AAAUSDT"}, "gate": {"symbol": "AAA_USDT"}})
    paper(s, 2, "BBB", c.t, {"gate": {"symbol": "BBB_USDT"}, "binance": {"symbol": "BBBUSDT"}})
    paper(s, 3, "CCC", c.t, {"binance": {"symbol": "CCCUSDT"}})
    lb.sync()
    assert by.opens == [("AAAUSDT", 120.0, "sb1o")]              # 10% of $1,500 = $150, capped at $120
    assert ga.opens == [("BBB_USDT", 120.0, "sb2o")]
    st = {r["base"]: r["status"] for r in lb.rows()}
    assert st == {"AAA": "open", "BBB": "open", "CCC": "skipped"}


def test_gross_cap_and_nav_floor_halt():
    c = Clock()
    by = FakeVenue("bybit", equity=1000)
    lb, s = live(c, {"bybit": by}, live_gross_cap_pct=15)
    c.t += 10
    paper(s, 1, "AAA", c.t, {"bybit": {"symbol": "AAAUSDT"}})
    paper(s, 2, "BBB", c.t, {"bybit": {"symbol": "BBBUSDT"}})
    lb.sync()
    assert [o[1] for o in by.opens] == [100.0, 50.0]            # 15% of $1,000 gross: $100, then the $50 left
    by.eq = 700
    paper(s, 3, "CCC", c.t, {"bybit": {"symbol": "CCCUSDT"}})
    lb.sync()
    assert lb.halted() and "CCCUSDT" not in [o[0] for o in by.opens]


def test_cover_at_paper_close_and_kill_switch():
    c = Clock()
    by = FakeVenue("bybit")
    lb, s = live(c, {"bybit": by})
    c.t += 10
    paper(s, 1, "AAA", c.t, {"bybit": {"symbol": "AAAUSDT"}})
    paper(s, 2, "BBB", c.t, {"bybit": {"symbol": "BBBUSDT"}})
    lb.sync()
    s.x("UPDATE positions SET status='closed' WHERE id=1")
    lb.sync()
    r = {x["base"]: x for x in lb.rows()}
    assert r["AAA"]["status"] == "closed" and abs(r["AAA"]["pnl_usd"] - (50 * 0.4 - 0.09)) < 1e-9
    out = lb.stop()
    assert lb.halted() and out["open"] == [] and {x[0] for x in by.covers} == {"AAAUSDT", "BBBUSDT"}
    paper(s, 3, "CCC", c.t, {"bybit": {"symbol": "CCCUSDT"}})
    lb.sync()
    assert "CCCUSDT" not in [o[0] for o in by.opens]           # halted: nothing new
    c.t += 5
    lb.resume()
    lb.sync()
    assert "CCCUSDT" not in [o[0] for o in by.opens]           # opened while halted: never back-filled


def test_failed_open_is_journalled_not_retried():
    c = Clock()
    by = FakeVenue("bybit", fail_open=True)
    lb, s = live(c, {"bybit": by})
    c.t += 10
    paper(s, 1, "AAA", c.t, {"bybit": {"symbol": "AAAUSDT"}})
    lb.sync(); lb.sync()
    r = lb.rows()
    assert len(r) == 1 and r[0]["status"] == "failed" and "rejected" in r[0]["note"]


def test_transfer_offset_keeps_book_nav_and_free_margin_caps_size():
    c = Clock()
    by, ga = FakeVenue("bybit", equity=810), FakeVenue("gate", equity=300)
    ga.available = lambda: 150.0
    lb, s = live(c, {"bybit": by, "gate": ga}, live_max_trade_usd=0)
    lb.sync()
    assert s.get("live_nav") == 1110
    ga.eq = 150                                                  # $150 taken out of Gate by hand
    lb.transfer(withdraw_usd=150, venue="gate", note="sniper top-up")
    c.t += 10
    paper(s, 1, "AAA", c.t, {"gate": {"symbol": "AAA_USDT"}})
    lb.sync()
    st = lb.status()
    assert st["nav_usd"] == 1110 and st["nav_real_usd"] == 960 and st["nav_offset_usd"] == 150
    assert ga.opens == [("AAA_USDT", 111.0, "sb1o")]            # 10% of book NAV, not of what's left
    ga.available = lambda: 60.0                                  # less free cash than 10%: cut to 97% of it
    paper(s, 2, "BBB", c.t, {"gate": {"symbol": "BBB_USDT"}})
    lb.sync()
    assert abs(ga.opens[-1][1] - 58.2) < 1e-9 and "free margin" in lb.rows()[-1]["note"]
    by.eq = 560                                                  # book NAV 560+150+150 = 860: no halt
    lb.sync()
    assert not lb.halted()
    by.eq = 400                                                  # real losses: 400+150+150 = 700 < 750
    lb.sync()
    assert lb.halted()
    lb.transfer(deposit_usd=150)
    assert lb.offset() == 0


def test_bybit_available_in_isolated_margin_uses_usdt_row():
    acct = {"totalEquity": "944", "totalAvailableBalance": "", "coin": [
        {"coin": "USDT", "walletBalance": "830", "totalPositionIM": "111", "totalOrderIM": "0"}]}

    def handler(req):
        return httpx.Response(200, json={"retCode": 0, "result": {"list": [acct]}})

    b = BybitLive("K", "S", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert b.available() == 719.0                               # 12-23 DIA: '' had read as $0
    acct["totalAvailableBalance"] = "650"
    assert b.available() == 650.0


def test_zero_or_failed_free_margin_read_is_logged_not_sized_to_zero():
    c = Clock()
    by = FakeVenue("bybit", equity=1000)
    by.available = lambda: 0.0
    lb, s = live(c, {"bybit": by}, live_max_trade_usd=0)
    c.t += 10
    paper(s, 1, "DIA", c.t, {"bybit": {"symbol": "DIAUSDT"}})
    lb.sync()
    assert by.opens == [("DIAUSDT", 100.0, "sb1o")]
    ev = s.q("SELECT data FROM events WHERE kind='live_error'")
    assert ev and "free_margin" in ev[0]["data"]

    def boom():
        raise LiveError("timeout")
    by.available = boom
    paper(s, 2, "EEE", c.t, {"bybit": {"symbol": "EEEUSDT"}})
    lb.sync()
    assert by.opens[-1][0] == "EEEUSDT" and "unread" in lb.rows()[-1]["note"]


def test_floor_step():
    assert floor_step(12.3456, 0.01) == 12.34 and floor_step(7, 1) == 7 and floor_step(0.3, 0.1) == 0.3


# ---------------------------------------------------------------- exchange clients over a mock transport
def test_bybit_signs_and_sends_a_rounded_market_sell():
    sent = []

    def handler(req):
        sent.append(req)
        p = req.url.path
        res = {"/v5/account/info": {"unifiedMarginStatus": 5, "marginMode": "ISOLATED_MARGIN"},
               "/v5/market/tickers": {"list": [{"lastPrice": "0.37"}]},
               "/v5/market/instruments-info": {"list": [{"lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1",
                                                                            "minNotionalValue": "5"}}]},
               "/v5/order/create": {"orderId": "x"},
               "/v5/order/realtime": {"list": [{"orderStatus": "Filled", "cumExecQty": "270", "avgPrice": "0.3701",
                                                "cumExecFee": "0.055", "orderId": "x"}]}}.get(p, {})
        code = 110043 if p == "/v5/position/set-leverage" else 0
        return httpx.Response(200, json={"retCode": code, "retMsg": "", "result": res})

    b = BybitLive("K", "S", client=httpx.Client(transport=httpx.MockTransport(handler)), now=lambda: 1.7e9)
    o = b.open_short("FOOUSDT", 100.0, "sb7o")
    assert o["units"] == 270 and o["px"] == 0.3701
    order = [r for r in sent if r.url.path == "/v5/order/create"][0]
    body = json.loads(order.content)
    assert body == {"category": "linear", "symbol": "FOOUSDT", "side": "Sell", "orderType": "Market", "qty": "270",
                    "orderLinkId": "sb7o", "positionIdx": 0}
    h = order.headers
    want = hmac.new(b"S", (h["X-BAPI-TIMESTAMP"] + "K" + "5000" + order.content.decode()).encode(), hashlib.sha256).hexdigest()
    assert h["X-BAPI-SIGN"] == want


def test_bybit_refuses_cross_margin_unified_account():
    def handler(req):
        res = {"unifiedMarginStatus": 5, "marginMode": "REGULAR_MARGIN"} if req.url.path == "/v5/account/info" else {}
        return httpx.Response(200, json={"retCode": 0, "result": res})

    b = BybitLive("K", "S", client=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        b.open_short("FOOUSDT", 100.0, "sb1o")
        assert False
    except LiveError as e:
        assert "ISOLATED_MARGIN" in str(e)


def test_gate_short_in_contracts_with_text_and_signature():
    sent = []

    def handler(req):
        sent.append(req)
        p = req.url.path
        if p.endswith("/contracts/FOO_USDT"):
            return httpx.Response(200, json={"quanto_multiplier": "10", "last_price": "0.5", "order_size_min": 1})
        if p.endswith("/orders"):
            return httpx.Response(201, json={"id": 9, "size": -20, "left": 0, "fill_price": "0.499", "finish_as": "filled"})
        if p.endswith("/accounts"):
            return httpx.Response(200, json={"total": "300", "in_dual_mode": False})
        if p.endswith("/my_trades"):
            return httpx.Response(200, json=[{"fee": "0.05"}])
        return httpx.Response(200, json={})

    g = GateLive("K", "S", client=httpx.Client(transport=httpx.MockTransport(handler)), now=lambda: 1.7e9)
    o = g.open_short("FOO_USDT", 100.0, "sb3o")
    assert o["units"] == 200 and o["px"] == 0.499 and o["fee"] == 0.05
    order = [r for r in sent if r.url.path.endswith("/orders")][0]
    assert json.loads(order.content) == {"contract": "FOO_USDT", "size": -20, "price": "0", "tif": "ioc", "text": "t-sb3o"}
    s = "\n".join(["POST", "/api/v4/futures/usdt/orders", "", hashlib.sha512(order.content).hexdigest(), "1700000000"])
    assert order.headers["SIGN"] == hmac.new(b"S", s.encode(), hashlib.sha512).hexdigest()
    lev = [r for r in sent if r.url.path.endswith("/leverage")][0]
    assert lev.url.params["leverage"] == "1"


def test_crash_mid_open_is_reconciled_from_the_client_order_id():
    c = Clock()
    by = FakeVenue("bybit")
    by.find = lambda symbol, link: {"status": "Filled", "qty": 40.0, "units": 40.0, "px": 2.5, "fee": 0.05}
    lb, s = live(c, {"bybit": by})
    c.t += 10
    paper(s, 1, "AAA", c.t, {"bybit": {"symbol": "AAAUSDT"}})
    lb._insert(paper_id=1, base="AAA", due=c.t + 7 * 86400, venue="bybit", symbol="AAAUSDT", status="opening",
               usd=100, link="sb1o")
    lb.sync()
    r = lb.rows()[0]
    assert r["status"] == "open" and r["units"] == 40 and r["usd"] == 100 and by.opens == []   # no second order


def test_cli_live_commands_without_keys(tmp_path, monkeypatch, capsys):
    from shortbook import cli
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "sb.db"))
    for k in ("BYBIT_API_KEY", "BYBIT_API_SECRET", "GATE_API_KEY", "GATE_API_SECRET", "SB_LIVE_CONFIRM"):
        monkeypatch.delenv(k, raising=False)
    assert cli.main(["live-check"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["confirm_set"] is False and out["keys"].startswith("none")
    assert cli.main(["live-status"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "dry"
    assert cli.main(["live-stop"]) == 0
    assert json.loads(capsys.readouterr().out)["halt"] == "live-stop"
    assert cli.main(["live-setup"]) == 1


def test_gate_refuses_dual_mode():
    def handler(req):
        if req.url.path.endswith("/contracts/FOO_USDT"):
            return httpx.Response(200, json={"quanto_multiplier": "1", "last_price": "1"})
        if req.url.path.endswith("/accounts"):
            return httpx.Response(200, json={"in_dual_mode": True})
        raise AssertionError("no order may be sent: " + req.url.path)

    g = GateLive("K", "S", client=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        g.open_short("FOO_USDT", 100.0, "sb1o")
        assert False
    except LiveError as e:
        assert "dual" in str(e)


def test_live_close_covers_one_short_and_books_it():
    c = Clock()
    by = FakeVenue("bybit")
    lb, s = live(c, {"bybit": by})
    c.t += 10
    paper(s, 1, "AAA", c.t, {"bybit": {"symbol": "AAAUSDT"}})
    paper(s, 2, "BBB", c.t, {"bybit": {"symbol": "BBBUSDT"}})
    lb.sync()
    out = lb.close("aaa")
    r = {x["base"]: x for x in lb.rows()}
    assert r["AAA"]["status"] == "closed" and r["AAA"]["pnl_usd"] is not None
    assert r["BBB"]["status"] == "open" and not lb.halted() and [x[0] for x in by.covers] == ["AAAUSDT"]
    assert s.q("SELECT status FROM positions WHERE id=1")[0]["status"] == "open"     # paper book untouched
    assert "error" in lb.close("ZZZ") and out["closed"][0]["base"] == "AAA"


def test_short_closed_in_app_books_bybit_closed_pnl():
    c = Clock()
    by = FakeVenue("bybit")
    by.last_close = lambda sym, since: {"status": "closed_outside", "units": 50.0, "qty": 50.0, "px": 1.5, "fee": 0.03}
    lb, s = live(c, {"bybit": by})
    c.t += 10
    paper(s, 1, "AAA", c.t, {"bybit": {"symbol": "AAAUSDT"}})
    lb.sync()
    by.short.clear()                                                 # closed by hand in the app
    by.cover = lambda sym, link: {"status": "flat", "qty": 0.0, "px": 0.0, "fee": 0.0, "units": 0.0}
    lb.close("AAA")
    r = lb.rows()[0]
    assert r["status"] == "closed" and r["exit_px"] == 1.5 and abs(r["pnl_usd"] - (50 * 0.5 - 0.05 - 0.03)) < 1e-9
    assert "outside" in r["note"]


def test_bybit_last_close_reads_closed_pnl():
    def handler(req):
        assert req.url.path == "/v5/position/closed-pnl" and req.url.params["symbol"] == "AAAUSDT"
        return httpx.Response(200, json={"retCode": 0, "result": {"list": [
            {"closedSize": "30", "cumExitValue": "45", "closeFee": "0.02"},
            {"closedSize": "20", "cumExitValue": "32", "closeFee": "0.01"}]}})
    v = BybitLive("k", "s", client=httpx.Client(transport=httpx.MockTransport(handler)))
    o = v.last_close("AAAUSDT", 1_800_000_000)
    assert o["units"] == 50 and abs(o["px"] - 77 / 50) < 1e-12 and abs(o["fee"] - 0.03) < 1e-12


# ---------------------------------------------------------------- Bybit Copy Trading Classic (12-13)
class CopyVenue(FakeVenue):
    def __init__(self, name, flags, **kw):
        super().__init__(name, **kw)
        self.flags = flags

    def copy_flag(self, symbol):
        return self.flags.get(symbol)


BOTH = {"bybit": {"symbol": "AAAUSDT", "price": 2.0}, "gate": {"symbol": "AAA_USDT", "price": 2.0}}


def test_copy_check_routes_noncopyable_bybit_symbols_by_rule():
    for rule, flag, want_venue in (("gate", "none", "gate"), ("gate", "both", "bybit"), ("gate", "utaOnly", "bybit"),
                                   ("bybit", "none", "bybit"), ("skip", "none", None)):
        c = Clock()
        by, ga = CopyVenue("bybit", {"AAAUSDT": flag}), FakeVenue("gate")
        lb, s = live(c, venues={"bybit": by, "gate": ga}, live_copy_check=1, live_noncopy=rule)
        c.t += 10
        paper(s, 1, "AAA", c.t - 5, BOTH)
        lb.sync()
        r = lb.rows()[0]
        assert r["venue"] == want_venue, (rule, flag, r["venue"])
        if flag != "both" and flag != "utaOnly":
            assert "copyTrading=none" in (r["note"] or "")
        if want_venue is None:
            assert r["status"] == "skipped" and not by.opens and not ga.opens


def test_copy_check_off_keeps_old_routing_and_noncopy_without_gate_perp_is_skipped():
    c = Clock()
    by = CopyVenue("bybit", {"AAAUSDT": "none"})
    lb, s = live(c, venues={"bybit": by, "gate": FakeVenue("gate")})
    c.t += 10
    paper(s, 1, "AAA", c.t - 5, BOTH)
    lb.sync()
    assert lb.rows()[0]["venue"] == "bybit"
    c = Clock()
    by = CopyVenue("bybit", {"BBBUSDT": "none"})
    lb, s = live(c, venues={"bybit": by, "gate": FakeVenue("gate")}, live_copy_check=1)
    c.t += 10
    paper(s, 1, "BBB", c.t - 5, {"bybit": {"symbol": "BBBUSDT", "price": 2.0}})
    lb.sync()
    assert lb.rows()[0]["status"] == "skipped" and not by.opens


def test_copy_check_in_dry_run_uses_the_public_flag():
    c = Clock()
    s = Store(":memory:")
    lb = LiveBook(Config(db_path=":memory:", live=1, live_copy_check=1), s, env={}, now=c, arm=True,
                  copy_flag=lambda sym: "none")
    c.t += 10
    paper(s, 1, "AAA", c.t - 5, BOTH)
    lb.sync()
    r = lb.rows()[0]
    assert r["status"] == "dry" and r["venue"] == "gate" and "sent to gate" in r["note"]


def test_max_trade_usd_zero_means_no_dollar_cap():
    c = Clock()
    by = FakeVenue("bybit", equity=10_000.0)
    lb, s = live(c, venues={"bybit": by}, live_max_trade_usd=0)
    c.t += 10
    paper(s, 1, "AAA", c.t - 5, {"bybit": {"symbol": "AAAUSDT"}})
    lb.sync()
    assert by.opens[0][1] == 1000.0


def test_rehome_covers_old_shorts_with_the_old_key_and_counts_its_equity():
    c = Clock()
    old = FakeVenue("bybit", equity=500.0)
    lb, s = live(c, venues={"bybit": old}, live_min_nav_usd=100)
    c.t += 10
    paper(s, 1, "AAA", c.t - 5, {"bybit": {"symbol": "AAAUSDT"}})
    lb.sync()
    assert old.opens and lb.rows()[0]["venue"] == "bybit"
    new, old2 = FakeVenue("bybit", equity=900.0), FakeVenue("bybit_old", equity=480.0)
    old2.short = dict(old.short)
    lb.venues = {"bybit": new, "bybit_old": old2}
    out = lb.rehome()
    assert out["rehomed"] == ["AAA"] and lb.rows()[0]["venue"] == "bybit_old"
    assert lb.nav() == 900.0 + 480.0
    c.t += 8 * 86400
    lb.sync()
    r = lb.rows()[0]
    assert r["status"] == "closed" and old2.covers and not new.covers
    assert lb.nav() == 900.0                       # nothing left on the old account: its equity leaves NAV


def test_bybit_order_switches_to_hedge_index_on_position_mode_error():
    sent = []

    def handler(req):
        p = req.url.path
        if p == "/v5/order/create":
            body = json.loads(req.content)
            sent.append(body["positionIdx"])
            if body["positionIdx"] == 0:
                return httpx.Response(200, json={"retCode": 10001, "retMsg": "position idx not match position mode"})
            return httpx.Response(200, json={"retCode": 0, "result": {"orderId": "x"}})
        res = {"/v5/account/info": {"unifiedMarginStatus": 5, "marginMode": "ISOLATED_MARGIN"},
               "/v5/market/tickers": {"list": [{"lastPrice": "1"}]},
               "/v5/market/instruments-info": {"list": [{"copyTrading": "both", "lotSizeFilter": {
                   "qtyStep": "1", "minOrderQty": "1", "minNotionalValue": "5"}}]},
               "/v5/order/realtime": {"list": [{"orderStatus": "Filled", "cumExecQty": "100", "avgPrice": "1",
                                                "cumExecFee": "0.05", "orderId": "x"}]},
               "/v5/position/list": {"list": [{"side": "Sell", "size": "100"}]}}.get(p, {})
        code = 110043 if p == "/v5/position/set-leverage" else 0
        return httpx.Response(200, json={"retCode": code, "retMsg": "", "result": res})

    b = BybitLive("K", "S", client=httpx.Client(transport=httpx.MockTransport(handler)), now=lambda: 1.7e9)
    assert b.copy_flag("FOOUSDT") == "both"
    b.open_short("FOOUSDT", 100.0, "sb9o")
    assert sent == [0, 2] and b.pos_idx == 2
    b.cover("FOOUSDT", "sb9c")
    assert sent == [0, 2, 2]


def test_venues_from_env_builds_the_old_bybit_account():
    from shortbook.live import venues_from_env
    v = venues_from_env({"BYBIT_API_KEY": "a", "BYBIT_API_SECRET": "b", "BYBIT_OLD_API_KEY": "c",
                         "BYBIT_OLD_API_SECRET": "d"})
    assert set(v) == {"bybit", "bybit_old"} and v["bybit_old"].name == "bybit_old"


def test_live_test_prints_real_sizing_and_never_leaves_short_open():
    c = Clock()
    by = FakeVenue("bybit", equity=1000)
    by.available = lambda: 698.0
    lb, s = live(c, {"bybit": by}, live_max_trade_usd=0)
    out = lb.test_trade("bybit", "DOGEUSDT", 6.0)
    assert out["next_short_usd"] == 100.0 and not out["would_skip"]
    assert out["left_open_qty"] == 0 and lb.rows() == []
    by.available = lambda: 0.0
    assert lb.test_trade("bybit", "DOGEUSDT", 6.0)["next_short_usd"] == 100.0
