"""Offline checks of research/unlocks/probe.py (unlock calendar data probe): parsers, cliff detection and a full
run against faked HTTP answers. No network."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "unlocks"))
import probe as P  # noqa: E402

D = 86400
T0 = 1_735_689_600  # 2025-01-01


def _sched(cliff_day=100, cliff=50.0):
    # linear 1/day for 400 days plus one cliff of `cliff` tokens on cliff_day; final ~450
    pts, v = [], 0.0
    for i in range(400):
        v += 1.0 + (cliff if i == cliff_day else 0.0)
        pts.append({"timestamp": T0 + i * D, "unlocked": v})
    return {"name": "Foo", "documentedData": {"data": [{"label": "Team", "data": pts}]}}


def test_base_and_shape():
    assert P.base_of("1000PEPE") == "PEPE"
    assert P.base_of("ARB") == "ARB"
    lines = P.shape({"a": [1, 2], "b": {"c": 1}})
    assert any("a: list[2]" in s for s in lines) and any("c: '1'" in s for s in lines)


def test_protocols_from_variants():
    assert P.protocols_from([{"token": "coingecko:foo", "name": "foo", "tSymbol": "foo"}]) == [("foo", "FOO", "foo")]
    assert P.protocols_from({"protocols": [{"name": "bar", "symbol": "BAR"}]}) == [("bar", "BAR", "bar")]
    assert P.protocols_from(["baz"]) == [("baz", "", "baz")]


def test_series_and_cliffs():
    ser = P.series_from(_sched())
    assert len(ser) == 1 and len(next(iter(ser.values()))) == 400
    ev, final = P.cliffs(ser, 0.5)
    assert final == 450.0
    assert len(ev) == 1 and ev[0][0] == T0 + 100 * D and abs(ev[0][1] - 51 / 450 * 100) < 1e-9
    # millisecond timestamps and [ts, v] pairs
    ser2 = P.series_from({"x": [[(T0 + i * D) * 1000, float(i)] for i in range(20)]})
    assert next(iter(ser2.values()))[0][0] == T0


def test_main_with_fake_http(tmp_path, monkeypatch, capsys):
    now = T0 + 300 * D
    monkeypatch.setattr(P.time, "time", lambda: now)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    answers = {
        "https://api.bybit.com/v5/market/tickers?category=linear":
            {"result": {"list": [{"symbol": "FOOUSDT", "openInterestValue": "25000000"},
                                 {"symbol": "BTCUSDT", "openInterestValue": "9e9"}]}},
        "https://api.gateio.ws/api/v4/futures/usdt/contracts":
            [{"name": "FOO_USDT", "position_size": 10, "quanto_multiplier": "1", "mark_price": "2"}],
        "https://defillama-datasets.llama.fi/emissionsProtocolsList":
            [{"token": "coingecko:foo", "name": "foo", "tSymbol": "FOO"}, {"name": "nope", "tSymbol": "NOPE"}],
        "https://defillama-datasets.llama.fi/emissions/foo": _sched(),
    }

    def fake(url, timeout=25, headers=None):
        if url in answers:
            return 200, json.dumps(answers[url]).encode(), "application/json", ""
        return 404, None, "", "HTTP 404"

    monkeypatch.setattr(P, "fetch", fake)
    monkeypatch.delenv("CRYPTORANK_API_KEY", raising=False)
    P.main(["--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert "matched to a Bybit/Gate perp by symbol: 1 of 2" in out
    assert "past 2 years: 1 cliffs" in out and "FOO" in out
    saved = json.load(open(tmp_path / "cliffs.json"))
    assert saved[0]["base"] == "FOO" and saved[0]["oi"] == 25e6


def test_index_events(tmp_path, monkeypatch, capsys):
    now = T0 + 400 * D
    monkeypatch.setattr(P.time, "time", lambda: now)
    idx = {"data": [
        {"protocolSlug": "foo", "gecko_id": "foo-token", "name": "Foo", "maxSupply": "1000", "circSupply": "300",
         "events": [{"timestamp": T0 + 100 * D, "noOfTokens": [20], "category": "insiders", "unlockType": "cliff"},
                    {"timestamp": T0 + 101 * D, "noOfTokens": [1], "category": "insiders", "unlockType": "cliff"},
                    {"timestamp": now + 10 * D, "noOfTokens": [50], "category": "privateSale", "unlockType": "cliff"}]},
        {"protocolSlug": "btc", "gecko_id": "bitcoin", "name": "Bitcoin", "maxSupply": "21000000", "events": "[]"}]}

    def fake(url, timeout=25, headers=None):
        if url == P.CG_LIST:
            return 200, json.dumps([{"id": "foo-token", "symbol": "foo"}, {"id": "bitcoin", "symbol": "btc"}]).encode(), "", ""
        return 404, None, "", "HTTP 404"

    monkeypatch.setattr(P, "fetch", fake)
    P.index_events(str(tmp_path), {"FOO": {"bybit": 20e6}}, 0.5, body=json.dumps(idx).encode())
    out = capsys.readouterr().out
    assert "past 2 years: 1 = " in out and "next 6 months: 1 (OI >= $10M: 1)" in out
    assert "insiders:1" in out and "2.00%  FOO" in out
    ev = json.load(open(tmp_path / "events.json"))
    assert len(ev) == 3 and ev[0]["pct"] == 2.0
