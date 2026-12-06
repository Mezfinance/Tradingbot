"""Offline checks for research/annrun2/fetch_ann2.py (no network: get / _xget are faked)."""
import importlib.util, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
P = os.path.join(HERE, "..", "research", "annrun2", "fetch_ann2.py")


def load():
    spec = importlib.util.spec_from_file_location("fetch_ann2", P)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_kind2():
    m = load()
    assert m.kind2("bitget", "Bitget Will List Foo (FOO) in the Innovation Zone") == "spot"
    assert m.kind2("mexc", "MEXC Futures Will Launch FOOUSDT Perpetual Contract") == "perp"
    assert m.kind2("kucoin", "KuCoin Margin Adds FOO") == "other"
    assert m.kind2("gate", "Gate Will Delist FOO") == "other"
    assert m.kind2("kraken", "Trading for LayerZero (ZRO) starts now") == "spot"
    assert m.kind2("robinhood", "$FOO is now available on Robinhood #CryptoListing") == "spot"
    assert m.kind2("hyperliquid", "$FOO perps are now live") == "perp"
    assert m.kind2("hyperliquid", "gm") == "other"


def test_html_next_data(monkeypatch):
    m = load()
    items = [{"id": i, "title": f"Gate Will List Coin{i} (CN{i})", "release_timestamp": 1760000000 - i * 86400}
             for i in range(5)]
    html = '<html><script id="__NEXT_DATA__" type="application/json">' + json.dumps(
        {"props": {"pageProps": {"list": items, "nav": [{"x": 1}]}}}) + "</script></html>"
    pages = {1: html, 2: html.replace("Coin", "Old").replace('"id": ', '"id": 10')}
    monkeypatch.setattr(m, "get_html", lambda url, tries=3: pages.get(int(url.split("page=")[1]), ""))
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    rows = m.gate(0, False)
    assert len(rows) == 10 and rows[0]["ts"] == 1760000000 and rows[0]["time_key"] == "release_timestamp"


def test_html_next_f(monkeypatch):
    m = load()
    arr = json.dumps([{"title": "MEXC Will List Foo (FOO)", "publishTime": "2025-05-01T10:00:00Z", "id": 1},
                      {"title": "MEXC Will List Bar (BAR)", "publishTime": "2025-04-30T10:00:00Z", "id": 2},
                      {"title": "MEXC Will List Baz (BAZ)", "publishTime": "2025-04-29T10:00:00Z", "id": 3}])
    chunk = json.dumps('3:["$","div",null,{"data":' + arr + "}]")[1:-1]
    html = f'<script>self.__next_f.push([1,"{chunk}"])</script>'
    rows, best = m._rows_from_html("mexc", html)
    assert [r["title"][-5:] for r in rows] == ["(FOO)", "(BAR)", "(BAZ)"]
    assert rows[0]["ts"] == 1746093600


def test_bitget_cursor_then_windows(monkeypatch):
    m = load()

    def fake(url, params=None, raw=False, tries=4):
        now = m.time.time()
        if "startTime" not in params:   # cursor walk: 3 pages of 10, newest first
            k = int(params.get("cursor") or 0)
            if k >= 30:
                return {"data": []}
            return {"data": [{"annId": str(k + i + 1), "annTitle": "Bitget Will List Foo (FOO)", "annSubType": "spot",
                              "cTime": str(int((now - 3600 * (k + i + 1)) * 1000))} for i in range(10)]}
        return {"data": [{"annId": "w" + str(params["endTime"]), "annTitle": "Bitget Will Launch FOOUSDT Perpetual",
                          "annSubType": "futures", "cTime": str(params["endTime"] - 1000)}]}
    monkeypatch.setattr(m, "get", fake)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    rows = m.bitget(m.time.time() - 65 * 86400, False)
    assert len(rows) == 30 + 3
    assert m.kind_bitget("futures", "x") == "perp" and m.kind_bitget("copy_trading", "Bitget spot copy trade") == "other"
    assert m.kind_bitget("spot", "Bitget Will List Foo (FOO)") == "spot"


def test_kucoin_desc_time_and_kind():
    m = load()
    assert m.times_in("Trading: 09:00 on December 3, 2026 (UTC)") == ["2026-12-03 09:00"]
    assert m.kind2("kucoin", "Permacast (PWT) Listed on KuCoin") == "spot"
    assert m.kind2("kucoin", "KuCoin Spot to List Tokenized Stocks: GOOGLX, SPYX") == "other"


def test_feed_and_articles():
    m = load()
    xml = ("<rss><channel><item><title><![CDATA[Trading for LayerZero (ZRO) starts now]]></title>"
           "<link>https://blog.kraken.com/a</link><pubDate>Thu, 20 Jun 2024 15:00:00 +0000</pubDate>"
           "<description>Trading starts 2024-06-20 16:00 UTC</description></item></channel></rss>")
    r = m.parse_feed(xml, "kraken")[0]
    assert r["ts"] == 1718895600 and r["raw_times"] == ["2024-06-20 16:00"]
    html = ('<article class="c"><a href="/p/1"><h3>KTA is available for trading</h3></a>'
            '<time datetime="2025-07-01T12:00:00+00:00">Jul 1</time></article>')
    a = m.parse_articles_html(html, "kraken")[0]
    assert a["title"] == "KTA is available for trading" and a["ts"] == 1751371200


