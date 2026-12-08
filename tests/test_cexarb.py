"""Offline tests for research/cexarb (cross-venue CEX arbitrage capture + report)."""
import gzip
import json
import os
import sys
import types

ROOT = os.path.join(os.path.dirname(__file__), "..", "research")
sys.path.insert(0, os.path.join(ROOT, "cexarb"))
sys.path.insert(0, os.path.join(ROOT, "cexwash"))
import capture as C  # noqa: E402
import report as RP  # noqa: E402


def test_norm_base():
    assert C.norm_base("1000PEPE") == ("PEPE", 1000.0)
    assert C.norm_base("XBT") == ("BTC", 1.0)
    assert C.norm_base("1INCH") == ("1INCH", 1.0)
    assert C.norm_base("SOL") == ("SOL", 1.0)


def test_walk_stops_at_zero_margin_and_sizes():
    asks = [(100.0, 10.0), (100.5, 10.0)]          # buy here
    bids = [(101.0, 5.0), (100.6, 100.0)]          # sell here
    spent, pnl, at = C.walk(asks, bids, 0.001, 0.001, sizes=(500, 1000, 5000))
    # level 1: 5 @ 100 -> 101: margin 101*.999 - 100*1.001 = 0.799 ; then 5 @100 -> 100.6: 0.4994-... >0
    m1 = 101 * 0.999 - 100 * 1.001
    m2 = 100.6 * 0.999 - 100 * 1.001
    assert m2 > 0
    m3 = 100.6 * 0.999 - 100.5 * 1.001
    assert m3 < 0      # second ask level is not worth it
    assert abs(spent - 1000.0) < 1e-6
    assert abs(pnl - (5 * m1 + 5 * m2)) < 0.02
    assert abs(at[500] - 5 * m1) < 0.02
    assert at[5000] == round(pnl, 2)


def _args(**kw):
    a = types.SimpleNamespace(only="", hours=0.01, every=10.0, out="", max_dt=3.0, stale=30.0, max_dev=0.3,
                              max_gross=0.3, depth_min=0.001, depth_max=12, watch_h=24.0)
    a.__dict__.update(kw)
    return a


def test_pairs_cross_fx_mult_and_mismatch(monkeypatch):
    c = C.Capture(_args(only="bybit_spot,gate_spot,upbit_spot,binance_perp,gate_perp"))
    c.fx = {"USDT": 1.0, "KRW": 1 / 1400.0, "USD": 1.0, "USDC": 1.0, "FDUSD": 1.0}
    c.mk = {"bybit_spot": {"FOOUSDT": ("FOO", "USDT", 1.0, 1.0), "BARUSDT": ("BAR", "USDT", 1.0, 1.0)},
            "gate_spot": {"FOO_USDT": ("FOO", "USDT", 1.0, 1.0), "BAR_USDT": ("BAR", "USDT", 1.0, 1.0)},
            "upbit_spot": {"KRW-FOO": ("FOO", "KRW", 1.0, 1.0), "KRW-BAR": ("BAR", "KRW", 1.0, 1.0)},
            "binance_perp": {"1000PEPEUSDT": ("PEPE", "USDT", 1.0, 1000.0)},
            "gate_perp": {"PEPE_USDT": ("PEPE", "USDT", 10.0, 1.0)}}
    now = 1000.0
    c.q = {"bybit_spot": {"FOOUSDT": (1.00, 1.001, 100, 100, now), "BARUSDT": (5.0, 5.01, 1, 1, now)},
           "gate_spot": {"FOO_USDT": (1.010, 1.011, 200, 200, now), "BAR_USDT": (9.0, 9.01, 1, 1, now)},   # BAR gate = different coin
           "upbit_spot": {"KRW-FOO": (1414.0, 1415.0, 50, 50, now), "KRW-BAR": (7000.0, 7010.0, 1, 1, now)},
           "binance_perp": {"1000PEPEUSDT": (0.0100, 0.01001, 1000, 1000, now)},
           "gate_perp": {"PEPE_USDT": (0.0000102, 0.0000103, 100000, 100000, now)}}
    by, crossed, watch, nchk, drop = c.pairs(now + 1)
    keys = {(r[2][0], r[2][1], r[2][2]) for r in crossed}
    assert ("FOO", "bybit_spot", "gate_spot") in keys          # buy bybit 1.001, sell gate 1.010
    assert ("FOO", "bybit_spot", "upbit_spot") in keys         # 1414/1400 = 1.01
    assert ("PEPE", "binance_perp", "gate_perp") in keys       # 0.00001001 vs 0.0000102
    assert not any(k[0] == "BAR" and "gate_spot" in k for k in keys)   # 3 venues: the odd one is dropped
    assert drop == 1
    # top-of-book $ for the 1000PEPE leg: 1000 units x 0.01001 = ~$10
    row = next(r[2] for r in crossed if r[2][0] == "PEPE")
    assert 9 <= row[5] <= 11
    # gate perp contract mult 10: bid size 100000 contracts x 10 x price
    assert 9 <= row[6] <= 11
    assert ("PEPE", "binance_perp", "gate_perp") in c.watch
    # stale quote is ignored
    c.q["gate_spot"]["FOO_USDT"] = (1.010, 1.011, 200, 200, now - 100)
    _, crossed2, *_ = c.pairs(now + 1)
    assert ("FOO", "bybit_spot", "gate_spot") not in {(r[2][0], r[2][1], r[2][2]) for r in crossed2}


