"""Offline checks of research/unlocks/backtest.py (token unlock shorts): event merge, coin sanity, one trade's
maths, the one-position-per-coin rule and the report on synthetic bars. No network."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "unlocks"))
import backtest as B  # noqa: E402

D = 86400
T0 = 1_735_689_600  # 2025-01-01


def test_build_events_merges_and_filters():
    perps = {"FOO": {"venue": "bybit", "symbol": "FOOUSDT", "mult": 1, "last": 2.0, "oi": 5e6},
             "BAR": {"venue": "gate", "symbol": "BAR_USDT", "mult": 1, "last": 50.0, "oi": 1e6},
             "PEPE": {"venue": "bybit", "symbol": "1000PEPEUSDT", "mult": 1000, "last": 0.01, "oi": 9e6}}
    rows = [
        {"name": "Foo", "maxSupply": 1000, "tokenPrice": [{"symbol": "FOO", "price": 2.1}], "protocolSlug": "foo",
         "events": [{"timestamp": T0 + 3600, "noOfTokens": [10], "category": "insiders", "unlockType": "cliff"},
                    {"timestamp": T0 + 7200, "noOfTokens": [5], "category": "privateSale", "unlockType": "cliff"},
                    {"timestamp": T0 + 9000, "noOfTokens": [-3], "category": "burned", "unlockType": "cliff"},
                    {"timestamp": T0 + D, "noOfTokens": [50], "category": "farming", "unlockType": "linear"}]},
        {"name": "Bar other", "maxSupply": 1000, "tokenPrice": [{"symbol": "BAR", "price": 1.0}],
         "events": [{"timestamp": T0, "noOfTokens": [100], "category": "insiders"}]},
        {"name": "Pepe", "gecko_id": "pepe", "maxSupply": 1000, "tokenPrice": [{"price": 0.00001}],
         "events": [{"timestamp": T0, "noOfTokens": [10], "category": "airdrop"}]},
    ]
    ev, diff = B.build_events(rows, {"pepe": "PEPE"}, perps)
    assert "BAR" in diff
    foo = [e for e in ev if e["base"] == "FOO"]
    assert len(foo) == 1 and abs(foo[0]["pct"] - 1.5) < 1e-9 and foo[0]["cats"] == ["insiders", "privateSale"]
    assert any(e["base"] == "PEPE" for e in ev)  # 1000x contract price divided back


def _coin(days, p_in=10.0, p_out=9.0, unlock=T0 + 60 * D):
    daily = {}
    for i in range(days):
        t = T0 + i * D
        px = p_in if t < unlock else p_out
        daily[str(t)] = (px, px, 1e7)
    return {"venue": "bybit", "daily": daily, "funding": {str(unlock - D): 0.001}, "oi": {}}


def test_trade_maths_and_age():
    coin = _coin(100)
    btc = {str(T0 + i * D): (100.0, 100.0, 1e9) for i in range(100)}
    e = {"base": "FOO", "day": T0 + 60 * D, "pct": 2.0, "cats": ["insiders"], "oi_now": 1e7}
    r, w = B.trade(e, coin, btc, -14, 1, 50000, 0.02, 0.02, 30)
    assert w is None
    imp = 0.10 * (50000 / 1e7) ** 0.5
    assert abs(r["net"] - (0.1 + 0.001 - 2 * (B.FEE + imp))) < 1e-12
    assert abs(r["hedged"] - (r["net"] - 2 * B.FEE)) < 1e-12
    r2, w2 = B.trade(dict(e, day=T0 + 20 * D), coin, btc, -14, 1, 50000, 0.02, 0.02, 30)
    assert r2 is None and w2 == "young perp"


def test_overlap_and_report(monkeypatch, tmp_path, capsys):
    class A:
        size, oi_cap, vol_cap, min_age = 50000, 0.02, 0.02, 30
    coin = _coin(200)
    bars = {"FOO": coin, "BTC": {"daily": {str(T0 + i * D): (100.0, 100.0, 1e9) for i in range(200)}}}
    evs = [{"base": "FOO", "day": T0 + 60 * D, "pct": 2.0, "cats": ["insiders"], "venue": "bybit", "oi_now": 2e7},
           {"base": "FOO", "day": T0 + 65 * D, "pct": 1.0, "cats": ["airdrop"], "venue": "bybit", "oi_now": 2e7}]
    rs, why = B.run_cell(evs, bars, -14, 1, A)
    assert len(rs) == 1 and why == {"overlap": 1}
    ev_p, bars_p = tmp_path / "ev.json", tmp_path / "bars.json"
    json.dump({"events": evs, "diffcoin": []}, open(ev_p, "w"))
    json.dump(bars, open(bars_p, "w"))
    monkeypatch.setattr(B.time, "time", lambda: T0 + 200 * D)
    assert B.main(["report", "--events", str(ev_p), "--bars", str(bars_p), "--days", "300"]) == 0
    out = capsys.readouterr().out
    assert "REFERENCE CELL E -14 X +1: n    1" in out and "insiders / private sale" in out


def test_gate_funding_falls_back_on_400(monkeypatch):
    calls = []

    def fake_fetch(url, timeout=30):
        calls.append(url)
        if "from=" in url:
            B.LAST["code"] = 400
            return None
        return [{"t": T0, "r": "0.0001"}]

    monkeypatch.setattr(B, "fetch", fake_fetch)
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    out = B.gate_funding("AGT_USDT", T0 - 300 * D, T0)
    assert out == {T0: 0.0001}
    assert sum(1 for c in calls if "from=" in c) == 2  # no retries on 4xx, stops after two refused windows
