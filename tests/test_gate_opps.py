"""Offline test for carrybook/gate_opps.py (Gate-only borrow test finder)."""
import json, os, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "carrybook"))
import borrow_scan as bs  # noqa: E402
import gate_opps as go  # noqa: E402


def test_vwap_and_depth():
    lv = [(10.0, 5), (9.9, 10)]
    assert go.vwap(lv, 50) == 10.0
    assert abs(go.vwap(lv, 100) - 100 / (5 + 50 / 9.9)) < 1e-9
    assert go.vwap(lv, 10**6) is None
    assert go.depth_in(lv, 0.5) == 50.0 and go.depth_in(lv, 1.5) == 50 + 99.0


def test_run_end_to_end(monkeypatch, tmp_path):
    now = time.time()
    data = {
        "/spot/tickers": [{"currency_pair": "SIREN_USDT", "highest_bid": "1.066", "lowest_ask": "1.068", "quote_volume": "5e5"},
                          {"currency_pair": "FLAT_USDT", "highest_bid": "1.0", "lowest_ask": "1.001"},
                          {"currency_pair": "QNT_USDT", "highest_bid": "200", "lowest_ask": "201"}],
        "/futures/usdt/tickers": [{"contract": "SIREN_USDT", "highest_bid": "0.999", "lowest_ask": "1.0", "funding_rate": "-0.004"},
                                  {"contract": "FLAT_USDT", "highest_bid": "1.0", "lowest_ask": "1.0005", "funding_rate": "0.0001"},
                                  {"contract": "QNT_USDT", "highest_bid": "100", "lowest_ask": "100.1", "funding_rate": "0"}],
        "/futures/usdt/contracts": [{"name": "SIREN_USDT", "funding_interval": 14400, "quanto_multiplier": "10"}],
        "/margin/uni/currency_pairs": [{"currency_pair": "SIREN_USDT"}, {"currency_pair": "FLAT_USDT"}, {"currency_pair": "QNT_USDT"}],
        "/spot/order_book": {"bids": [["1.066", "1000"]], "asks": [["1.068", "1000"]]},
        "/futures/usdt/order_book": {"bids": [{"p": "0.999", "s": 100}], "asks": [{"p": "1.0", "s": 100}]},
        "/futures/usdt/funding_rate": [{"t": now - 3600, "r": "-0.004"}, {"t": now - 90000, "r": "-0.5"}],
    }

    def fake(url, params=None, headers=None, tag="?"):
        return data.get(url.replace(go.H, ""))
    monkeypatch.setattr(bs, "get", fake)
    monkeypatch.setattr(bs, "KEYDIR", str(tmp_path))
    monkeypatch.setattr(go, "OUT", str(tmp_path / "gate_opps.json"))
    monkeypatch.setattr(go.time, "sleep", lambda s: None)
    res = go.run([])
    assert [r["coin"] for r in res["rows"]] == ["SIREN"]          # FLAT no gap, QNT = level (100%)
    r = res["rows"][0]
    assert abs(r["fund_now_long_pd"] - 2.4) < 1e-9 and abs(r["settled24_long"] - 0.4) < 1e-9
    assert r["depth_perp_ask_05"] == 1000                          # 100 contracts x 10 x $1
    s = r["sizes"][100]
    assert abs(s["gap"] - 6.6) < 1e-6
    assert abs(s["edge_1d"] - (6.6 - 0.3 - (1.068 / 1.066 - 1) * 100 - (1.0 / 0.999 - 1) * 100 + 0.4)) < 1e-3
    assert r["sizes"][1000]["gap"] == s["gap"] and r["borrow_pd"] is None
    assert json.load(open(tmp_path / "gate_opps.json"))["rows"][0]["coin"] == "SIREN"