def _synthetic_log(path):
    recs = [{"k": "m", "t": 0, "fee": {"bybit_spot": 0.001, "gate_spot": 0.001, "bybit_perp": 0.00055, "gate_perp": 0.0005}, "fx": {}},
            {"k": "s", "t": 0, "s": {"bybit_perp": {"FOOUSDT": ["FOO", "USDT", 1]}, "gate_perp": {"FOO_USDT": ["FOO", "USDT", 1]}}},
            {"k": "w", "t": 0, "w": {"gate": {"FOO": [True, True, 1.0, []], "BAZ": [True, True, None, ["0xaaaaaaaaaaaaaaaaaaaaaaaa"]]},
                                     "kucoin": {"BAZ": [True, True, None, ["0xbbbbbbbbbbbbbbbbbbbbbbbb"]]}}},
            {"k": "f", "t": 0, "f": {"bybit_perp": {"FOOUSDT": [0.0001, 8]}, "gate_perp": {"FOO_USDT": [0.0005, 8]}}}]
    for i in range(400):
        t = i * 10.0
        recs.append({"k": "r", "t": t, "n": 10, "nb": 5, "drop": 0, "nx": 1, "nnet": 1, "lag": {"bybit_spot": 0.3}, "ok": ["bybit_spot"]})
        rows = []
        if 10 <= i < 20:   # spot: buy gate 1.00, sell bybit 1.01 for 10 rounds
            rows.append(["FOO", "gate_spot", "bybit_spot", 1.00, 1.01, 5000, 3000, 0.999, 1.011, 0.2])
        if i == 30:        # one-round blip
            rows.append(["FOO", "bybit_spot", "gate_spot", 1.00, 1.05, 100, 100, 0.99, 1.06, 0.2])
        if i in (40, 46):  # same ticker, different token (contracts differ): left out of the totals
            rows.append(["BAZ", "gate_spot", "kucoin_spot", 1.00, 1.02, 1000, 1000, 0.99, 1.03, 0.2])
        if 50 <= i < 60:   # perp: long bybit at 1.00, short gate at 1.01; converge at i=80
            rows.append(["FOO", "bybit_perp", "gate_perp", 1.00, 1.01, 2000, 2000, 0.999, 1.011, 0.1])
        if 60 <= i <= 80 and i % 6 == 0 or i == 80:
            rows.append(["FOO", "bybit_perp", "gate_perp", 1.004, 1.003, 2000, 2000, 1.003, 1.004, 0.1] if i == 80
                        else ["FOO", "bybit_perp", "gate_perp", 1.002, 1.006, 2000, 2000, 1.001, 1.007, 0.1])
        if rows:
            recs.append({"k": "x", "t": t, "x": rows})
        ends = {20: [["FOO", "gate_spot", "bybit_spot"]], 31: [["FOO", "bybit_spot", "gate_spot"]], 50: [["BAZ", "gate_spot", "kucoin_spot"]]}
        if i in ends:
            recs.append({"k": "e", "t": t, "e": ends[i]})
        if i == 11:
            recs.append({"k": "d", "t": t + 2, "b": "FOO", "A": "gate_spot", "B": "bybit_spot", "gross_tk": 0.01, "gross": 0.01,
                         "net": 0.008, "usd": 2000.0, "pnl": 16.0, "pnl_at": {"500": 4.0, "1000": 8.0, "2500": 16.0, "5000": 16.0, "10000": 16.0}, "dt": 0.3})
    with gzip.open(path, "wt") as fh:
        for r in recs:
            fh.write(json.dumps(r) + "\n")


