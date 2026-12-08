"""Offline checks of research/flushfade/multi.py: symbol multipliers, depth reading, venue split cost,
leverage/stop/liquidation in the fixed-NAV simulation, and lev end to end on synthetic bars. No network."""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import multi as X  # noqa: E402

T0 = 1_760_000_040 // 60 * 60


class A:
    turn_cap, book_mult, min_half_spread, slots, stop_slip = 0.02, 2.0, 0.0002, 2, 0.003
    k, move, vol, holds = 3, 8, 3, "15"


def test_split_mult_and_depth():
    assert X.split_mult("1000PEPEUSDT") == ("PEPE", 1000)
    assert X.split_mult("SOLUSDT") == ("SOL", 1)
    d = X.depth_of([(99.9, 1000), (99.0, 5000)], [(100.1, 2000), (101.0, 9000)])
    assert abs(d["mid"] - 100.0) < 1e-9 and d["bid"] == 1000 and d["ask"] == 2000


def _book(**dep):
    return {v: {"hs": 0.0005, "bid": d, "ask": d} for v, d in dep.items()}


def test_more_venues_cheaper_and_bigger():
    b = _book(bybit_perp=10000, okx_perp=10000, binance_spot=20000)
    w1, d1, fp1 = X.alloc(b, ["bybit_perp"], A)
    w3, d3, fp3 = X.alloc(b, ["bybit_perp", "okx_perp", "binance_spot"], A)
    assert d1 == 10000 and d3 == 40000 and fp1 == 1 and abs(fp3 - 0.5) < 1e-9
    assert X.trade_cost(10000, b, w3, 1e6, A) < X.trade_cost(10000, b, w1, 1e6, A)


def _sig(path, entry=100.0, exit_=103.0):
    return {"sym": "FOO", "t": T0, "t_out": T0 + 900, "entry": entry, "exit": exit_, "path": path,
            "turn60": 5e6, "r": -0.09}


def test_leverage_room_stop_and_liq():
    books = {"FOO": _book(bybit_perp=1e6)}
    s = _sig([(100, 99)] * 15)
    r1 = X.simulate([s], books, ["bybit_perp"], 10000, 1, 0, A)[0]
    r3 = X.simulate([s], books, ["bybit_perp"], 10000, 3, 0, A)[0]
    assert abs(r1["size"] - 5000) < 1 and abs(r3["size"] - 15000) < 1 and r1["capped"]
    crash = _sig([(100, 99), (95, 60)] + [(70, 69)] * 13, exit_=75.0)
    liq = X.simulate([crash], books, ["bybit_perp"], 10000, 3, 0, A)[0]
    assert liq["how"] == "liq" and abs(liq["net"] - (-1 / 3) + 0) < 0.01
    st = X.simulate([crash], books, ["bybit_perp"], 10000, 3, 0.05, A)[0]
    assert st["how"] == "stop" and -0.06 < st["net"] < -0.05
    one = X.simulate([crash], books, ["bybit_perp"], 10000, 1, 0, A)[0]
    assert one["how"] == "hold" and one["net"] < -0.25


def test_lev_end_to_end(tmp_path, capsys):
    d = tmp_path
    os.makedirs(d / "bars")
    rows, px = [], 100.0
    for i in range(3000):
        o = px
        tv = 5000.0
        if i % 500 == 300:
            px *= 0.90
            tv = 80000.0
        elif i % 500 in (301, 302, 303):
            px *= 1.01
        rows.append((T0 + i * 60, o, max(o, px), min(o, px), px, tv))
    with gzip.open(d / "bars" / "FOOUSDT.csv.gz", "wt") as f:
        for r in rows:
            f.write("%d,%.10g,%.10g,%.10g,%.10g,%.6g\n" % r)
    json.dump([{"symbol": "FOOUSDT", "turn24h": 1e7, "launch": 0}], open(d / "universe.json", "w"))
    bk = {"bybit_perp": {"name": "FOOUSDT", "mid": 100, "hs": 0.0005, "bid": 20000, "ask": 20000},
          "binance_spot": {"name": "FOOUSDT", "mid": 100, "hs": 0.0005, "bid": 40000, "ask": 40000}}
    json.dump([{"t": T0, "books": {"FOOUSDT": bk}}], open(d / "xbooks.json", "w"))
    assert X.main(["lev", "--dir", str(d), "--holds", "15"]) == 0
    out = capsys.readouterr().out
    assert "HOLD 15 min: 6 signals" in out and "perps + spot" in out and "worst 10 trades" in out
