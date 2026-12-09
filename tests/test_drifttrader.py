"""Offline tests for drifttrader/trader.py (funding-settlement drift trader, DRY by default)."""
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
    n, why = tr.size_trade(cfg, 1000, 300, bk, 1)                      # needs $667 margin at 3x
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