def test_report_episodes_and_perp(tmp_path, capsys):
    p = str(tmp_path / "arb.jsonl.gz")
    _synthetic_log(p)
    R = RP.load([p])
    a = types.SimpleNamespace(accounts="bybit,gate,mexc", size=10000.0, krw_conv=0.001, recount_min=30.0, inv=10000.0, turns=2.0)
    rep = RP.Rep(R, a)
    eps = rep.scan()
    e = next(x for x in eps if x["key"] == ("FOO", "gate_spot", "bybit_spot"))
    assert e["n"] == 10 and abs(e["dur"] - 100) < 1e-6 and rep.two(e)
    assert e["usd"] == 16.0          # depth pnl capped at size
    blip = next(x for x in eps if x["key"] == ("FOO", "bybit_spot", "gate_spot"))
    assert blip["n"] == 1 and not rep.two(blip)
    baz = next(x for x in eps if x["key"][0] == "BAZ")
    assert baz["sus"] == "contract" and abs(baz["dur"] - 100) < 1e-6   # rows deduped, end marker dates the end
    rep.run()
    out = capsys.readouterr().out
    assert "SPOT-SPOT PRE-FUNDED" in out and "PERP-PERP" in out and "REALISTIC" in out
    # perp trade: entry gross 1%, cost 2*(0.00055+0.0005)=0.0021, exit at i=80: bidA1 1.003, askB1 1.004
    exp = (1.003 / 1.00 - 1) - (1.004 / 1.01 - 1) - 0.0021
    assert "E +0.00%: n 1" in out
    line = next(ln for ln in out.splitlines() if ln.strip().startswith("E +0.00%"))
    assert f"{exp * 100:+.2f}%" in line


def test_capture_dedups_rows_and_marks_ends():
    c = C.Capture(_args(only="bybit_spot,gate_spot"))
    written = []
    c.write = written.append
    c.fx = {"USDT": 1.0}
    c.mk = {"bybit_spot": {"FOOUSDT": ("FOO", "USDT", 1.0, 1.0)}, "gate_spot": {"FOO_USDT": ("FOO", "USDT", 1.0, 1.0)}}
    rows_seen = []
    for i, gate_bid in enumerate([1.01, 1.01, 1.01, 1.02, 0.999]):
        now = 1000.0 + 10 * i
        c.q = {"bybit_spot": {"FOOUSDT": (0.999, 1.0, 100, 100, now)}, "gate_spot": {"FOO_USDT": (gate_bid, gate_bid + 0.001, 100, 100, now)}}
        by, crossed, watch_rows, nchk, drop = c.pairs(now)
        rows, cur = [], set()
        for g, net, row, A, B in crossed:
            if net <= 0: continue
            key = (row[0], row[1], row[2]); cur.add(key)
            last = c.logged.get(key)
            if last is None or last[0] != row[3] or last[1] != row[4] or now - last[2] >= 60:
                rows.append(row); c.logged[key] = (row[3], row[4], now)
        rows_seen.append(len(rows))
        ended = c.prev_keys - cur
        c.prev_keys = cur
        if i == 4:
            assert ("FOO", "bybit_spot", "gate_spot") in ended
    assert rows_seen == [1, 0, 0, 1, 0]


def test_contract_mismatch():
    w = {"gate": {"X": [1, 1, None, ["0xabcdefabcdefabcdefabcdef"]]}, "kucoin": {"X": [1, 1, None, ["0xabcdefabcdefabcdefabcdef", "So1"]]},
         "bitget": {"X": [1, 1, None, ["0x9999999999999999999999999"]]}}
    assert C.contract_mismatch(w, "X", "gate_spot", "kucoin_spot") is False
    assert C.contract_mismatch(w, "X", "gate_spot", "bitget_spot") is True
    assert C.contract_mismatch(w, "X", "gate_spot", "mexc_spot") is None


