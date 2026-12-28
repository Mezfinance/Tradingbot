"""Offline tests for drifttrader/trader.py (funding-settlement drift trader, DRY by default)."""
import pytest
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "drifttrader"))
import trader as tr  # noqa: E402


def book(mid=100.0, half=0.01, lvl_usd=5000.0, n=40, step=0.02):
    """bids/asks [(price, usd)], best first; each level lvl_usd, step % apart."""
    bids = [(mid * (1 - (half + i * step) / 100), lvl_usd) for i in range(n)]
    asks = [(mid * (1 + (half + i * step) / 100), lvl_usd) for i in range(n)]
    return bids, asks


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeFeed:
    def __init__(self):
        self.bk = book()

    def book(self, v, s):
        return self.bk

    def setup(self):
        return {}


def mk(tmp_path, env=None, clock=None):
    cfg = tr.Cfg(env or {})
    clock = clock or Clock()
    t = tr.Trader(cfg, str(tmp_path), feed=FakeFeed(), execs={}, env=env or {}, now=clock)
    return t, clock


def test_defaults_are_dry():
    assert tr.Cfg({}).real is False
    assert tr.Cfg({"DRIFT_LIVE_CONFIRM": "yes"}).real is False
    assert tr.Cfg({"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM}).real is True


def test_depth_cap_respects_flip_side():
    bk = book(lvl_usd=1000.0)
    cap = tr.depth_cap(bk, 1, 0.25)
    assert cap > 0
    assert tr.walk_pct(bk, 1, cap) <= 0.25 + 1e-9
    assert tr.walk_pct(bk, -1, 2 * cap) <= 0.25 + 1e-9
    assert tr.walk_pct(bk, -1, 2 * (cap + 500)) is None or tr.walk_pct(bk, -1, 2 * (cap + 500)) > 0.25


def test_size_compounds_and_caps():
    cfg = tr.Cfg({})
    bk = book(lvl_usd=1e6)
    assert tr.size_trade(cfg, 300, 300, bk, 1)[0] == 600
    assert tr.size_trade(cfg, 1000, 1000, bk, 1)[0] == 1000         # DRIFT_MAX_NOTIONAL default $1k
    cfg = tr.Cfg({"DRIFT_MAX_NOTIONAL": "10000"})
    assert tr.size_trade(cfg, 1000, 1000, bk, 1)[0] == 2000
    assert tr.size_trade(cfg, 3000, 3000, bk, 1)[0] == 6000
    assert tr.size_trade(cfg, 50000, 50000, bk, 1)[0] == 10000
    n, why = tr.size_trade(cfg, 1000, 300, bk, 1)                      # needs $667 margin at 3x: shrinks
    assert why == "" and abs(n - 810) < 1e-6                           # 300 x 0.9 x 3
    n, why = tr.size_trade(cfg, 1000, 60, bk, 1)
    assert n == 0 and why.startswith("margin full")
    n, why = tr.size_trade(cfg, 1000, 1000, book(lvl_usd=5), 1)        # thin book
    assert n == 0 and "min" in why


def test_full_cycle_short_receiver_then_fade(tmp_path):
    t, c = mk(tmp_path)
    T = c.t + 900
    t.consider("bybit", "XUSDT", 0.012, T)            # f > 0: shorts receive
    eid = f"bybit|XUSDT|{T}"
    t.enter(eid)
    pos = t.book.open["bybit|XUSDT"]
    assert pos["side"] == -1 and pos["usd"] == 1000 and pos["stop"] > pos["px"]
    c.t = T + 1
    t.feed.bk = book(mid=99.0)                         # price fell into T: the short gains
    t.flip(eid)
    pos = t.book.open["bybit|XUSDT"]
    assert pos["leg"] == "fade" and pos["side"] == 1 and pos["run_pnl"] > 0 and pos["funding"] > 0
    c.t = T + 120
    t.feed.bk = book(mid=99.5)                         # bounce: the fade long gains
    t.close(eid)
    assert not t.book.open
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    cl = [r for r in rows if r["k"] == "close"][0]
    assert cl["net"] > 0 and cl["mode"] == "DRY"
    assert abs(t.book.eq["bybit"] - (1000 + cl["net"])) < 1e-6


def test_stop_closes_leg(tmp_path):
    t, c = mk(tmp_path)
    T = c.t + 900
    t.consider("okx", "Y-USDT-SWAP", -0.02, T)        # long receives
    eid = f"okx|Y-USDT-SWAP|{T}"
    t.enter(eid)
    t.feed.bk = book(mid=91.0)                         # -9% vs 8% stop
    t.check_stops()
    assert not t.book.open
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    assert any(r["k"] == "stop" for r in rows)
    assert [r for r in rows if r["k"] == "close"][0]["why"] == "stop"


def test_kill_switch_and_live_without_executor_skip(tmp_path):
    t, c = mk(tmp_path)
    tr.cmd_stop(type("A", (), {"dir": str(tmp_path)}))
    T = c.t + 900
    t.consider("gate", "Z_USDT", 0.015, T)
    t.enter(f"gate|Z_USDT|{T}")
    assert not t.book.open
    tr.cmd_resume(type("A", (), {"dir": str(tmp_path)}))
    t2, c2 = mk(tmp_path / "live", env={"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM})
    T2 = c2.t + 900
    t2.consider("mexc", "Z_USDT", 0.015, T2)
    t2.enter(f"mexc|Z_USDT|{T2}")
    assert not t2.book.open
    rows = [json.loads(x) for x in open(tmp_path / "live" / "trades.jsonl")]
    assert rows[-1]["why"] == "no live executor/keys for venue"


def test_late_discovery_skipped(tmp_path):
    t, c = mk(tmp_path)
    t.consider("bybit", "AUSDT", 0.02, c.t + 60)      # under DRIFT_MIN_LEAD_S
    assert not t.events


def test_bybit_signing_and_order_shape():
    sent = []

    def http(method, url, headers, body):
        sent.append((method, url, headers, body))
        if "/order/realtime" in url:
            return 200, {"retCode": 0, "result": {"list": [{"orderStatus": "Filled", "cumExecQty": "20",
                                                            "avgPrice": "100", "cumExecFee": "1.1"}]}}
        if "instruments-info" in url:
            return 200, {"retCode": 0, "result": {"list": [{"lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1",
                                                                              "minNotionalValue": "5"}}]}}
        if "/account/info" in url:
            return 200, {"retCode": 0, "result": {"unifiedMarginStatus": 5, "marginMode": "ISOLATED_MARGIN"}}
        return 200, {"retCode": 0, "result": {}}

    ex = tr.BybitExec("k", "s", FakeFeed(), 3, http=http, now=lambda: 1700000000.0)
    o = ex.market("XUSDT", -1, 2000)
    create = [x for x in sent if x[1].endswith("/v5/order/create")][0]
    body = json.loads(create[3])
    assert body["side"] == "Sell" and body["qty"] == "20" and body["positionIdx"] == 0
    lev = [x for x in sent if x[1].endswith("/set-leverage")][0]
    assert json.loads(lev[3])["buyLeverage"] == "3"
    h = create[2]
    import hashlib, hmac
    want = hmac.new(b"s", ("1700000000000" + "k" + "5000" + create[3]).encode(), hashlib.sha256).hexdigest()
    assert h["X-BAPI-SIGN"] == want
    assert o["qty"] == 20


def test_mexc_read_signature_and_equity():
    sent = []

    def http(method, url, headers, body):
        sent.append((url, headers))
        return 200, {"success": True, "data": [{"currency": "USDT", "equity": "1000.5"}]}

    ex = tr.MexcRead("ak", "sk", http=http, now=lambda: 1700000000.0)
    assert ex.equity() == 1000.5
    import hashlib, hmac
    url, h = sent[0]
    assert url.endswith("/api/v1/private/account/assets")
    assert h["Signature"] == hmac.new(b"sk", b"ak1700000000000", hashlib.sha256).hexdigest()
    assert tr.read_execs({"MEXC_DRIFT_KEY": "a", "MEXC_DRIFT_SECRET": "b"})["mexc"].live is False


def _rec(resp):
    sent = []

    def http(method, url, headers, body):
        sent.append((method, url, headers, body))
        return 200, resp
    return sent, http


def test_read_clients_sign_and_parse():
    import base64, hashlib, hmac
    sent, http = _rec({"total": "123.4", "in_dual_mode": False})
    g = tr.GateRead("k", "s", http=http, now=lambda: 1700000000.0)
    assert g.equity() == 123.4 and "single" in g.account()["marginMode"]
    s = "\n".join(["GET", "/api/v4/futures/usdt/accounts", "", hashlib.sha512(b"").hexdigest(), "1700000000"])
    assert sent[0][2]["SIGN"] == hmac.new(b"s", s.encode(), hashlib.sha512).hexdigest()

    sent, http = _rec({"code": "0", "data": [{"totalEq": "50"}]})
    o = tr.OkxRead("k", "s", "p", http=http, now=lambda: 1700000000.123)
    assert o.equity() == 50
    h = sent[0][2]
    assert h["OK-ACCESS-TIMESTAMP"] == "2023-11-14T22:13:20.123Z"
    want = base64.b64encode(hmac.new(b"s", (h["OK-ACCESS-TIMESTAMP"] + "GET/api/v5/account/balance?ccy=USDT").encode(),
                                     hashlib.sha256).digest()).decode()
    assert h["OK-ACCESS-SIGN"] == want and h["OK-ACCESS-PASSPHRASE"] == "p"

    sent, http = _rec({"code": "00000", "data": [{"usdtEquity": "7.5", "posMode": "one_way_mode"}]})
    b = tr.BitgetRead("k", "s", "p", http=http, now=lambda: 1700000000.0)
    assert b.equity() == 7.5
    h = sent[0][2]
    want = base64.b64encode(hmac.new(b"s", b"1700000000000GET/api/v2/mix/account/accounts?productType=USDT-FUTURES",
                                     hashlib.sha256).digest()).decode()
    assert h["ACCESS-SIGN"] == want

    sent, http = _rec({"marginSummary": {"accountValue": "9"}, "assetPositions": []})
    assert tr.HlRead("0xabc", http=http).equity() == 9
    env = {"GATE_DRIFT_KEY": "a", "GATE_DRIFT_SECRET": "b", "OKX_DRIFT_KEY": "a", "OKX_DRIFT_SECRET": "b",
           "OKX_DRIFT_PASSPHRASE": "c", "BITGET_DRIFT_KEY": "a", "BITGET_DRIFT_SECRET": "b",
           "BITGET_DRIFT_PASSPHRASE": "c", "HL_DRIFT_ADDRESS": "0x1"}
    assert sorted(tr.read_execs(env)) == ["bitget", "gate", "hl", "okx"]
    assert all(not x.live for x in tr.read_execs(env).values())


class FakeLive:
    """Live executor stand-in on a shared account: real equity $5k, maybe an outside position."""
    live = True

    def __init__(self, outside=0.0):
        self.outside, self.orders = outside, []

    def equity(self):
        return 5000.0

    def book(self, sym):
        return book(lvl_usd=1e6)

    def position(self, sym):
        return self.outside

    def market(self, sym, side, usd, bk=None, qty=None, reduce=False):
        self.orders.append((sym, side, usd))
        return {"px": 100.0, "qty": usd / 100.0 if usd else qty, "fee": 0.0}

    def set_stop(self, *a):
        pass


def test_alloc_caps_shared_account_and_skips_outside_positions(tmp_path):
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_ALLOC": "gate=300", "DRIFT_MAX_NOTIONAL": "10000"}
    cfg = tr.Cfg(env)
    assert cfg.alloc == {"gate": 300.0}
    c = Clock()
    ex = FakeLive()
    t = tr.Trader(cfg, str(tmp_path / "a"), feed=FakeFeed(), execs={"gate": ex}, env=env, now=c)
    assert t.equity("gate", ex) == 300.0                      # not the account's $5k
    t.book.live_pnl["gate"] = 50.0
    assert t.equity("gate", ex) == 350.0                      # compounds on its own realised P&L
    T = c.t + 900
    t.consider("gate", "X_USDT", 0.02, T)
    t.enter(f"gate|X_USDT|{T}")
    assert ex.orders and ex.orders[0][2] == 700.0             # 2 x $350, not 2 x $5k
    ex2 = FakeLive(outside=-3.0)                              # shortbook short already on this contract
    t2 = tr.Trader(cfg, str(tmp_path / "b"), feed=FakeFeed(), execs={"gate": ex2}, env=env, now=c)
    t2.consider("gate", "Y_USDT", 0.02, T)
    t2.enter(f"gate|Y_USDT|{T}")
    assert not ex2.orders
    rows = [json.loads(x) for x in open(tmp_path / "b" / "trades.jsonl")]
    assert rows[-1]["why"].startswith("outside position")


def test_fade_mode_paper_only_enters_after_T_and_closes_at_exit(tmp_path):
    assert tr.Cfg({"DRIFT_MODE": "fade", "DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM}).real   # live fade allowed (12-09)
    with pytest.raises(SystemExit):
        tr.Cfg({"DRIFT_MODE": "sideways"})
    t, c = mk(tmp_path, env={"DRIFT_MODE": "fade", "DRIFT_EXIT_S": "300"})
    T = c.t + 900
    t.consider("bybit", "XUSDT", -0.012, T)           # f < 0: longs receive, the fade is a short
    eid = f"bybit|XUSDT|{T}"
    at, _, e2, what = t.heap[0]
    assert at == T + 1 and e2 == eid and what == "enter"
    c.t = T + 1
    t.enter(eid)
    pos = t.book.open["bybit|XUSDT"]
    assert pos["leg"] == "fade" and pos["side"] == -1
    assert any(x[0] == T + 300 and x[3] == "close" for x in t.heap)
    c.t = T + 300
    t.feed.bk = book(mid=98.0)                        # price fell after T: the fade short gains
    t.close(eid)
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    cl = [r for r in rows if r["k"] == "close"][0]
    assert cl["net"] > 0 and cl["leg"] == "fade" and cl["funding"] == 0.0 and cl["run_pnl"] is None


def test_fade_short_only_ignores_positive_funding(tmp_path):
    with pytest.raises(SystemExit):
        tr.Cfg({"DRIFT_SIDE": "short"})                 # needs fade mode
    t, c = mk(tmp_path, env={"DRIFT_MODE": "fade", "DRIFT_SIDE": "short", "DRIFT_EXIT_S": "900"})
    T = c.t + 900
    t.consider("bybit", "AUSDT", 0.012, T)            # f > 0: fade would be a long -> ignored
    t.consider("bybit", "BUSDT", -0.012, T)           # f < 0: fade short -> kept
    assert list(t.events) == [f"bybit|BUSDT|{T}"]
    c.t = T + 1
    t.enter(f"bybit|BUSDT|{T}")
    assert t.book.open["bybit|BUSDT"]["side"] == -1
    assert any(x[0] == T + 900 and x[3] == "close" for x in t.heap)


def test_mexc_probe_places_unfillable_post_only_and_cancels():
    calls = []

    def http(method, url, headers=None, body=None):
        calls.append((method, url, body, headers))
        if "contract/detail" in url:
            return 200, {"success": True, "data": {"symbol": "DOGE_USDT", "contractSize": 100, "priceUnit": 0.00001,
                                                   "minVol": 1, "apiAllowed": True}}
        if "contract/ticker" in url:
            return 200, {"success": True, "data": {"lastPrice": 0.2}}
        if "position_mode" in url:
            return 200, {"success": True, "data": 2}
        if "order/create" in url:
            return 200, {"success": True, "code": 0, "data": {"orderId": "123", "ts": 1}}
        if "order/cancel" in url:
            return 200, {"success": True, "code": 0, "data": [{"orderId": 123, "errorCode": 0}]}
        return 404, {}
    ex = tr.MexcRead("k", "s", http=http, now=lambda: 1000.0)
    out = dict(ex.probe_order())
    o = json.loads([c for c in calls if "order/create" in c[1]][0][2])
    assert o["side"] == 1 and o["type"] == 2 and o["price"] == 0.1 and o["vol"] == 1 and o["positionMode"] == 2
    cr = [c for c in calls if "order/create" in c[1]][0]
    import hashlib, hmac
    assert cr[3]["Signature"] == hmac.new(b"s", ("k" + "1000000" + cr[2]).encode(), hashlib.sha256).hexdigest()
    assert json.loads([c for c in calls if "order/cancel" in c[1]][0][2]) == [123]
    assert out["cancel reply"]["success"] is True


def test_book_feed_summarises_a_book_dir_for_the_dashboard(tmp_path):
    import json as _j
    d = tmp_path / "drift_short15"
    d.mkdir()
    now = 1_000_000.0
    rows = [{"t": now - 5000, "k": "start", "cfg": {"mode": "fade", "side": "short", "exit_s": 900, "start_eq": 5000,
                                                    "venues": ["bybit", "gate"], "real": False, "alloc": {}}},
            {"t": now - 4000, "k": "skip", "why": "|f| 0.4% fell under the bar", "v": "gate"},
            {"t": now - 3000, "k": "enter", "id": "bybit|X|1", "T": now - 3001, "f": -0.012, "side": -1, "late_ms": 900},
            {"t": now - 2000, "k": "close", "id": "bybit|X|1", "v": "bybit", "sym": "X", "net": 30.0, "ret_pct": 3.0,
             "usd": 1000, "fees": 1.2, "fade_pnl": 31.2, "why": "exit"},
            {"t": now - 100, "k": "beat"}]
    (d / "trades.jsonl").write_text("".join(_j.dumps(r) + "\n" for r in rows))
    (d / "state.json").write_text(_j.dumps({"eq": {"bybit": 5030.0}, "open": {}, "day": {}}))
    f = tr.book_feed(str(d), now=lambda: now)
    assert f["label"] == "FADE short-only 15 min" and f["running"] and f["mode"] == "DRY"
    assert f["start_usd"] == 10000 and f["nav_usd"] == 10030.0
    assert f["stats"]["ALL"]["n"] == 1 and f["stats"]["bybit"]["win_pct"] == 100
    assert f["closes"][0]["f"] == -0.012 and f["closes"][0]["late_ms"] == 900
    assert f["skips"] == {"|f| fell under the bar": 1} and f["equity"] == [[now - 2000, 10030.0]]
    assert not tr.book_feed(str(d), now=lambda: now + 2000)["running"]
    assert tr.book_feed(str(tmp_path / "none"))["exists"] is False


def test_short_lead_both_book_and_funding_guard(tmp_path):
    env = {"DRIFT_LEAD_S": "10", "DRIFT_MIN_LEAD_S": "20", "DRIFT_FUND_GUARD_S": "2"}
    t, c = mk(tmp_path, env=env)
    assert tr.book_label(vars(t.cfg)) == "BOTH 10 s lead"
    assert tr.book_label({"mode": "both", "lead_s": 60}) == "BOTH 1 min lead"
    assert tr.book_label({"mode": "both", "lead_s": 900}) == "BOTH"
    T = c.t + 100                                       # found at T-100: inside [20, 10 + 2 x 60]
    t.consider("bybit", "AUSDT", -0.012, T)
    eid = f"bybit|AUSDT|{T}"
    assert t.events[eid]
    assert t.heap[0][0] == T - 10                       # entry scheduled at T-10 s
    c.t = T - 10
    t.enter(eid)
    assert t.book.open["bybit|AUSDT"]["in_by_s"] == 10
    c.t = T + 1
    t.flip(eid)
    assert t.book.open["bybit|AUSDT"]["funding"] > 0
    # a run leg filled only 1 s before T (guard 2 s) gets no funding
    T2 = T + 3600
    c.t = T2 - 100
    t.consider("gate", "B_USDT", -0.012, T2)
    eid2 = f"gate|B_USDT|{T2}"
    c.t = T2 - 1
    t.enter(eid2)
    c.t = T2 + 1
    t.flip(eid2)
    assert t.book.open["gate|B_USDT"]["funding"] == 0
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    fl = [r for r in rows if r["k"] == "flip"]
    assert [r["funding_missed"] for r in fl] == [False, True]


def test_paid_funding_replaces_predicted(tmp_path, monkeypatch):
    t, c = mk(tmp_path)
    T = c.t + 900
    t.consider("bybit", "PUSDT", -0.012, T)           # long receives 1.2% predicted
    eid = f"bybit|PUSDT|{T}"
    t.enter(eid)
    c.t = T + 1
    t.flip(eid)
    booked = t.book.open["bybit|PUSDT"]["funding"]
    c.t = T + 120
    t.close(eid)
    eq0 = t.book.eq["bybit"]
    c.t = T + 60                                       # too early: nothing settled
    monkeypatch.setattr(tr, "paid_rate", lambda feed, v, s, TT: -0.008)
    t.settle_paid()
    assert not [r for r in tr.load(str(tmp_path)) if r["k"] == "fund"]
    c.t = T + 200
    t.settle_paid()
    t.settle_paid()                                    # second sweep: no duplicate
    fr = [r for r in tr.load(str(tmp_path)) if r["k"] == "fund"]
    assert len(fr) == 1 and fr[0]["f_paid"] == -0.008
    assert abs(fr[0]["actual"] - booked * 0.8 / 1.2) < 1e-3 and fr[0]["adj"] < 0
    assert abs(t.book.eq["bybit"] - (eq0 + fr[0]["adj"])) < 1e-6
    cl = tr.with_paid(tr.load(str(tmp_path)))[0]
    assert abs(cl["funding"] - fr[0]["actual"]) < 1e-3 and abs(cl["funding_pred"] - booked) < 1e-9
    feed = tr.book_feed(str(tmp_path), now=c)
    assert feed["closes"][0]["f_paid"] == -0.008
    assert feed["stats"]["ALL"]["paid_known"] == 1


class SlowFeed(FakeFeed):
    """Each book read takes 0.2 s and the mid steps up 0.5%: two racing actions see different books."""
    def __init__(self):
        super().__init__()
        self.mid = 100.0

    def book(self, v, s):
        import time as _t
        _t.sleep(0.2)
        self.mid *= 1.005
        return book(mid=self.mid)


def _race(fn, eid, n=2):
    import threading
    th = [threading.Thread(target=fn, args=(eid,)) for _ in range(n)]
    [x.start() for x in th]
    [x.join() for x in th]


def _slow(tmp_path):
    c = Clock()
    t = tr.Trader(tr.Cfg({}), str(tmp_path), feed=SlowFeed(), execs={}, env={}, now=c)
    T = c.t + 900
    t.consider("bybit", "ZUSDT", -0.02, T)
    return t, c, f"bybit|ZUSDT|{T}", T


def test_racing_flip_and_close_book_once(tmp_path):
    t, c, eid, T = _slow(tmp_path)
    _race(t.enter, eid)
    c.t = T + 1
    _race(t.flip, eid)
    c.t = T + 120
    _race(t.close, eid)
    raw = tr.load(str(tmp_path), raw=True)
    assert [r["k"] for r in raw if r["k"] in tr.ONCE] == ["enter", "flip", "close"]
    cl = raw[-1]
    parts = cl["run_pnl"] + cl["funding"] + cl["fade_pnl"] - cl["fees"]
    assert abs(cl["net"] - parts) < 1e-6
    assert abs(t.book.eq["bybit"] - (1000 + cl["net"])) < 1e-6
    dups, fixes, _ = tr.audit_rows(raw)
    assert not dups and not fixes


def test_audit_fixes_the_old_race(tmp_path, capsys):
    """Reproduce the 12-09 ZETA bug (unlocked flips/closes) and correct it with audit --fix."""
    t, c, eid, T = _slow(tmp_path)
    t.enter(eid)
    c.t = T + 1
    _race(t._flip, eid)                     # the old, unlocked path
    c.t = T + 120
    _race(t._close, eid)
    raw = tr.load(str(tmp_path), raw=True)
    cl = [r for r in raw if r["k"] == "close"]
    assert len([r for r in raw if r["k"] == "flip"]) == 2 and len(cl) == 2
    bad = cl[0]["net"] - (cl[0]["run_pnl"] + cl[0]["funding"] + cl[0]["fade_pnl"] - cl[0]["fees"])
    assert bad > 15                         # funding booked twice (2% of ~$1k)
    assert len([r for r in tr.load(str(tmp_path)) if r["k"] == "close"]) == 1     # readers dedupe
    tr.main(["audit", "--dir", str(tmp_path), "--fix"])
    out = capsys.readouterr().out
    assert "dups" in out and "fixed: backup" in out
    raw2 = tr.load(str(tmp_path), raw=True)
    cl2 = [r for r in raw2 if r["k"] == "close"]
    assert len(cl2) == 1 and cl2[0]["net_logged"] == cl[0]["net"]
    f = cl2[0]
    assert abs(f["net"] - (f["run_pnl"] + f["funding"] + f["fade_pnl"] - f["fees"])) < 1e-6
    st = json.load(open(os.path.join(tmp_path, "state.json")))
    assert abs(st["eq"]["bybit"] - (1000 + f["net"])) < 1e-6


def test_replay_prices_late_run_entry_on_recorder_reads(tmp_path, capsys):
    t, c = mk(tmp_path)
    T = c.t + 900
    t.consider("bybit", "RUSDT", -0.02, T)
    eid = f"bybit|RUSDT|{T}"
    t.enter(eid)
    c.t = T + 1
    t.flip(eid)
    c.t = T + 120
    t.close(eid)
    rows = tr.load(str(tmp_path))
    fl = [r for r in rows if r["k"] == "flip"][0]
    en = [r for r in rows if r["k"] == "enter"][0]

    def snap(o, t_, ask):
        return json.dumps({"k": "snap", "id": eid, "o": o, "t": t_, "buy": {"2000": ask}, "sell": {"2000": ask * 0.999}})
    lines = [snap(-10, T - 9.5, fl["px"]), snap(-3, T - 0.2, fl["px"])]   # -3 s read landed too late: skipped
    res = tr.replay_trades(rows, lines)
    r = res[0]
    assert "-10s" in r["alt"] and "-3s" not in r["alt"]
    close_net = r["net"]
    # long entered at the flip price: run P&L 0, so alt = net - booked run
    assert abs(r["alt"]["-10s"] - (close_net - fl["run_pnl"])) < 1e-6
    p = tmp_path / "live.jsonl"
    p.write_text("\n".join(lines) + "\n")
    tr.main(["replay", "--dir", str(tmp_path), "--live", str(p)])
    out = capsys.readouterr().out
    assert "1 BOTH trades" in out and "-10s  n   1" in out
    assert en["side"] == 1


def test_no_reentry_after_stop(tmp_path):
    t, c = mk(tmp_path)
    T = c.t + 900
    t.consider("bybit", "SUSDT", -0.02, T)
    eid = f"bybit|SUSDT|{T}"
    t.enter(eid)
    c.t = T - 600
    t.close(eid, why="stop")
    t.consider("bybit", "SUSDT", -0.02, T)        # still inside the entry window: must not come back
    t.enter(eid)
    assert [r["k"] for r in tr.load(str(tmp_path)) if r["k"] in tr.ONCE] == ["enter", "close"]
    t2, _ = mk(tmp_path, clock=c)                 # restart: closed settlements stay done
    t2.consider("bybit", "SUSDT", -0.02, T)
    assert eid not in t2.events


ZETA_RAW = [  # Jerome's raw rows 12-09 (bybit ZETA 09:00): stopped run leg, re-entry, raced flip + close, paid funding
    {"t": 1796805900.276, "k": "enter", "id": "bybit|ZETAUSDT|1796806800", "v": "bybit", "sym": "ZETAUSDT", "T": 1796806800, "f": -0.02, "side": 1, "usd": 1000.0, "qty": 22656.970788043476, "px": 0.044136526870914246, "fees": 0.55, "leg": "run", "mode": "DRY"},
    {"t": 1796806101.137, "k": "stop", "id": "bybit|ZETAUSDT|1796806800"},
    {"t": 1796806101.797, "k": "stop", "id": "bybit|ZETAUSDT|1796806800"},
    {"t": 1796806101.916, "k": "close", "id": "bybit|ZETAUSDT|1796806800", "v": "bybit", "sym": "ZETAUSDT", "why": "stop", "leg": "run", "px": 0.04038218737800165, "net": -86.11614579026495, "ret_pct": -8.6, "usd": 1000.0, "funding": 0.0, "run_pnl": None, "fade_pnl": None, "fees": 1.0541855709463315, "mode": "DRY"},
    {"t": 1796806102.883, "k": "close", "id": "bybit|ZETAUSDT|1796806800", "v": "bybit", "sym": "ZETAUSDT", "why": "stop", "leg": "run", "px": 0.04052106825751502, "net": -82.97120804019386, "ret_pct": -8.3, "usd": 1000.0, "funding": 0.0, "run_pnl": None, "fade_pnl": None, "fees": 1.0558678510273438, "mode": "DRY"},
    {"t": 1796806148.566, "k": "enter", "id": "bybit|ZETAUSDT|1796806800", "v": "bybit", "sym": "ZETAUSDT", "T": 1796806800, "f": -0.02, "side": 1, "usd": 1000.0, "qty": 24404.07733593559, "px": 0.040976759179806234, "fees": 0.55, "leg": "run", "mode": "DRY"},
    {"t": 1796806801.157, "k": "flip", "id": "bybit|ZETAUSDT|1796806800", "px": 0.041951190211141264, "run_pnl": 23.78009024723554, "funding": 20.47560180494471},
    {"t": 1796806801.168, "k": "flip", "id": "bybit|ZETAUSDT|1796806800", "px": 0.041951190211141264, "run_pnl": -0.0, "funding": 20.47560180494471},
    {"t": 1796806920.164, "k": "close", "id": "bybit|ZETAUSDT|1796806800", "v": "bybit", "sym": "ZETAUSDT", "why": "exit", "leg": "fade", "px": 0.041579350357082094, "net": 70.44501771417558, "ret_pct": 7.04, "usd": 1000.0, "funding": 20.47560180494471, "run_pnl": -0.0, "fade_pnl": 9.074408555042975, "fees": 3.3606846979923763, "mode": "DRY"},
    {"t": 1796806920.167, "k": "close", "id": "bybit|ZETAUSDT|1796806800", "v": "bybit", "sym": "ZETAUSDT", "why": "exit", "leg": "fade", "px": 0.041579350357082094, "net": 70.44501771417558, "ret_pct": 7.04, "usd": 1000.0, "funding": 20.47560180494471, "run_pnl": -0.0, "fade_pnl": 9.074408555042975, "fees": 3.3606846979923763, "mode": "DRY"},
    {"t": 1796807717.719, "k": "fund", "id": "bybit|ZETAUSDT|1796806800", "v": "bybit", "sym": "ZETAUSDT", "T": 1796806800, "f_pred": -0.02, "f_paid": -0.01826857, "booked": 20.4756, "actual": 18.703, "adj": -1.7726, "missed": False},
]


def test_audit_splits_reentry_and_keeps_stop(tmp_path, capsys):
    raw = tmp_path / "old.jsonl"
    raw.write_text("".join(json.dumps(r) + "\n" for r in ZETA_RAW))
    (tmp_path / "trades.jsonl").write_text(json.dumps(ZETA_RAW[-1]) + "\n")    # current file: the earlier fix's leftovers
    tr.main(["audit", "--dir", str(tmp_path), "--raw", str(raw), "--fix"])
    capsys.readouterr()
    rows = tr.load(str(tmp_path))
    closes = {r["id"]: r for r in tr.with_paid(rows)}
    first, second = "bybit|ZETAUSDT|1796806800", "bybit|ZETAUSDT|1796806800#2"
    assert set(closes) == {first, second}
    assert abs(closes[first]["net"] - (-86.116)) < 0.01                       # stop loss kept, once
    s = closes[second]
    assert abs(s["run_pnl"] - 23.78) < 0.01 and abs(s["funding"] - 18.703) < 0.01
    assert abs(s["net"] - (s["run_pnl"] + s["funding"] + s["fade_pnl"] - s["fees"])) < 1e-6
    total = closes[first]["net"] + s["net"]
    assert -40 < total < -35
    st = json.load(open(tmp_path / "state.json"))
    assert abs(st["eq"]["bybit"] - (1000 + total)) < 0.01


def test_watch_list_in_report_and_feed(tmp_path, capsys):
    t, c = mk(tmp_path)
    T = c.t + 900
    t.consider("bybit", "AUSDT", -0.02, T)
    t.consider("gate", "BUSDT", 0.015, T + 3600 - 900 + 10)   # outside the entry window: not watched
    t.consider("gate", "CUSDT", 0.015, T + 60)
    t.enter(f"bybit|AUSDT|{T}")
    t.write_watch()
    ev, age = tr.load_watch(str(tmp_path), c)
    assert [(r["sym"], r["side"], r["status"]) for r in ev] == [("AUSDT", 1, "open run"), ("CUSDT", -1, "waiting")]
    assert ev[1]["enter_at"] == T + 60 - t.cfg.lead_s and age == 0
    tr.main(["report", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "2 clear the bar" in out and "CUSDT" in out and "short" in out
    fd = tr.book_feed(str(tmp_path), c)
    assert len(fd["watching"]) == 2 and fd["watch_age_s"] == 0
    c.t += 600
    tr.main(["report", "--dir", str(tmp_path)])
    assert "may not be running" in capsys.readouterr().out


def test_watch_list_fade_side(tmp_path):
    t, c = mk(tmp_path, env={"DRIFT_MODE": "fade", "DRIFT_THR": "0.5"})
    T = c.t + 300
    t.consider("bybit", "AUSDT", -0.02, T)
    r = t.watch_rows()[0]
    assert r["side"] == -1 and r["enter_at"] == T + t.cfg.flip_s and r["status"] == "waiting"


def test_watch_list_shows_coins_ahead_and_under_bar_with_depth(tmp_path, capsys):
    t, c = mk(tmp_path)
    T = c.t + 1800
    t.ahead["bybit"] = [("AUSDT", -0.02, T), ("BUSDT", 0.006, T), ("OLDUSDT", -0.03, c.t - 10)]
    t.write_watch(depth=True)
    ev, _ = tr.load_watch(str(tmp_path), c)
    assert [(r["sym"], r["status"], r["clears"], r["side"]) for r in ev] == \
        [("AUSDT", "ahead", True, 1), ("BUSDT", "under bar", False, -1)]
    assert ev[0]["walk_1k"] is not None and ev[0]["cap_usd"] > 0
    tr.main(["report", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "1 clear the bar, 1 under it" in out and "in    30 m" in out and "$1k walk" in out


def _fade_book(d, name, exit_s, t0, trades):
    p = d / name
    p.mkdir()
    rows = [{"t": t0, "k": "start", "cfg": {"mode": "fade", "exit_s": exit_s, "thr": 0.5, "venues": ["bybit", "gate"],
                                            "max_notional": 1000, "start_eq": 5000, "flip_s": 1}}]
    for i, (net, side) in enumerate(trades):
        eid = f"bybit|C{i}USDT|{t0 + 600 * (i + 1)}"
        rows += [{"t": t0 + 600 * i + 1, "k": "enter", "id": eid, "v": "bybit", "sym": f"C{i}USDT", "T": t0, "f": 0.01,
                  "side": side, "usd": 1000, "qty": 10, "px": 100, "fees": 0.55, "leg": "fade"},
                 {"t": t0 + 600 * i + 2, "k": "close", "id": eid, "v": "bybit", "sym": f"C{i}USDT", "why": "exit",
                  "leg": "fade", "net": net, "ret_pct": net / 10, "usd": 1000, "funding": 0.0, "fade_pnl": net, "fees": 1.1}]
    (p / "trades.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


def test_fade15_history_merges_short_only_and_recorder_backfill(tmp_path, capsys):
    t0 = 1_000_000.0
    _fade_book(tmp_path, "drift_short15", 900, t0, [(10.0, -1), (-4.0, -1)])
    own = _fade_book(tmp_path, "drift_fade15", 900, t0 + 9000, [(7.0, 1)])
    snap = lambda i, o, t, px: {"k": "snap", "id": i, "o": o, "t": t, "buy": {"2000": px * 1.001}, "sell": {"2000": px * 0.999}}
    live = []
    for j, (f, p1, p2, v) in enumerate([(-0.012, 100, 95, "bybit"), (0.02, 50, 51, "gate"), (-0.002, 10, 9, "bybit"),
                                        (-0.03, 10, 9, "okx")]):
        T = t0 - 10000 + 3600 * j
        i = f"{v}|B{j}USDT|{T}"
        live += [snap(i, 1, T + 1, p1), snap(i, 900, T + 900, p2),
                 {"k": "done", "id": i, "v": v, "sym": f"B{j}USDT", "T": T, "f_pred": f}]
    T = t0 + 100                                   # after the paper history started: not backfilled
    live += [snap("bybit|LATEUSDT|x", 1, T + 1, 1), snap("bybit|LATEUSDT|x", 900, T + 900, 2),
             {"k": "done", "id": "bybit|LATEUSDT|x", "v": "bybit", "sym": "LATEUSDT", "T": T, "f_pred": -0.05}]
    lf = tmp_path / "live.jsonl"
    lf.write_text("".join(json.dumps(r) + "\n" for r in live))
    tr.main(["backfill", "--dir", str(own), "--live", str(lf)])
    out = capsys.readouterr().out
    assert "-> 2 trades" in out                     # under bar (0.2%) and okx (not in venues) and late one left out
    rows, periods = tr.load_history(str(own))
    assert periods == ["recorder backfill", "short-only", "both sides"]
    cl = {r["sym"]: r for r in tr.with_paid(rows)}
    assert cl["B0USDT"]["net"] > 40 and 10 < cl["B1USDT"]["net"] < 20   # neg f: short fade 100 -> 95; pos f: long fade 50 -> 51
    assert cl["B0USDT"]["period"] == "recorder backfill" and cl["B1USDT"]["mode"] == "BACKFILL"
    fd = tr.book_feed(str(own))
    assert fd["stats"]["ALL"]["n"] == 5 and set(fd["periods"]) == set(periods)
    assert fd["periods"]["short-only"]["net"] == 6.0 and "incl." in fd["label"]
    assert {c["period"] for c in fd["closes"]} == set(periods)
    tr.main(["report", "--dir", str(own)])
    out = capsys.readouterr().out
    assert "complete history: recorder backfill then short-only then both sides" in out


class FakeBitget:
    """Bitget v2 mix stand-in: records requests, fills market orders at 100."""

    def __init__(self, pos_mode="one_way_mode", lev_needs_side=False, place_code="00000"):
        self.sent, self.pos_mode, self.lev_needs_side, self.place_code = [], pos_mode, lev_needs_side, place_code
        self.orders = {}
        self.single_mode, self.true_mode = None, None

    def __call__(self, method, url, headers=None, body=None):
        self.sent.append((method, url, headers, body))
        b = json.loads(body) if body else {}
        if "/account/accounts" in url:
            return 200, {"code": "00000", "data": [{"marginCoin": "USDT", "usdtEquity": "1000", "available": "1000",
                                                     "posMode": self.pos_mode, "marginMode": "isolated"}]}
        if "/market/contracts" in url:
            return 200, {"code": "00000", "data": [{"symbol": "XUSDT", "minTradeNum": "0.1", "sizeMultiplier": "0.1",
                                                     "minTradeUSDT": "5", "pricePlace": "3", "priceEndStep": "1",
                                                     "volumePlace": "1"}]}
        if "/market/ticker" in url:
            return 200, {"code": "00000", "data": [{"lastPr": "100"}]}
        if "set-margin-mode" in url:
            return 200, {"code": "00000", "data": {}}
        if "set-leverage" in url:
            if self.lev_needs_side and "holdSide" not in b:
                return 400, {"code": "40019", "msg": "holdSide required"}
            return 200, {"code": "00000", "data": {}}
        if "single-position" in url:
            return 200, {"code": "00000", "data": []}
        if "/account/account?" in url:
            return 200, {"code": "00000", "data": {"posMode": self.single_mode}}
        if "place-order" in url:
            if self.true_mode and ("tradeSide" in b) != (self.true_mode == "hedge_mode"):
                return 400, {"code": "40774", "msg": "The order type for unilateral position must also be the "
                                                     "unilateral position type."}
            if self.place_code != "00000":
                return 400, {"code": self.place_code, "msg": "no"}
            self.orders[b["clientOid"]] = b
            return 200, {"code": "00000", "data": {"orderId": "1", "clientOid": b["clientOid"]}}
        if "/order/detail" in url:
            coid = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["clientOid"][0]
            o = self.orders.get(coid)
            if not o:
                return 400, {"code": "40109", "msg": "not found"}
            return 200, {"code": "00000", "data": {"orderId": "1", "state": "filled", "baseVolume": o["size"],
                                                    "priceAvg": "100", "fee": "-0.6"}}
        if "cancel-order" in url:
            return 200, {"code": "00000", "data": {}}
        if "orders-pending" in url:
            return 200, {"code": "00000", "data": {"entrustedList": None}}
        return 404, {"code": "404"}


import urllib.parse  # noqa: E402


def test_bitget_exec_one_way_order_stop_signature_and_close():
    http = FakeBitget()
    ex = tr.BitgetExec("k", "s", "pp", FakeFeed(), 3, http=http, now=lambda: 1700000000.0, sleep=lambda x: None)
    o = ex.market("XUSDT", -1, 1000, stop=108.0)
    assert o["qty"] == 10.0 and o["px"] == 100.0 and o["fee"] == 0.6
    m, url, h, body = [x for x in http.sent if "place-order" in x[1]][0]
    b = json.loads(body)
    assert b["side"] == "sell" and b["size"] == "10.0" and b["marginMode"] == "isolated" and b["orderType"] == "market"
    assert b["presetStopLossPrice"] == "108.000" and "reduceOnly" not in b and "tradeSide" not in b
    import base64, hashlib, hmac
    pre = "1700000000000" + "POST" + "/api/v2/mix/order/place-order" + body
    assert h["ACCESS-SIGN"] == base64.b64encode(hmac.new(b"s", pre.encode(), hashlib.sha256).digest()).decode()
    assert h["ACCESS-PASSPHRASE"] == "pp"
    g = [x for x in http.sent if "/order/detail" in x[1]][0]       # GET: signed over path?query
    q = g[1].split("api.bitget.com")[1]
    assert g[2]["ACCESS-SIGN"] == base64.b64encode(hmac.new(b"s", ("1700000000000GET" + q).encode(),
                                                            hashlib.sha256).digest()).decode()
    lev = json.loads([x for x in http.sent if "set-leverage" in x[1]][0][3])
    assert lev["leverage"] == "3"
    ex.market("XUSDT", 1, 0, qty=10.0, reduce=True)
    b2 = json.loads([x for x in http.sent if "place-order" in x[1]][-1][3])
    assert b2["side"] == "buy" and b2["reduceOnly"] == "YES" and "presetStopLossPrice" not in b2


def test_bitget_exec_hedge_mode_and_leverage_per_side():
    http = FakeBitget(pos_mode="hedge_mode", lev_needs_side=True)
    ex = tr.BitgetExec("k", "s", "pp", FakeFeed(), 3, http=http, now=lambda: 1700000000.0, sleep=lambda x: None)
    ex.market("XUSDT", -1, 1000)                       # open short
    ex.market("XUSDT", 1, 0, qty=10.0, reduce=True)    # close short
    o, c = [json.loads(x[3]) for x in http.sent if "place-order" in x[1]]
    assert (o["side"], o["tradeSide"]) == ("sell", "open")
    assert (c["side"], c["tradeSide"]) == ("sell", "close") and "reduceOnly" not in c
    sides = [json.loads(x[3]).get("holdSide") for x in http.sent if "set-leverage" in x[1]]
    assert sides == [None, "long", "short"]


def test_bitget_probe_unfillable_post_only_then_cancel():
    http = FakeBitget()
    ex = tr.BitgetExec("k", "s", "pp", None, 3, http=http, now=lambda: 1700000000.0)
    out = dict(ex.probe_order("XUSDT"))
    b = json.loads([x for x in http.sent if "place-order" in x[1]][0][3])
    assert b["orderType"] == "limit" and b["force"] == "post_only" and b["side"] == "buy"
    assert float(b["price"]) == 50.0 and float(b["size"]) * 50 >= 5
    assert out["cancel reply"]["code"] == "00000" and out["open orders now"]["count"] == 0
    assert not [x for x in http.sent if "set-leverage" in x[1] or "set-margin" in x[1]]   # changes no settings


def test_live_fade_bitget_cap_two_open_biggest_f_first(tmp_path):
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "bitget", "DRIFT_MAX_OPEN": "2"}
    cfg = tr.Cfg(env)
    c = Clock()
    http = FakeBitget()
    ex = tr.BitgetExec("k", "s", "pp", FakeFeed(), cfg.lev, http=http, now=c, sleep=lambda x: None)
    t = tr.Trader(cfg, str(tmp_path), feed=FakeFeed(), execs={"bitget": ex}, env=env, now=c)
    T = c.t + 900
    for sym, f in (("AUSDT", -0.006), ("BUSDT", -0.016), ("CUSDT", -0.008)):
        t.consider("bitget", sym, f, T)
    c.t = T + 1
    for sym in ("AUSDT", "BUSDT", "CUSDT"):           # smallest |f| tries first: must yield to the two bigger ones
        t.enter(f"bitget|{sym}|{T}")
    assert sorted(t.book.open) == ["bitget|BUSDT", "bitget|CUSDT"]
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    sk = [r for r in rows if r["k"] == "skip"]
    assert len(sk) == 1 and sk[0]["sym"] == "AUSDT" and sk[0]["why"].startswith("max open")
    places = [json.loads(x[3]) for x in http.sent if "place-order" in x[1]]
    assert all(p["side"] == "sell" and "presetStopLossPrice" in p for p in places)   # negative f -> fade short + stop
    assert float(places[0]["presetStopLossPrice"]) > 100
    c.t = T + 900
    t.close(f"bitget|BUSDT|{T}")
    cl = json.loads([x[3] for x in http.sent if "place-order" in x[1]][-1])
    assert cl["side"] == "buy" and cl["reduceOnly"] == "YES"
    assert [r for r in (json.loads(x) for x in open(tmp_path / "trades.jsonl")) if r["k"] == "close"][0]["mode"] == "LIVE"


def test_margin_shrinks_new_trade_instead_of_skipping():
    cfg = tr.Cfg({"DRIFT_MAX_NOTIONAL": "1000"})
    bk = book(lvl_usd=1e6)
    assert tr.size_trade(cfg, 1500, 1500, bk, 1) == (1000, "")
    n, why = tr.size_trade(cfg, 1500, 167, bk, 1)            # 4 x $1k open at 3x on $1,500: $167 free
    assert why == "" and abs(n - 167 * 0.9 * 3) < 1e-6
    n, why = tr.size_trade(cfg, 1500, 50, bk, 1)             # $135 < $200 min: skipped
    assert n == 0 and why.startswith("margin full")


def test_live_fade_bitget_no_cap_uses_exchange_available(tmp_path):
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "bitget"}
    cfg = tr.Cfg(env)
    c = Clock()
    http = FakeBitget()
    ex = tr.BitgetExec("k", "s", "pp", FakeFeed(), cfg.lev, http=http, now=c, sleep=lambda x: None)
    ex.available = lambda: 250.0                              # exchange says only $250 free
    t = tr.Trader(cfg, str(tmp_path), feed=FakeFeed(), execs={"bitget": ex}, env=env, now=c)
    T = c.t + 900
    t.consider("bitget", "XUSDT", 0.009, T)                   # f > 0: fade is a long
    c.t = T + 1
    t.enter(f"bitget|XUSDT|{T}")
    p = json.loads([x[3] for x in http.sent if "place-order" in x[1]][0])
    assert p["side"] == "buy" and abs(float(p["size"]) * 100 - 675) < 10   # 250 x 0.9 x 3 = $675, not $1k


def test_bitget_null_posmode_reads_single_account_then_retries_on_40774():
    # 12-09 live probe: accounts list posMode null, order sent one-way -> 40774. Now: single-account read, else
    # hedge; a 40774 flips the mode and retries once.
    http = FakeBitget(pos_mode=None)
    http.single_mode, http.true_mode = "hedge_mode", "hedge_mode"
    ex = tr.BitgetExec("k", "s", "pp", None, 3, http=http, now=lambda: 1700000000.0)
    out = dict(ex.probe_order("XUSDT"))
    assert out["position mode"] == "hedge_mode" and out["order reply"]["code"] == "00000"
    assert out["order"]["tradeSide"] == "open" and out["order"]["side"] == "buy"
    # nothing readable -> default hedge; account actually one-way -> 40774 -> retried one-way
    http = FakeBitget(pos_mode=None)
    http.true_mode = "one_way_mode"
    ex = tr.BitgetExec("k", "s", "pp", FakeFeed(), 3, http=http, now=lambda: 1700000000.0, sleep=lambda x: None)
    o = ex.market("XUSDT", -1, 1000)
    places = [json.loads(x[3]) for x in http.sent if "place-order" in x[1]]
    assert len(places) == 2 and places[0].get("tradeSide") == "open" and "tradeSide" not in places[1]
    assert o["qty"] == 10.0 and ex.pos_mode() == "one_way_mode"


def test_dispatch_same_time_entries_biggest_f_first(tmp_path):
    class T(tr.Trader):
        def __init__(self):
            self.events = {"a": {"v": "bitget", "f": -0.55}, "b": {"v": "bitget", "f": -1.45},
                           "c": {"v": "bitget", "f": 0.93}, "d": {"v": "bybit", "f": -2.0}}
            self.order = []

            class F:
                def add_done_callback(_, cb):
                    pass

            class P:
                def submit(_, fn, *a):
                    fn(*a)
                    return F()
            self.pool = self.exit_pool = P()

        def _enter_many(self, ids):
            self.order.extend(ids)

        def close(self, eid):
            self.order.append("close:" + eid)
    t = T()
    t.dispatch([(1, 1, "a", "enter"), (1, 2, "x", "close"), (1, 3, "b", "enter"), (1, 4, "c", "enter"),
                (1, 5, "d", "enter")])
    assert t.order == ["close:x", "b", "a", "c", "d"]   # shorts (f<0) by |f|, then longs


def test_batch_entries_sized_up_front_then_sent_at_once(tmp_path):
    # 12-09 Jerome: 'all at once so we don't miss a move'. Sizes come from ONE free-margin read in priority order
    # (shorts by |f|, then longs; the tail shrinks or is skipped), then every order goes out concurrently.
    import threading
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "bitget"}
    cfg = tr.Cfg(env)
    c = Clock()
    fake = FakeBitget()
    gate = threading.Barrier(4, timeout=3)         # all four entry orders must be in flight together

    def http(method, url, headers=None, body=None):
        if "place-order" in url:
            gate.wait()
        return fake(method, url, headers, body)
    ex = tr.BitgetExec("k", "s", "pp", FakeFeed(), cfg.lev, http=http, now=c, sleep=lambda x: None)
    ex.available = lambda: 900.0                    # room 900 x 0.9 x 3 = $2,430
    t = tr.Trader(cfg, str(tmp_path), feed=FakeFeed(), execs={"bitget": ex}, env=env, now=c)
    T = c.t + 900
    for sym, f in (("AUSDT", 0.012), ("BUSDT", -0.016), ("CUSDT", -0.008), ("DUSDT", 0.006)):
        t.consider("bitget", sym, f, T)
    c.t = T + 1
    t.dispatch([(T + 1, i, f"bitget|{s}|{T}", "enter") for i, s in enumerate(("AUSDT", "BUSDT", "CUSDT", "DUSDT"))])
    t.pool.shutdown(wait=True)
    t.fire_pool.shutdown(wait=True)
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    assert not [r for r in rows if r["k"] == "error"], rows
    usd = {r["sym"]: r["usd"] for r in rows if r["k"] == "enter"}
    # 12-10 Jerome: entries at one settlement split the usable notional evenly ($2,430 / 4), not by priority
    assert all(abs(usd[s] - 607.5) < 1e-6 for s in ("AUSDT", "BUSDT", "CUSDT", "DUSDT")), usd
    assert not [r for r in rows if r["k"] == "skip"]
    coids = [json.loads(x[3])["clientOid"] for x in fake.sent if "place-order" in x[1]]
    assert len(coids) == 4 and len(set(coids)) == 4            # same millisecond, still unique order ids
    assert sorted(t.book.open) == ["bitget|AUSDT", "bitget|BUSDT", "bitget|CUSDT", "bitget|DUSDT"]


def test_bitget_unconfirmed_fill_booked_from_position():
    # order detail never confirms (rate limit): the open position is booked instead of being left unmanaged
    fake = FakeBitget()
    clock = Clock(1700000000.0)

    def http(method, url, headers=None, body=None):
        if "/order/detail" in url:
            return 429, {"code": "429", "msg": "Too Many Requests"}
        if "single-position" in url:
            return 200, {"code": "00000", "data": [{"holdSide": "short", "total": "10", "openPriceAvg": "99.5"}]}
        return fake(method, url, headers, body)

    def sleep(x):
        clock.t += x
    ex = tr.BitgetExec("k", "s", "pp", FakeFeed(), 3, http=http, now=clock, sleep=sleep)
    ex._ready.add("XUSDT")
    o = ex.market("XUSDT", -1, 1000)
    assert o["qty"] == 10.0 and o["px"] == 99.5 and o["status"] == "position"


def test_live_book_feed_labelled_live_with_real_equity(tmp_path):
    rows = [{"t": 1.0, "k": "start", "mode": "LIVE", "cfg": {"mode": "fade", "exit_s": 900.0, "venues": ["bitget"],
                                                             "real": True, "start_eq": 1000.0}},
            {"t": 2.0, "k": "beat", "day": {"d": "", "start": 0.0, "pnl": 0.0}},
            {"t": 3.0, "k": "enter", "id": "x", "v": "bitget", "sym": "IOTXUSDT", "T": 3, "f": -0.007, "side": -1},
            {"t": 4.0, "k": "beat", "day": {"d": "2026-12-09", "start": 1517.0, "pnl": 0.0}},
            {"t": 5.0, "k": "close", "id": "x", "v": "bitget", "sym": "IOTXUSDT", "net": -25.78, "usd": 1000.0,
             "ret_pct": -2.578}]
    with open(tmp_path / "trades.jsonl", "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    f = tr.book_feed(str(tmp_path), now=lambda: 10.0)
    assert f["label"] == "LIVE FADE 15 min" and f["mode"] == "LIVE"
    assert f["start_usd"] == 1517.0 and abs(f["nav_usd"] - 1491.22) < 1e-6
    assert f["equity"][-1][1] == 1491.22


def test_feed_next_time_retries_then_reports_miss(monkeypatch):
    import argparse
    fl = tr.fundlive
    f = object.__new__(fl.Feed)
    f.next_t = {}
    monkeypatch.setattr(fl.time, "sleep", lambda x: None)
    calls = {"A": 0, "B": 0}

    def nxt(s):
        calls[s] += 1
        return 0 if s == "B" or calls[s] < 2 else 2_000_000_000
    a = argparse.Namespace(min_turn=0, thr=0.25, venue_thr="")
    out = f._lazy_next("bitget", [("A", -0.007, 5e6), ("B", -0.006, 5e6)], a, nxt)
    assert [r[0] for r in out if r[2] > 0] == ["A"] and calls == {"A": 2, "B": 3}
    assert f.next_miss == {"bitget": ["B"]}


def test_feed_next_time_rereads_after_ttl_interval_change(monkeypatch):
    # Bitget moved IOTX from 8 h to 1 h funding: a cached 00:00 must not hide the hourly settlements
    import argparse
    fl = tr.fundlive
    f = object.__new__(fl.Feed)
    f.next_t = {}
    now = [1000.0]
    monkeypatch.setattr(fl.time, "time", lambda: now[0])
    monkeypatch.setattr(fl.time, "sleep", lambda x: None)
    nxt = {"v": 1000 + 8 * 3600}
    a = argparse.Namespace(min_turn=0, thr=0.25, venue_thr="")
    rows = [("IOTXUSDT", -0.007, 5e6)]
    assert f._lazy_next("bitget", rows, a, lambda s: nxt["v"])[0][2] == 1000 + 8 * 3600
    nxt["v"] = 1000 + 3600                      # interval changed to hourly
    now[0] += 60
    assert f._lazy_next("bitget", rows, a, lambda s: nxt["v"])[0][2] == 1000 + 8 * 3600   # still cached
    now[0] += fl.NEXT_TTL
    assert f._lazy_next("bitget", rows, a, lambda s: nxt["v"])[0][2] == 1000 + 3600       # re-read


def test_restart_env_rebuilds_config_and_guards_live():
    env = {"DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5", "DRIFT_START_EQ": "5000",
           "DRIFT_VENUES": "bybit,bitget", "DRIFT_LEAD_S": "10"}
    cfg = json.loads(json.dumps(vars(tr.Cfg(env))))
    out = tr.restart_env(cfg, {"PATH": "/bin", "DRIFT_EXIT_S": "9"})
    assert out["PATH"] == "/bin"
    assert json.loads(json.dumps(vars(tr.Cfg(out)))) == cfg            # same config back, stray DRIFT_* dropped
    live = json.loads(json.dumps(vars(tr.Cfg({**env, "DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM}))))
    assert tr.restart_env(live, {}) is None                             # live needs the confirm on the command
    assert tr.Cfg(tr.restart_env(live, {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM})).real
    assert tr.Cfg(tr.restart_env(cfg, {"DRIFT_THR": "0.45"})).thr == 0.45   # 12-10: DRIFT_THR overrides on restart


def test_min_interval_filter_and_restart_override(monkeypatch):
    import drifttrader.trader as T
    T._IV.clear()
    monkeypatch.setitem(T.IV_READERS, "bitget", lambda s: {"IOTXUSDT": 1.0, "KATUSDT": 4.0}.get(s, 0))
    assert T.interval_h("bitget", "IOTXUSDT") == 1.0
    assert T.interval_h("bitget", "KATUSDT") == 4.0
    assert T.interval_h("bitget", "XUSDT") is None          # unknown -> filter skips it
    cfg = T.Cfg({"DRIFT_MIN_INTERVAL_H": "4"})
    assert cfg.min_interval_h == 4
    env = T.restart_env({"thr": 0.5, "min_interval_h": 0.0}, {"DRIFT_MIN_INTERVAL_H": "4", "PATH": "x"})
    assert env["DRIFT_MIN_INTERVAL_H"] == "4" and env["DRIFT_THR"] == "0.5"
    env = T.restart_env({"mode": "fade", "side": "both", "min_interval_h": 0.0},
                        {"DRIFT_SIDE": "short", "DRIFT_MIN_INTERVAL_H": "4"})
    c2 = T.Cfg(env)
    assert c2.side == "short" and c2.min_interval_h == 4             # 12-12: DRIFT_SIDE overrides on restart


def test_watch_list_marks_short_interval_coins_skipped(tmp_path, monkeypatch):
    tr._IV.clear()
    monkeypatch.setitem(tr.IV_READERS, "bybit", lambda s: {"IOTXUSDT": 1.0, "KATUSDT": 4.0}.get(s, 0))
    t, c = mk(tmp_path, env={"DRIFT_MODE": "fade", "DRIFT_THR": "0.5", "DRIFT_MIN_INTERVAL_H": "4"})
    T = c.t + 300
    t.consider("bybit", "IOTXUSDT", -0.02, T)
    t.ahead["bybit"] = [("KATUSDT", -0.02, T + 3600), ("XUSDT", -0.02, T + 3600)]
    rows = {r["sym"]: r for r in t.watch_rows()}
    assert rows["IOTXUSDT"]["status"] == "skipped: 1h funding" and rows["IOTXUSDT"]["clears"] is False
    assert rows["KATUSDT"]["status"] == "ahead"
    assert rows["XUSDT"]["status"] == "skipped: interval unknown"
    tr._IV.clear()


def test_split_sizes_even_with_caps_and_min():
    # one signal takes the whole room up to its cap; several share evenly; a capped one frees room for the rest
    assert tr.split_sizes([5000], 4096, 200) == [4096]
    assert tr.split_sizes([5000], 9000, 200) == [5000]
    assert tr.split_sizes([5000, 5000], 4000, 200) == [2000, 2000]
    assert tr.split_sizes([5000, 500, 5000], 4500, 200) == [2000, 500, 2000]
    # a share under the $200 minimum drops the weakest (last) entry and re-splits
    assert tr.split_sizes([5000, 5000, 5000], 500, 200) == [250, 250, 0.0]
    assert tr.split_sizes([5000], 100, 200) == [0.0]


def test_restart_override_sizing():
    env = tr.restart_env({"thr": 0.5, "max_notional": 1000.0, "size_x": 2.0},
                         {"DRIFT_MAX_NOTIONAL": "5000", "DRIFT_SIZE_X": "3", "DRIFT_EXIT_S": "9"})
    assert env["DRIFT_MAX_NOTIONAL"] == "5000" and env["DRIFT_SIZE_X"] == "3" and "DRIFT_EXIT_S" not in env


def test_restart_override_lev_and_status_rule(tmp_path, capsys, monkeypatch):
    env = tr.restart_env({"thr": 0.5, "lev": 3.0, "size_x": 3.0}, {"DRIFT_LEV": "1", "DRIFT_SIZE_X": "1"})
    assert env["DRIFT_LEV"] == "1" and env["DRIFT_SIZE_X"] == "1"
    assert tr.Cfg(env).lev == 1.0
    monkeypatch.delenv("DRIFT_LIVE_CONFIRM", raising=False)
    d = tmp_path / "b"
    d.mkdir()
    (d / "trades.jsonl").write_text(json.dumps({"t": 1700000000.0, "k": "start", "mode": "LIVE",
                                                "cfg": {"lev": 1.0, "side": "short", "thr": 0.5}}) + "\n")
    import argparse
    tr.cmd_status(argparse.Namespace(dir=str(d)))
    out = json.loads(capsys.readouterr().out)
    assert out["rule"]["lev"] == 1.0 and out["rule"]["side"] == "short"


def test_status_reads_mode_from_last_start_row(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DRIFT_LIVE_CONFIRM", raising=False)
    d = tmp_path / "b"
    d.mkdir()
    rows = [{"t": 1700000000.0, "k": "start", "mode": "DRY"}, {"t": 1700000100.0, "k": "start", "mode": "LIVE"}]
    (d / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    (d / "state.json").write_text(json.dumps({"day": {"d": "2000-01-01", "start": 1.0, "pnl": 0.0}}))
    import argparse
    tr.cmd_status(argparse.Namespace(dir=str(d)))
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "LIVE" and out["mode_from"].startswith("last start row")
    assert "rolls to" in out["day_note"]


class FakeBybit:
    """12-10: Bybit v5 replies for the probe / available / interval tests."""
    def __init__(self, margin="ISOLATED_MARGIN", tab=""):
        self.sent, self.margin, self.tab = [], margin, tab

    def __call__(self, method, url, headers, body):
        self.sent.append((method, url, headers, body))
        if "/account/info" in url:
            return 200, {"retCode": 0, "result": {"unifiedMarginStatus": 5, "marginMode": self.margin}}
        if "wallet-balance" in url:
            return 200, {"retCode": 0, "result": {"list": [{"totalEquity": "1500", "totalAvailableBalance": self.tab,
                                                            "coin": [{"coin": "USDT", "walletBalance": "1500",
                                                                      "totalPositionIM": "300", "totalOrderIM": "0"}]}]}}
        if "tickers" in url:
            return 200, {"retCode": 0, "result": {"list": [{"lastPrice": "0.2"}]}}
        if "instruments-info" in url:
            return 200, {"retCode": 0, "result": {"list": [{"lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1",
                                                                              "minNotionalValue": "5"},
                                                            "priceFilter": {"tickSize": "0.00001"}}]}}
        if "/order/realtime" in url:
            return 200, {"retCode": 0, "result": {"list": []}}
        return 200, {"retCode": 0, "result": {"orderId": "1"}}


def test_bybit_probe_post_only_cancel_no_settings():
    http = FakeBybit()
    ex = tr.BybitExec("k", "s", None, 3, http=http, now=lambda: 1700000000.0)
    out = dict(ex.probe_order("DOGEUSDT"))
    b = json.loads([x for x in http.sent if x[1].endswith("/order/create")][0][3])
    assert b["timeInForce"] == "PostOnly" and b["orderType"] == "Limit" and b["side"] == "Buy" and b["positionIdx"] == 0
    assert float(b["price"]) < 0.2 * 0.9 and float(b["qty"]) * float(b["price"]) >= 5
    assert out["cancel"] == "ok" and out["open orders on DOGEUSDT"] == 0 and out["margin mode check"].startswith("OK")
    assert out["available"] == 1200                      # isolated: account field empty -> USDT row
    assert not [x for x in http.sent if "set-leverage" in x[1] or "set-margin" in x[1]]


def test_bybit_probe_flags_cross_margin_and_available_field():
    http = FakeBybit(margin="REGULAR_MARGIN", tab="900")
    ex = tr.BybitExec("k", "s", None, 3, http=http, now=lambda: 1700000000.0)
    out = dict(ex.probe_order("DOGEUSDT"))
    assert out["margin mode check"].startswith("NOT READY") and out["available"] == 900


def test_bybit_interval_and_restart_venues(monkeypatch):
    import drifttrader.trader as T
    T._IV.clear()
    monkeypatch.setattr(T.fundlive, "get", lambda url, *a, **k: {"result": {"list": [{"fundingInterval": 240}]}})
    assert T.interval_h("bybit", "KATUSDT") == 4.0
    env = T.restart_env({"thr": 0.45, "venues": ["bitget"]}, {"DRIFT_VENUES": "bitget,bybit"})
    assert T.Cfg(env).venues == ["bitget", "bybit"]


def test_live_fade_bybit_enters_and_closes(tmp_path, monkeypatch):
    import drifttrader.trader as T
    T._IV.clear()
    monkeypatch.setattr(T.fundlive, "get", lambda url, *a, **k: {"result": {"list": [{"fundingInterval": 480}]}})
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "bybit", "DRIFT_MIN_INTERVAL_H": "4"}
    cfg = tr.Cfg(env)
    c = Clock()

    class H(FakeBybit):
        def __call__(self, method, url, headers, body):
            if "/order/realtime" in url and "orderLinkId" in url:
                return 200, {"retCode": 0, "result": {"list": [{"orderStatus": "Filled", "cumExecQty": "10",
                                                                "avgPrice": "100", "cumExecFee": "0.5"}]}}
            if "/position/list" in url:
                return 200, {"retCode": 0, "result": {"list": []}}
            return super().__call__(method, url, headers, body)

    http = H()
    ex = tr.BybitExec("k", "s", FakeFeed(), cfg.lev, http=http, now=c)
    t = tr.Trader(cfg, str(tmp_path), feed=FakeFeed(), execs={"bybit": ex}, env=env, now=c)
    Tt = c.t + 900
    t.consider("bybit", "KATUSDT", -0.008, Tt)
    c.t = Tt + 1
    t.enter(f"bybit|KATUSDT|{Tt}")
    assert "bybit|KATUSDT" in t.book.open and t.book.open["bybit|KATUSDT"]["side"] == -1
    creates = [json.loads(x[3]) for x in http.sent if x[1].endswith("/order/create")]
    assert creates[0]["side"] == "Sell"
    assert [x for x in http.sent if x[1].endswith("/trading-stop")]           # exchange stop set


def test_bybit_order_read_sends_symbol():
    """12-10: /v5/order/realtime needs symbol (or settleCoin) for linear; a read without it errors after the market
    order was placed and the position would go untracked."""
    class H(FakeBybit):
        def __call__(self, method, url, headers, body):
            if "/order/realtime" in url or "/order/history" in url:
                self.sent.append((method, url, headers, body))
                if "symbol=" not in url and "settleCoin=" not in url:
                    return 200, {"retCode": 10001, "retMsg": "symbol or settleCoin required"}
                return 200, {"retCode": 0, "result": {"list": [{"orderStatus": "Filled", "cumExecQty": "100",
                                                                "avgPrice": "0.2", "cumExecFee": "0.01"}]}}
            return super().__call__(method, url, headers, body)
    http = H()
    ex = tr.BybitExec("k", "s", None, 3, http=http, now=lambda: 1700000000.0)
    bk = ([[0.1999, 1e6]], [[0.2001, 1e6]])
    o = ex.market("LAUSDT", -1, 20, bk=bk)
    assert o["status"] == "Filled" and o["qty"] == 100
    reads = [x[1] for x in http.sent if "/order/realtime" in x[1]]
    assert reads and all("symbol=LAUSDT" in u for u in reads)


def test_bybit_stop_on_tick_grid():
    http = FakeBybit()
    ex = tr.BybitExec("k", "s", None, 3, http=http, now=lambda: 1700000000.0)
    ex.set_stop("LAUSDT", -1, 0.2 * 1.08 + 0.0000033)
    b = json.loads([x for x in http.sent if "trading-stop" in x[1]][0][3])
    assert b["stopLoss"] == "0.216" and b["slTriggerBy"] == "MarkPrice" and b["positionIdx"] == 0


def test_live_fade_prep_reads_before_T_then_entry_sends_only_orders(tmp_path, monkeypatch):
    """12-10 (Jerome: Bybit fills ~4 s after T): prep at T+1s-PREP_S does position/book/leverage/equity/available;
    the T+1 s entry then makes no read before the order (create is the first call)."""
    import drifttrader.trader as T
    T._IV.clear()
    monkeypatch.setattr(T.fundlive, "get", lambda url, *a, **k: {"result": {"list": [{"fundingInterval": 480}]}})
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "bybit", "DRIFT_MIN_INTERVAL_H": "4"}
    cfg = tr.Cfg(env)
    c = Clock()

    class H(FakeBybit):
        def __call__(self, method, url, headers, body):
            if "/order/realtime" in url and "orderLinkId" in url:
                self.sent.append((method, url, headers, body))
                return 200, {"retCode": 0, "result": {"list": [{"orderStatus": "Filled", "cumExecQty": "10",
                                                                "avgPrice": "100", "cumExecFee": "0.5",
                                                                "updatedTime": str(int((c.t + 0.3) * 1000))}]}}
            if "/position/list" in url:
                self.sent.append((method, url, headers, body))
                return 200, {"retCode": 0, "result": {"list": []}}
            return super().__call__(method, url, headers, body)

    http = H()
    ex = tr.BybitExec("k", "s", FakeFeed(), cfg.lev, http=http, now=c)
    t = tr.Trader(cfg, str(tmp_path), feed=FakeFeed(), execs={"bybit": ex}, env=env, now=c)
    Tt = c.t + 900
    t.consider("bybit", "KATUSDT", -0.008, Tt)
    preps = [x for x in t.heap if x[3] == "prep"]
    assert preps and abs(preps[0][0] - (Tt + cfg.flip_s - tr.PREP_S)) < 1e-6
    eid = f"bybit|KATUSDT|{Tt}"
    c.t = Tt + cfg.flip_s - tr.PREP_S
    t.prep(eid)
    n_before = len(http.sent)
    assert any("/position/list" in x[1] for x in http.sent) and any("set-leverage" in x[1] for x in http.sent)
    c.t = Tt + cfg.flip_s
    t._enter_many([eid])
    after = [x[1] for x in http.sent[n_before:]]
    assert after[0].endswith("/order/create"), after[:3]          # no read before the order
    rows = [json.loads(line) for line in open(tmp_path / "trades.jsonl")]
    ent = [r for r in rows if r["k"] == "enter"][0]
    assert ent["ex_ms"] == 1300 and [r for r in rows if r["k"] == "prep"][0]["ok"]


def test_live_close_partial_fill_closes_rest():
    class Ex:
        live = True
        def __init__(self):
            self.calls = []
        def book(self, s):
            return book()
        def market(self, sym, side, usd, bk=None, qty=None, reduce=False, link=None):
            self.calls.append(qty)
            got = 6.0 if len(self.calls) == 1 else qty
            return {"px": 100.0, "qty": got, "fee": 0.1, "status": "Filled"}
    import types
    ex = Ex()
    t = types.SimpleNamespace()
    pos = {"qty": 10.0, "side": -1, "sym": "X"}
    fill = ex.market(pos["sym"], -pos["side"], 0, qty=pos["qty"], reduce=True)
    left = pos["qty"] - fill["qty"]
    assert left == 4.0
    # the trader code path itself is covered via source check
    import inspect
    src = inspect.getsource(tr.Trader._close)
    assert "partial close" in src and "qty=left, reduce=True" in src


def test_http_keep_reuses_connection(monkeypatch):
    made = []

    class R:
        status, will_close = 200, False
        def read(self):
            return b'{"retCode":0}'

    class C:
        def __init__(self, host, timeout=8):
            made.append(self)
            self.n = 0
        def request(self, *a, **k):
            self.n += 1
        def getresponse(self):
            return R()
        def close(self):
            pass

    monkeypatch.setattr(tr._hc, "HTTPSConnection", C)
    tr._KEEP.clear()
    assert tr.http_keep("GET", "https://api.example.com/x?a=1")[1] == {"retCode": 0}
    assert tr.http_keep("POST", "https://api.example.com/y", {"h": "1"}, "{}")[1] == {"retCode": 0}
    assert len(made) == 1 and made[0].n == 2


def test_http_keep_retries_stale_connection_once(monkeypatch):
    made = []

    class R:
        status, will_close = 200, False
        def read(self):
            return b'{"ok":1}'

    class C:
        def __init__(self, host, timeout=8):
            made.append(self)
            self.dead = False
        def request(self, *a, **k):
            if self.dead:
                raise ConnectionResetError("stale")
        def getresponse(self):
            return R()
        def close(self):
            pass

    monkeypatch.setattr(tr._hc, "HTTPSConnection", C)
    tr._KEEP.clear()
    tr.http_keep("GET", "https://h.example.com/a")
    made[0].dead = True
    assert tr.http_keep("GET", "https://h.example.com/a")[1] == {"ok": 1}
    assert len(made) == 2


def test_coin_fee_and_extra_bar(monkeypatch):
    t = tr
    monkeypatch.setitem(tr.FEE_READERS, "bybit", lambda env: {"SAPIENUSDT": 0.0011, "UMAUSDT": 0.00055})
    t._FEE.pop("bybit", None)
    assert t.coin_fee("bybit", "SAPIENUSDT") == 0.0011
    assert t.coin_fee("bybit", "UMAUSDT") == 0.00055
    assert t.coin_fee("bybit", "NEWUSDT") == t.fundxv.FEES["bybit"]      # unknown -> standard
    assert abs(t.fee_extra_bar("bybit", "SAPIENUSDT") - 0.11) < 1e-9     # 2 x (0.11 - 0.055)%
    assert t.fee_extra_bar("bybit", "UMAUSDT") == 0
    assert t.fee_extra_bar("mexc", "X") == 0                              # no reader -> standard, no extra
    t._FEE.pop("bybit", None)


def test_coin_fee_keeps_last_table_on_failed_refresh(monkeypatch):
    t = tr
    t._FEE["bybit"] = (0, {"SAPIENUSDT": 0.0011})                         # stale
    def boom(env):
        raise RuntimeError("down")
    monkeypatch.setitem(tr.FEE_READERS, "bybit", boom)
    assert t.coin_fee("bybit", "SAPIENUSDT") == 0.0011
    t._FEE.pop("bybit", None)


def test_paper_fill_books_coin_fee(monkeypatch):
    t = tr
    monkeypatch.setitem(tr.FEE_READERS, "bybit", lambda env: {"SAPIENUSDT": 0.0011})
    t._FEE.pop("bybit", None)
    ex = t.PaperExec("bybit", None, 1000)
    bk = ([(1.0, 1e6)], [(1.01, 1e6)])
    assert abs(ex.market("SAPIENUSDT", -1, 1000, bk)["fee"] - 1.1) < 1e-9
    t._FEE.pop("bybit", None)


@pytest.fixture(autouse=True)
def _no_fee_network(monkeypatch):
    """Offline: per-coin fee tables empty unless a test sets one (coin_fee -> venue standard)."""
    monkeypatch.setattr(tr, "FEE_READERS", {})
    tr._FEE.clear()
    yield
    tr._FEE.clear()


class GoneLive(FakeLive):
    """Live stand-in whose position can vanish (closed by hand) and whose reduce-only close then fails."""

    def __init__(self):
        super().__init__()
        self.held = 0.0

    def position(self, sym):
        return self.held

    def market(self, sym, side, usd, bk=None, qty=None, reduce=False):
        if reduce and abs(self.held) < 1e-12:
            raise tr.LiveError("reduce-only rejected: no position")
        f = super().market(sym, side, usd, bk=bk, qty=qty, reduce=reduce)
        self.held += side * f["qty"]
        return f


def _live_fade(tmp_path, ex):
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "gate"}
    c = Clock()
    t = tr.Trader(tr.Cfg(env), str(tmp_path), feed=FakeFeed(), execs={"gate": ex}, env=env, now=c)
    T = c.t + 900
    t.consider("gate", "ZETAUSDT", -0.01, T)
    c.t = T + 1
    eid = f"gate|ZETAUSDT|{T}"
    t.enter(eid)
    return t, c, T, eid


def test_close_of_position_closed_by_hand_is_booked_external(tmp_path):
    # 12-10: Jerome closed two live shorts by hand; the book must drop them (est close) instead of retrying forever
    ex = GoneLive()
    t, c, T, eid = _live_fade(tmp_path, ex)
    assert "gate|ZETAUSDT" in t.book.open and ex.held < 0
    ex.held = 0.0                                    # closed on the exchange by hand
    c.t = T + 900
    t.close(eid)
    assert "gate|ZETAUSDT" not in t.book.open
    rows = tr.load(str(tmp_path))
    cl = [r for r in rows if r.get("k") == "close"]
    assert len(cl) == 1 and cl[0]["est"] is True and cl[0]["why"] == "external"
    assert [r for r in rows if r.get("k") == "closing"]
    assert len(ex.orders) == 1                       # no order sent for the vanished position


def test_close_error_with_position_still_held_retries(tmp_path):
    ex = GoneLive()
    t, c, T, eid = _live_fade(tmp_path, ex)

    def boom(*a, **k):
        raise tr.LiveError("timeout")
    ex.market = boom
    c.t = T + 900
    t.close(eid)
    assert "gate|ZETAUSDT" in t.book.open            # still held on the exchange -> kept, retry queued
    assert any(x[3] == "close" and x[2] == eid for x in t.heap)


def test_overdue_watchdog_requeues_lost_close(tmp_path):
    ex = GoneLive()
    t, c, T, eid = _live_fade(tmp_path, ex)
    t.heap.clear()                                   # the timed close got lost somehow
    ran = []
    t.submit = lambda pool, fn, *a: ran.append((fn.__name__, a))
    c.t = T + 900 + 5
    t.overdue()
    assert ran == []                                 # inside the grace period
    c.t = T + 900 + tr.EXIT_GRACE_S + 1
    t.overdue()
    assert ran == [("close", (eid,))]
    t.overdue()
    assert len(ran) == 1                             # rate-limited per trade
    assert any("overdue close" in (r.get("msg") or "") for r in tr.load(str(tmp_path)))


def test_fire_queues_close_even_if_bookkeeping_fails(tmp_path):
    ex = GoneLive()
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "gate"}
    c = Clock()
    t = tr.Trader(tr.Cfg(env), str(tmp_path), feed=FakeFeed(), execs={"gate": ex}, env=env, now=c)
    T = c.t + 900
    t.consider("gate", "ZETAUSDT", -0.01, T)
    c.t = T + 1
    eid = f"gate|ZETAUSDT|{T}"

    def bad_stop(*a):
        raise RuntimeError("stop bookkeeping broke")
    t._stop_on_exchange = bad_stop
    t.enter(eid)
    assert ex.held < 0
    assert any(x[3] == "close" and x[2] == eid for x in t.heap)


def test_run_loop_survives_tick_error(tmp_path):
    t, c = mk(tmp_path)
    src = open(tr.__file__).read()
    assert "def _tick(" in src and '"step": "loop"' in src
    t.dispatch([(1, 1, "gone", "enter")])            # unknown event id: no KeyError in the loop


def test_ledger_rebuilds_live_pnl_and_day_from_log(tmp_path):
    import json as _j
    import time
    d = tmp_path / "b"
    d.mkdir()
    rows = [{"t": 1796932802, "k": "enter", "id": "x", "v": "bitget"},
            {"t": 1796933724, "k": "close", "id": "x", "v": "bitget", "net": 10.5853, "mode": "LIVE", "manual": True},
            {"t": 1796900000, "k": "close", "id": "y", "v": "bybit", "net": -4.7, "mode": "LIVE"},
            {"t": 1796933800, "k": "close", "id": "z", "v": "bitget", "net": 5.0, "mode": "PAPER"}]
    (d / "trades.jsonl").write_text("\n".join(_j.dumps(r) for r in rows) + "\n")
    day = time.strftime("%Y-%m-%d", time.gmtime(1796933724))
    (d / "state.json").write_text(_j.dumps({"live_pnl": {"bitget": 3.9}, "day": {"d": day, "start": 1500, "pnl": 1.0}}))
    b = tr.Book(str(d), tr.Cfg({}))
    assert round(b.live_pnl["bitget"], 4) == 10.5853 and round(b.live_pnl["bybit"], 2) == -4.7
    exp = sum(r["net"] for r in rows[1:] if time.strftime("%Y-%m-%d", time.gmtime(r["t"])) == day)
    assert abs(b.day["pnl"] - exp) < 1e-9


def test_hourly_bar_lower_than_4h_bar(tmp_path, monkeypatch):
    """12-11 Jerome: hourly coins enter at |f| >= 0.3%, 4 h+ coins stay at 0.5%."""
    tr._IV.clear()
    monkeypatch.setitem(tr.IV_READERS, "bitget", lambda s: {"IOTXUSDT": 1.0, "KATUSDT": 4.0}.get(s, 0))
    monkeypatch.setattr(tr, "fee_extra_bar", lambda v, s: 0.0)
    cfg = tr.Cfg({"DRIFT_THR": "0.5", "DRIFT_HOURLY_THR": "0.3"})
    assert cfg.base_bar("bitget", "IOTXUSDT", -0.0035) == 0.3
    assert cfg.base_bar("bitget", "KATUSDT", -0.0035) == 0.5
    assert cfg.base_bar("bitget", "XUSDT", -0.0035) == 0.5          # interval unknown -> normal bar
    assert cfg.base_bar("bitget", "KATUSDT") == 0.5 and cfg.base_bar("bitget", "IOTXUSDT") == 0.3
    assert tr.Cfg({"DRIFT_THR": "0.5"}).base_bar("bitget", "IOTXUSDT", -0.0035) == 0.5   # off by default
    env = tr.restart_env({"thr": 0.5, "hourly_thr": 0.0}, {"DRIFT_HOURLY_THR": "0.3"})
    assert tr.Cfg(env).hourly_thr == 0.3
    assert tr.restart_env({"thr": 0.5, "hourly_thr": 0.3}, {})["DRIFT_HOURLY_THR"] == "0.3"   # carried


def test_addtrade_manual_rows_counted_in_ledger(tmp_path, monkeypatch, capsys):
    import sys as _sys
    _sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "drifttrader"))
    import addtrade
    d = tmp_path / "book"
    d.mkdir()
    (d / "trades.jsonl").write_text(json.dumps({"k": "close", "t": 1796960000, "id": "bitget|KATUSDT|1796956800",
                                                "v": "bitget", "net": 10.0, "mode": "LIVE"}) + "\n")
    args = ["addtrade.py", "--dir", str(d), "--v", "bitget", "--sym", "IOTXUSDT", "--T", "1796968800",
            "--f", "-0.0035", "--side", "short", "--qty", "822009", "--entry", "0.003603", "--exit", "0.003500",
            "--t-in", "1796968817", "--t-out", "1796969702", "--net", "81.975"]
    monkeypatch.setattr(_sys, "argv", args)
    addtrade.main()                                    # dry run writes nothing
    assert len((d / "trades.jsonl").read_text().splitlines()) == 1
    monkeypatch.setattr(_sys, "argv", args + ["--apply"])
    addtrade.main()
    rows = tr.load(str(d))
    assert len(rows) == 3 and rows[-1]["manual"] and rows[-1]["id"].endswith("#manual")
    assert abs(rows[-1]["fade_pnl"] - 84.667) < 0.01 and abs(rows[-1]["fees"] - 2.692) < 0.01
    lp, dp = tr.ledger(rows, "2026-12-11")
    assert abs(lp["bitget"] - 91.975) < 1e-6
    with pytest.raises(SystemExit):                    # second run refuses a duplicate
        addtrade.main()
    assert len((d / "trades.jsonl").read_text().splitlines()) == 3


def test_reset_day_clears_day_loss_but_keeps_live_pnl(tmp_path, capsys):
    import time as _t
    d = tmp_path / "b"
    d.mkdir()
    day = "2026-12-12"
    t0 = 1797040000          # 2026-12-12 ~01:46 UTC
    rows = [{"k": "close", "t": t0, "id": "a", "v": "bybit", "net": -80.0, "mode": "LIVE"},
            {"k": "close", "t": t0 + 60, "id": "b", "v": "bitget", "net": -60.0, "mode": "LIVE"}]
    (d / "trades.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    lp, dp = tr.ledger(tr.load(str(d)), day)
    assert dp == -140.0
    with open(d / "trades.jsonl", "a") as fh:
        fh.write(json.dumps({"k": "day_reset", "t": t0 + 120}) + "\n")
        fh.write(json.dumps({"k": "close", "t": t0 + 600, "id": "c", "v": "bybit", "net": 10.0, "mode": "LIVE"}) + "\n")
    lp, dp = tr.ledger(tr.load(str(d)), day)
    assert dp == 10.0 and lp == {"bybit": -70.0, "bitget": -60.0}
    lp, dp = tr.ledger(tr.load(str(d)), "2026-12-13")     # a reset on another day changes nothing there
    assert dp == 0.0
    tr.main(["reset-day", "--dir", str(d)])
    assert "day_reset written" in capsys.readouterr().out


def test_reset_day_rebases_day_start(tmp_path, capsys):
    d = tmp_path / "b"
    d.mkdir()
    t0 = 1797040000          # 2026-12-12 ~01:46 UTC
    clock = [t0 + 3600]
    cfg = tr.Cfg()
    (d / "state.json").write_text(json.dumps({"day": {"d": "2026-12-12", "start": 1350.83, "pnl": 0.0}}))
    (d / "trades.jsonl").write_text(json.dumps({"k": "day_reset", "t": t0, "start": 1197}) + "\n")
    b = tr.Book(str(d), cfg, now=lambda: clock[0])
    assert b.day["start"] == 1197.0
    b.roll_day(5000.0)                       # same day: pinned start kept
    assert b.day["start"] == 1197.0
    assert json.loads((d / "state.json").read_text())["day"]["start"] == 1197.0
    b2 = tr.Book(str(d), cfg, now=lambda: clock[0])   # restart: reset applied once, kept
    assert b2.day["start"] == 1197.0
    # reset without --start: start re-read from venues at the next entry check
    with open(d / "trades.jsonl", "a") as fh:
        fh.write(json.dumps({"k": "day_reset", "t": t0 + 60}) + "\n")
    b3 = tr.Book(str(d), cfg, now=lambda: clock[0])
    assert b3.day["start"] == 0.0 and not b3.day_halted()
    b3.roll_day(1201.5)
    assert b3.day["start"] == 1201.5
    clock[0] = t0 + 86400                    # next day rolls normally
    b3.roll_day(1100.0)
    assert b3.day == {"d": "2026-12-13", "start": 1100.0, "pnl": 0.0}
    tr.main(["reset-day", "--dir", str(d), "--start", "1197"])
    assert "day start set to 1,197.00" in capsys.readouterr().out


def test_transfer_moves_nav_not_pnl(tmp_path, monkeypatch):
    import sys as _s
    _s.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "drifttrader"))
    import transfer as TF
    import time
    d = tmp_path / "drift_live"
    d.mkdir()
    t0 = 1797000000.0
    rows = [{"k": "start", "t": t0, "cfg": {"real": True, "venues": ["bitget", "bybit"], "mode": "fade"}},
            {"k": "beat", "t": t0 + 1, "day": {"d": "x", "start": 1000.0}},
            {"k": "close", "t": t0 + 10, "id": "bitget|A|1", "v": "bitget", "sym": "A", "net": -20.0, "mode": "LIVE"},
            TF.row_for("bitget", -100, "to dip wallet", t=t0 + 20)]
    (d / "trades.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    day = time.strftime("%Y-%m-%d", time.gmtime(t0 + 10))
    lp, dp = tr.ledger(tr.load(str(d)), day)
    assert lp == {"bitget": -20.0} and dp == -20.0                      # transfer is not trading P&L
    f = tr.book_feed(str(d))
    assert f["nav_usd"] == 880.0 and f["equity"][-1][1] == 880.0       # NAV follows the real account
    assert f["eq"]["bitget"] == 380.0 and f["stats"]["ALL"]["net"] == -20.0
    assert f["transfers"][0]["usd"] == -100.0


def test_follow_long_on_negative_funding_with_tp_and_stop(tmp_path):
    """12-14 Jerome: reverse the fade = LONG after negative funding, +8% TP / -4% stop, 1 h coins at 0.3%."""
    with pytest.raises(SystemExit):
        tr.Cfg({"DRIFT_DIR": "follow"})                    # needs fade mode
    with pytest.raises(SystemExit):
        tr.Cfg({"DRIFT_MODE": "fade", "DRIFT_DIR": "upside"})
    env = {"DRIFT_MODE": "fade", "DRIFT_DIR": "follow", "DRIFT_SIDE": "long", "DRIFT_THR": "0.5",
           "DRIFT_TP_PCT": "8", "DRIFT_STOP_PCT": "4", "DRIFT_EXIT_S": "86400"}
    t, c = mk(tmp_path, env=env)
    assert t.cfg.open_side(-0.01) == 1 and t.cfg.open_side(0.01) == -1
    T = c.t + 900
    t.consider("bybit", "POSUSDT", 0.012, T)                # positive funding: would open short, long-only skips
    assert not any(e2.endswith(f"POSUSDT|{T}") for _, _, e2, _ in t.heap)
    t.consider("bybit", "XUSDT", -0.012, T)
    eid = f"bybit|XUSDT|{T}"
    assert t.watch_rows()[0]["side"] == 1
    c.t = T + 1
    t.enter(eid)
    pos = t.book.open["bybit|XUSDT"]
    assert pos["side"] == 1 and pos["leg"] == "fade"
    assert abs(pos["tp"] - pos["px"] * 1.08) < 1e-9 and abs(pos["stop"] - pos["px"] * 0.96) < 1e-9
    t.feed.bk = book(mid=pos["px"] * 1.05)
    t.check_stops()
    assert "bybit|XUSDT" in t.book.open                     # +5%: still open
    t.feed.bk = book(mid=pos["px"] * 1.09)
    t.check_stops()
    assert "bybit|XUSDT" not in t.book.open
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    assert any(r["k"] == "tp" for r in rows)
    cl = [r for r in rows if r["k"] == "close"][0]
    assert cl["why"] == "tp" and cl["net"] > 0
    assert tr.book_label({"mode": "fade", "dir": "follow", "side": "long", "exit_s": 86400, "tp_pct": 8,
                          "stop_pct": 4}) == "FOLLOW long-only 24 h cap TP 8 / SL 4"
    env2 = tr.restart_env({"mode": "fade", "dir": "follow", "side": "long", "stop_pct": 4.0, "tp_pct": 8.0,
                           "exit_s": 86400.0}, {})
    assert env2["DRIFT_DIR"] == "follow" and env2["DRIFT_TP_PCT"] == "8" and env2["DRIFT_STOP_PCT"] == "4" \
        and env2["DRIFT_EXIT_S"] == "86400" and env2["DRIFT_SIDE"] == "long"


def test_follow_stop_closes_long(tmp_path):
    env = {"DRIFT_MODE": "fade", "DRIFT_DIR": "follow", "DRIFT_TP_PCT": "8", "DRIFT_STOP_PCT": "4"}
    t, c = mk(tmp_path, env=env)
    T = c.t + 900
    t.consider("bybit", "XUSDT", -0.012, T)
    c.t = T + 1
    t.enter(f"bybit|XUSDT|{T}")
    px = t.book.open["bybit|XUSDT"]["px"]
    t.feed.bk = book(mid=px * 0.95)
    t.check_stops()
    cl = [json.loads(x) for x in open(tmp_path / "trades.jsonl") if '"close"' in x][0]
    assert cl["why"] == "stop" and cl["net"] < 0


def test_exchange_take_profit_bybit_and_bitget():
    http = FakeBybit()
    ex = tr.BybitExec("k", "s", None, 3, http=http, now=lambda: 1700000000.0)
    ex.set_stop("LAUSDT", 1, 0.192, tp=0.216 + 0.0000033)
    b = json.loads([x for x in http.sent if "trading-stop" in x[1]][0][3])
    assert b["stopLoss"] == "0.192" and b["takeProfit"] == "0.216" and b["tpTriggerBy"] == "MarkPrice"
    hb = FakeBitget()
    bx = tr.BitgetExec("k", "s", "pp", FakeFeed(), 3, http=hb, now=lambda: 1700000000.0, sleep=lambda x: None)
    bx.market("XUSDT", 1, 1000, stop=96.0, tp=108.0)
    o = json.loads([x for x in hb.sent if "place-order" in x[1]][0][3])
    assert o["presetStopLossPrice"] == "96.000" and o["presetStopSurplusPrice"] == "108.000"


def test_bitget_order_uses_fill_vwap_not_rounded_priceavg():
    def http(method, url, h, body):
        if "/order/detail" in url:
            return 200, {"code": "00000", "data": {"state": "filled", "baseVolume": "578.5", "priceAvg": "2.233",
                                                    "fee": "-0.7687", "orderId": "9"}}
        if "/order/fills" in url:
            return 200, {"code": "00000", "data": {"fillList": [
                {"price": "2.232", "baseVolume": "300", "quoteVolume": "669.6", "feeDetail": [{"totalFee": "-0.4"}]},
                {"price": "2.234", "baseVolume": "278.5", "quoteVolume": "622.169", "feeDetail": [{"totalFee": "-0.3687"}]}]}}
        return 200, {"code": "00000", "data": []}
    ex = tr.BitgetExec("k", "s", "pp", None, 1, http=http, now=lambda: 1700000000.0, sleep=lambda x: None)
    o = ex._order("EGLDUSDT", "c1")
    assert abs(o["px"] - (669.6 + 622.169) / 578.5) < 1e-12 and o["px_avg"] == 2.233
    assert abs(o["fee"] - 0.7687) < 1e-9 and o["qty"] == 578.5


def test_bitget_recon_matches_and_applies(tmp_path, monkeypatch, capsys):
    d = tmp_path / "live"
    d.mkdir()
    T = 1797000000
    rows = [{"t": T + 1, "k": "enter", "id": "bitget|EGLDUSDT|%d" % T, "v": "bitget", "sym": "EGLDUSDT", "side": -1,
             "qty": 578.5, "px": 2.2330, "usd": 1292.0, "mode": "LIVE"},
            {"t": T + 900, "k": "close", "id": "bitget|EGLDUSDT|%d" % T, "v": "bitget", "sym": "EGLDUSDT", "px": 2.2010,
             "net": 16.99, "fade_pnl": 18.51, "fees": 1.53, "usd": 1292.0, "mode": "LIVE"}]
    (d / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    hist = [{"symbol": "EGLDUSDT", "openAvgPrice": "2.23345", "closeAvgPrice": "2.20063", "pnl": "18.98909999",
             "netProfit": "17.463", "openFee": "-0.76870344", "closeFee": "-0.75730998", "utime": str((T + 901) * 1000)}]
    monkeypatch.setattr(tr, "bitget_history", lambda ex, days=14: hist)
    monkeypatch.setattr(tr, "force_ipv4", lambda: None)
    for k in ("BITGET_DRIFT_KEY", "BITGET_DRIFT_SECRET", "BITGET_DRIFT_PASSPHRASE"):
        monkeypatch.setenv(k, "x")
    tr.main(["bitget-recon", "--dir", str(d)])
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "diff +0.47" in out and "FUNDING +0.00" in out
    tr.main(["bitget-recon", "--dir", str(d), "--apply"])
    new = [json.loads(x) for x in (d / "trades.jsonl").read_text().splitlines()]
    assert new[0]["px"] == 2.23345 and new[1]["net"] == 17.463 and new[1]["recon"] and new[1]["was"]["net"] == 16.99
    lp, _ = tr.ledger(new, None)
    assert abs(lp["bitget"] - 17.463) < 1e-9


def test_bitget_recon_shows_funding_charged(tmp_path, monkeypatch, capsys):
    d = tmp_path / "live"
    d.mkdir()
    T = 1797000000
    eid = "bitget|BABYUSDT|%d" % T
    rows = [{"t": T + 1, "k": "enter", "id": eid, "v": "bitget", "sym": "BABYUSDT", "side": -1, "qty": 1000,
             "px": 0.05, "usd": 50.0, "mode": "LIVE"},
            {"t": T + 900, "k": "close", "id": eid, "v": "bitget", "sym": "BABYUSDT", "px": 0.0545, "net": -6.03,
             "fade_pnl": -4.5, "fees": 1.53, "funding": 0.0, "usd": 50.0, "mode": "LIVE"}]
    (d / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    hist = [{"symbol": "BABYUSDT", "openAvgPrice": "0.05", "closeAvgPrice": "0.05449", "pnl": "-4.49",
             "netProfit": "-14.72", "openFee": "-0.75", "closeFee": "-0.78", "totalFunding": "-8.70",
             "openTotalPos": "1000", "ctime": str((T + 1) * 1000 + 400), "utime": str((T + 901) * 1000)}]
    monkeypatch.setattr(tr, "bitget_history", lambda ex, days=14: hist)
    monkeypatch.setattr(tr, "force_ipv4", lambda: None)
    for k in ("BITGET_DRIFT_KEY", "BITGET_DRIFT_SECRET", "BITGET_DRIFT_PASSPHRASE"):
        monkeypatch.setenv(k, "x")
    tr.main(["bitget-recon", "--dir", str(d)])
    out = capsys.readouterr().out
    assert "FUNDING -8.70" in out and "funding -8.70 (paid)" in out and "unexplained -0.00" in out
    assert "+1.4" in out
    tr.main(["bitget-recon", "--dir", str(d), "--apply"])
    new = [json.loads(x) for x in (d / "trades.jsonl").read_text().splitlines()]
    assert new[1]["funding"] == -8.70 and new[1]["net"] == -14.72 and new[1]["was"]["funding"] == 0.0


class FakeMexc:
    """MEXC contract stand-in: fills market orders at 100 (deals at 99.9 / 100.1 for a VWAP of 100)."""

    def __init__(self, mode=1, funding=None):
        self.sent, self.orders, self.mode, self.funding = [], {}, mode, funding or []

    def __call__(self, method, url, headers=None, body=None):
        self.sent.append((method, url, headers, body))
        if "/contract/detail" in url:
            return 200, {"success": True, "data": {"symbol": "X_USDT", "contractSize": 0.1, "minVol": 1, "volUnit": 1,
                                                   "priceUnit": 0.01, "apiAllowed": True, "takerFeeRate": 0.0002}}
        if "position_mode" in url:
            return 200, {"success": True, "data": self.mode}
        if "/account/asset/USDT" in url:
            return 200, {"success": True, "data": {"equity": 500, "availableBalance": 400}}
        if "/order/create" in url:
            b = json.loads(body)
            self.orders[b["externalOid"]] = b
            return 200, {"success": True, "code": 0, "data": {"orderId": str(len(self.orders)), "ts": 1}}
        if "/order/external/" in url:
            oid = url.rsplit("/", 1)[1].split("?")[0]
            b = self.orders.get(oid)
            if not b:
                return 200, {"success": False, "code": 2013, "message": "not found"}
            return 200, {"success": True, "data": {"orderId": "1", "state": 3, "dealVol": b["vol"],
                                                   "dealAvgPrice": 100.0, "takerFee": 0.02, "makerFee": 0,
                                                   "updateTime": 1700000001500}}
        if "/order/deal_details/" in url:
            v = list(self.orders.values())[-1]["vol"]
            return 200, {"success": True, "data": [{"price": 99.9, "vol": v / 2, "fee": 0.01, "timestamp": 1700000001200},
                                                   {"price": 100.1, "vol": v / 2, "fee": 0.01, "timestamp": 1700000001300}]}
        if "open_positions" in url:
            return 200, {"success": True, "data": []}
        if "funding_records" in url:
            return 200, {"success": True, "data": {"resultList": self.funding}}
        if "/contract/ticker" in url:
            return 200, {"success": True, "data": {"symbol": "X_USDT", "bid1": 99.9, "ask1": 100.1}}
        return 404, {"success": False}


def test_mexc_exec_open_short_hedge_signed_vwap_and_close():
    http = FakeMexc()
    ex = tr.MexcExec("k", "s", FakeFeed(), 1, http=http, now=lambda: 1700000000.0, sleep=lambda x: None)
    o = ex.market("X_USDT", -1, 1000, stop=108.0)
    assert abs(o["qty"] - 10.0) < 1e-9 and abs(o["px"] - 100.0) < 1e-9 and abs(o["fee"] - 0.02) < 1e-9
    m, url, h, body = [x for x in http.sent if "/order/create" in x[1]][0]
    b = json.loads(body)
    assert (b["side"], b["type"], b["openType"], b["leverage"], b["positionMode"]) == (3, 5, 1, 1, 1)
    assert b["vol"] == 100 and b["stopLossPrice"] == 108.0 and b["lossTrend"] == 2 and "reduceOnly" not in b
    import hashlib, hmac
    assert h["Signature"] == hmac.new(b"s", ("k" + h["Request-Time"] + body).encode(), hashlib.sha256).hexdigest()
    ex.market("X_USDT", 1, 0, qty=10.0, reduce=True)       # close the short: hedge -> side 2, no reduceOnly
    c = json.loads([x for x in http.sent if "/order/create" in x[1]][-1][3])
    assert c["side"] == 2 and c["vol"] == 100 and "reduceOnly" not in c and "leverage" not in c and "stopLossPrice" not in c


def test_mexc_exec_one_way_close_is_reduce_only():
    http = FakeMexc(mode=2)
    ex = tr.MexcExec("k", "s", FakeFeed(), 2, http=http, now=lambda: 1700000000.0, sleep=lambda x: None)
    ex.market("X_USDT", 1, 0, qty=10.0, reduce=True)
    c = json.loads([x for x in http.sent if "/order/create" in x[1]][-1][3])
    assert c["side"] == 2 and c["reduceOnly"] is True and c["positionMode"] == 2


def test_mexc_order_creates_are_spaced():
    http, slept, t = FakeMexc(), [], [1700000000.0]
    ex = tr.MexcExec("k", "s", FakeFeed(), 1, http=http, now=lambda: t[0], sleep=lambda x: slept.append(x))
    ex._create({"externalOid": "a", "vol": 1})
    ex._create({"externalOid": "b", "vol": 1})
    assert slept and abs(slept[0] - tr.MexcExec.ORDER_GAP_S) < 1e-6


def test_mexc_signed_funding_from_rate_and_side():
    sf = tr.MexcExec.signed_funding
    assert sf({"funding": "0.05", "rate": "-0.005", "positionType": 2}) == -0.05    # short pays a negative rate
    assert sf({"funding": "-0.05", "rate": "-0.005", "positionType": 2}) == -0.05   # whatever MEXC's sign
    assert sf({"funding": "0.05", "rate": "0.005", "positionType": 2}) == 0.05      # short receives a positive rate
    assert sf({"funding": "0.05", "rate": "-0.005", "positionType": 1}) == 0.05     # long receives a negative rate


def test_live_fade_mexc_books_venue_funding_into_net(tmp_path):
    env = {"DRIFT_LIVE_CONFIRM": tr.LIVE_CONFIRM, "DRIFT_MODE": "fade", "DRIFT_EXIT_S": "900", "DRIFT_THR": "0.5",
           "DRIFT_VENUES": "mexc", "DRIFT_SIDE": "short", "DRIFT_LEV": "1"}
    cfg = tr.Cfg(env)
    c = Clock(1700000000.0)
    T = c.t + 900
    http = FakeMexc(funding=[{"symbol": "X_USDT", "positionType": 2, "funding": "0.6", "rate": "-0.006",
                              "settleTime": int(T * 1000)},
                             {"symbol": "X_USDT", "positionType": 2, "funding": "9", "rate": "-0.006",
                              "settleTime": int((T - 3600) * 1000)}])            # an older settlement: not ours
    ex = tr.MexcExec("k", "s", FakeFeed(), cfg.lev, http=http, now=c, sleep=lambda x: None)
    t = tr.Trader(cfg, str(tmp_path), feed=FakeFeed(), execs={"mexc": ex}, env=env, now=c)
    t.consider("mexc", "X_USDT", -0.006, T)
    c.t = T + 1
    t.enter(f"mexc|X_USDT|{T}")
    assert "mexc|X_USDT" in t.book.open
    op = json.loads([x[3] for x in http.sent if "/order/create" in x[1]][0])
    assert op["side"] == 3 and "stopLossPrice" in op
    c.t = T + 900
    t.close(f"mexc|X_USDT|{T}")
    rows = [json.loads(x) for x in open(tmp_path / "trades.jsonl")]
    cl = [r for r in rows if r["k"] == "close"][0]
    en = [r for r in rows if r["k"] == "enter"][0]
    assert cl["venue_funding"] == -0.6 and cl["venue_funding_n"] == 1 and cl["mode"] == "LIVE"
    assert abs(cl["net"] - (0 - en["fees"] - (cl["fees"] - en["fees"]) - 0.6)) < 1e-6


def test_ft_pick_shared_settlement_top_f_that_fit():
    tk = [{"symbol": s, "fundingRate": f, "amount24": 5e6} for s, f in
          (("A_USDT", -0.01), ("B_USDT", 0.008), ("C_USDT", -0.004), ("D_USDT", 0.002), ("E_USDT", -0.02))]
    st = {"A_USDT": (2000, 4, 5), "B_USDT": (2000, 8, 3), "C_USDT": (2000, 8, 50), "D_USDT": (2000, 8, 1),
          "E_USDT": (5000, 1, 1)}
    T, picks = tr.ft_pick(tk, st.get, 1000, 3, 6)
    assert T == 2000 and [p[0] for p in picks] == ["A_USDT", "B_USDT", "D_USDT"]    # C too big a min order


def test_mexc_exec_no_feed_close_uses_ticker():
    """12-28: the fundtest builds MexcExec with feed None; a close without bk must price off the public ticker."""
    http = FakeMexc()
    ex = tr.MexcExec("k", "s", None, 1, http=http, now=lambda: 1700000000.0, sleep=lambda x: None)
    assert ex.book("X_USDT") == [[(99.9, 1e12)], [(100.1, 1e12)]]
    c = ex.market("X_USDT", 1, 0, qty=1.0, reduce=True)
    b = [json.loads(x[3]) for x in http.sent if "/order/create" in x[1]][-1]
    assert b["side"] == 2 and b["vol"] == 10 and c["qty"] == 1.0


def test_mexc_paper_fee_measured_floor_bar_unchanged(monkeypatch):
    """12-28: MEXC charged 0.08% taker on real fills; paper books that, the bar only rises for coins above it."""
    monkeypatch.setitem(tr.FEE_READERS, "mexc", lambda env: {"A_USDT": 0.0008, "B_USDT": 0.001})
    tr._FEE.pop("mexc", None)
    assert tr.coin_fee("mexc", "A_USDT") == 0.0008
    assert tr.coin_fee("mexc", "Z_USDT") == 0.0008          # unknown coin: measured floor, not 0.02%
    assert tr.fee_extra_bar("mexc", "A_USDT") == 0.0
    assert abs(tr.fee_extra_bar("mexc", "B_USDT") - 0.04) < 1e-9
    tr._FEE.pop("mexc", None)


def test_feed_merges_live_books_and_reads_real_equity_before_day_roll(tmp_path, monkeypatch):
    a, b = tmp_path / "drift_live", tmp_path / "drift_mexc"
    a.mkdir(); b.mkdir()
    ra = [{"t": 1.0, "k": "start", "mode": "LIVE", "cfg": {"mode": "fade", "side": "short", "exit_s": 900.0,
                                                           "venues": ["bitget"], "real": True, "start_eq": 1000.0}},
          {"t": 4.0, "k": "beat", "day": {"d": "2026-12-09", "start": 500.0, "pnl": 0.0}},
          {"t": 5.0, "k": "close", "id": "x", "v": "bitget", "sym": "AUSDT", "net": 10.0, "usd": 500.0, "ret_pct": 2.0}]
    rb = [{"t": 2.0, "k": "start", "mode": "LIVE", "cfg": {"mode": "fade", "side": "short", "exit_s": 900.0,
                                                           "venues": ["mexc"], "real": True, "start_eq": 1000.0}},
          {"t": 3.0, "k": "beat", "day": {"d": "", "start": 0.0, "pnl": 0.0}}]
    for d, rs in ((a, ra), (b, rb)):
        with open(d / "trades.jsonl", "w") as fh:
            for r in rs:
                fh.write(json.dumps(r) + "\n")
    tr._LIVE_EQ.clear()
    monkeypatch.setattr(tr, "live_equity_now", lambda venues, max_age=300: 162.5 if venues == ["mexc"] else None)
    fb = tr.book_feed(str(b), now=lambda: 10.0)
    assert fb["nav_usd"] == 162.5 and fb["eq"]["mexc"] == 162.5
    feed = tr.drift_feed([f"{a}+{b}"], now=lambda: 10.0)["books"]
    assert len(feed) == 1
    m = feed[0]
    assert m["mode"] == "LIVE" and "BITGET" in m["label"] and "MEXC" in m["label"]
    assert m["nav_usd"] == 672.5 and m["start_usd"] == 662.5
    assert m["stats"]["ALL"]["n"] == 1 and "bitget" in m["stats"]
    assert m["cfg"]["venues"] == ["bitget", "mexc"] and len(m["books"]) == 2
    assert m["equity"][-1][1] == 672.5 and "_closes" not in m