def test_main_writes(monkeypatch, tmp_path):
    m = load()
    monkeypatch.setattr(m, "kucoin", lambda since, probe: [
        {"venue": "kucoin", "id": 1, "title": "KuCoin Will List Foo (FOO)", "ts": 1760000000.0}])
    m.main(["--only", "kucoin", "--x-accounts", "", "--out", str(tmp_path)])
    rows = json.load(open(tmp_path / "ann_kucoin.json"))
    assert rows[0]["syms"] == ["FOO"] and rows[0]["kind"] == "spot"


def load_prices2():
    spec = importlib.util.spec_from_file_location("prices2", os.path.join(HERE, "..", "research", "annrun2", "prices2.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_prices2_events_and_kraken(monkeypatch, tmp_path):
    m = load_prices2()
    json.dump([{"venue": "kucoin", "title": "Permacast (PWT) Listed on KuCoin", "ts": 1796266620.0, "kind": "spot",
                "syms": ["PWT"], "raw_times": ["2026-12-03 09:00"]},
               {"venue": "kucoin", "title": "margin", "ts": 1796266000.0, "kind": "other", "syms": ["X"]}],
              open(tmp_path / "ann_kucoin.json", "w"))
    json.dump([{"venue": "kraken", "title": "Trading for Foo (FOO) starts now", "ts": 1796000000.0, "kind": "spot",
                "syms": ["FOO"]}], open(tmp_path / "ann_kraken.json", "w"))
    evs, skipped = m.events_from2(str(tmp_path))
    assert [(e["venue"], e["sym"]) for e in evs] == [("kraken", "FOO"), ("kucoin", "PWT")]
    assert evs[1]["stated_ts"] == 1796288400 and skipped[("kucoin", "other")] == 1

    def fake_get(url, params=None):
        if params["pair"] != "FOOUSD":
            return {"error": ["EQuery:Unknown asset pair"]}
        t0 = 1796000000 + 600
        return {"error": [], "result": {"FOOUSD": [["1.5", "10", t0, "b", "m", ""], ["1.6", "5", t0 + 9, "s", "m", ""]],
                                        "last": "x"}}
    monkeypatch.setattr(m.P, "_get", fake_get)
    lst = m.kraken_first_trade("FOO", 1796000000, 30)
    assert lst["list_ts"] == 1796000600 and lst["list_open"] == 1.5 and not lst["pre_listed"]
    assert m.kraken_first_trade("BAR", 1796000000, 30) is None


def test_prices2_ref_skips_announcing_venue(monkeypatch):
    m = load_prices2()
    ann, l0 = 1796266620, 1796288400
    def rows(vol):
        return lambda s, a, b, iv: [[t, 1, 1, 1, 1.0, vol] for t in range(int(a) // 60 * 60, int(b), 3600 if iv == "1h" else 60)][-5:]
    fakes = {n: (lambda s, a, b, iv: []) for n in m.P.USD_REFS}
    fakes["kucoin"], fakes["mexc"] = rows(9e9), rows(100)
    monkeypatch.setattr(m.P, "USD_REFS", fakes)
    ref, seen = m.pick_ref2({"venue": "kucoin", "sym": "PWT", "ann_ts": ann},
                            {"list_ts": l0, "list_px_usd": 1.1})
    assert ref["name"] == "mexc" and [s["name"] for s in seen] == ["mexc"]


def test_analyse2_trade_maths(capsys):
    import importlib
    A = importlib.import_module("research.annrun2.analyse2")
    a0 = 1_700_000_000 // 60 * 60 + 20          # notice 20 s into a minute
    l0 = a0 - 20 + 3 * 3600                      # listing 3 h later, on a minute
    am = a0 - 20
    m1_ann = [[am - 60, 1.0, 1.0, 1.0, 1.0, 1], [am, 1.0, 1.0, 1.0, 1.0, 1],
              [am + 60, 1.1, 1.3, 1.1, 1.2, 1], [am + 120, 1.2, 1.2, 1.2, 1.2, 1]]
    m1_list = [[l0 - 60, 1.15, 1.2, 1.1, 1.2, 1], [l0, 1.21, 1.25, 1.2, 1.2, 1], [l0 + 60, 1.0, 1, 1, 1, 1]]
    ev = {"status": "ok", "venue": "kucoin", "sym": "ABC", "ann_ts": a0, "list_ts": l0,
          "ref": {"kind": "cex", "name": "bybit"}, "m1_ann": m1_ann, "m1_list": m1_list}
    ts, sk = A.trades([ev, {"status": "pre_listed"}], [1], [0, 1], 0.3)
    assert sk == {"pre_listed": 1}
    t0 = next(t for t in ts if t["exit"] == 0)
    assert abs(t0["gross"] - 10.0) < 1e-9 and abs(t0["ret"] - 9.7) < 1e-9   # 1.1 -> 1.21
    assert t0["list_ge_pre"] is True and t0["lead_b"] == "1-6h" and abs(t0["peak"] - (1.3 / 1.1 - 1) * 100) < 1e-9
    t1 = next(t for t in ts if t["exit"] == 1)
    assert abs(t1["gross"] - (1.0 / 1.1 - 1) * 100) < 1e-9 and t1["list_ge_pre"] is None
    A.report(ts, [1], [0, 1])
    assert "kucoin cex" in capsys.readouterr().out
