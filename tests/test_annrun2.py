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
    monkeypatch.setattr(m, "get", lambda url, params=None, raw=False, tries=4: pages.get(int(url.split("page=")[1]), ""))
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


def test_bitget_windows(monkeypatch):
    m = load()
    calls = []

    def fake(url, params=None, raw=False, tries=4):
        calls.append(params)
        if params.get("cursor"):
            return {"code": "00000", "data": []}
        e = params["endTime"] / 1000
        return {"code": "00000", "data": [{"annId": str(int(e)) + str(i), "annTitle": "Bitget Will List Foo (FOO)",
                                           "cTime": str(int((e - 3600 * (i + 1)) * 1000)), "annDesc": ""}
                                          for i in range(10)]}
    monkeypatch.setattr(m, "get", fake)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    since = m.time.time() - 65 * 86400
    rows = m.bitget(since, False)
    assert len(rows) == 30 and all(r["ts"] >= since for r in rows)


def test_main_writes(monkeypatch, tmp_path):
    m = load()
    monkeypatch.setattr(m, "kucoin", lambda since, probe: [
        {"venue": "kucoin", "id": 1, "title": "KuCoin Will List Foo (FOO)", "ts": 1760000000.0}])
    m.main(["--only", "kucoin", "--x-accounts", "", "--out", str(tmp_path)])
    rows = json.load(open(tmp_path / "ann_kucoin.json"))
    assert rows[0]["syms"] == ["FOO"] and rows[0]["kind"] == "spot"