def test_realistic_dedups_pairs_and_recounts(tmp_path, capsys):
    p = str(tmp_path / "arb.jsonl.gz")
    _synthetic_log(p)
    a = types.SimpleNamespace(accounts="", size=10000.0, krw_conv=0.001, recount_min=30.0, inv=1e9, turns=1.0)
    rep = RP.Rep(RP.load([p]), a)
    base = dict(n=3, dur=60.0, d=None, cm=None, sus="", gross=0.02, maxnet=0.01, top=None)
    eps = [dict(base, key=("X", "gate_spot", "bybit_spot"), start=1000, end=1100, net=0.01, usd=50.0),
           dict(base, key=("X", "mexc_spot", "bybit_spot"), start=1010, end=1090, net=0.01, usd=40.0),   # same sell book, overlapping
           dict(base, key=("X", "gate_spot", "bybit_spot"), start=1500, end=1600, net=0.01, usd=50.0),   # reopen within 30 min
           dict(base, key=("X", "gate_spot", "upbit_spot"), start=5000, end=5100, net=0.01, usd=30.0)]   # KRW leg pays conversion
    rep.realistic(eps)
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if "all venues" in ln)
    # kept: 50 (first) + 30 * (0.009/0.01) = 77 over rep.days
    exp = (50 + 27) / rep.days
    assert f"$/day {exp:9,.0f}" in line


def test_perp_realistic_book_check(tmp_path, capsys):
    p = str(tmp_path / "arb.jsonl.gz")
    _synthetic_log(p)
    with gzip.open(p, "at") as fh:   # book read 2 s after the perp entry: ticker gap 1%, book gap only 0.4%
        fh.write(json.dumps({"k": "d", "t": 502.0, "b": "FOO", "A": "bybit_perp", "B": "gate_perp", "gross_tk": 0.01, "gross": 0.004,
                             "net": 0.0029, "usd": 3000.0, "pnl": 8.7, "pnl_at": {}, "dt": 2.0}) + "\n")
    R = RP.load([p])
    a = types.SimpleNamespace(accounts="bybit,gate,mexc", size=10000.0, krw_conv=0.001, recount_min=30.0, inv=10000.0, turns=2.0)
    rep = RP.Rep(R, a)
    rep.scan()
    rep.perp_perp()
    rep.ticker_vs_book()
    out = capsys.readouterr().out
    lines = out.splitlines()
    i0 = next(i for i, ln in enumerate(lines) if ln.strip().startswith("E +0.00%"))
    real0 = next(ln for ln in lines[i0:] if "REALISTIC (book-confirmed" in ln)
    exp = (1.003 / 1.00 - 1) - (1.004 / 1.01 - 1) - 0.0021 - 0.006
    assert "kept 1" in real0 and f"{exp * 100:+.2f}%" in real0
    i3 = next(i for i, ln in enumerate(lines) if ln.strip().startswith("E +0.30%"))
    real3 = next(ln for ln in lines[i3:] if "REALISTIC (book-confirmed" in ln)
    assert "book kills 1" in real3 and "kept" not in real3
    assert "perp bybit -> gate" in out and "per day" in out


def test_coins_classifies_gaps(tmp_path, capsys, monkeypatch):
    import importlib, sys as _s
    _s.path.insert(0, str(RP.__file__).rsplit("/", 1)[0])
    coins = importlib.import_module("coins")
    p = str(tmp_path / "arb.jsonl.gz")
    _synthetic_log(p)
    with gzip.open(p, "at") as fh:
        fh.write(json.dumps({"k": "d", "t": 405.0, "b": "BAZ", "A": "gate_spot", "B": "kucoin_spot", "gross_tk": 0.08, "gross": 0.08,
                             "net": 0.078, "usd": 900.0, "pnl": 70.0, "pnl_at": {}, "dt": 0.3}) + "\n")
    monkeypatch.setattr(_s, "argv", ["coins.py", p, "--min", "0.005"])
    coins.main()
    out = capsys.readouterr().out
    assert "different contract" in out and "BAZ" in out and "FOO" in out
