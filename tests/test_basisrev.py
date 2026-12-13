"""basisrev: fetch parsers on fixture payloads, study on a synthetic mean-reverting gap."""
import gzip
import importlib.util
import json
import os
import subprocess
import sys

import numpy as np

ROOT = os.path.join(os.path.dirname(__file__), "..", "research", "basisrev")


def _mod(name):
    spec = importlib.util.spec_from_file_location("br_" + name, os.path.join(ROOT, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class NoPace:
    def wait(self):
        pass


def test_fetch_parsers(monkeypatch):
    fe = _mod("fetch")
    t0 = 1_800_000_000 // 60 * 60

    def fake(url, params=None, **k):
        if "bybit.com/v5/market/kline" in url:
            return {"result": {"list": [[str((t0 + 60) * 1000), "1", "1", "1", "2.5", "10", "25"],
                                        [str(t0 * 1000), "1", "1", "1", "2.0", "10", "20"]]}}
        if "okx.com/api/v5/market/history-candles" in url:
            return {"data": [[str(t0 * 1000), "1", "1", "1", "3.0", "5", "5", "15", "1"]]}
        if "gateio.ws/api/v4/futures/usdt/candlesticks" in url:
            return [{"t": t0, "v": 3, "c": "4.0", "h": "4", "l": "4", "o": "4", "sum": "12"},
                    {"t": t0 + 60, "v": 3, "c": "4.0", "h": "4", "l": "4", "o": "4", "sum": "0"}]
        if "gateio.ws/api/v4/spot/candlesticks" in url:
            return [[str(t0), "11", "5.0", "5", "5", "5", "2", "true"]]
        if "bitget.com" in url:
            return {"data": [[str(t0 * 1000), "1", "1", "1", "6.0", "2", "12"]]}
        if "binance.com" in url:
            return [[t0 * 1000, "1", "1", "1", "7.0", "2", t0 * 1000 + 59999, "14"]]
        if "gateio.ws/api/v4/futures/usdt/order_book" in url:
            return {"bids": [{"p": "1.0", "s": 10}], "asks": [{"p": "1.1", "s": -5}]}
        return None
    monkeypatch.setattr(fe, "get", fake)
    m = {"m": "bybit_perp", "s": "XUSDT", "base": "X"}
    assert fe.bars_bybit(m, t0, t0 + 120, NoPace()) == {t0: (2.0, 20.0), t0 + 60: (2.5, 25.0)}
    assert fe.bars_okx(dict(m, m="okx_perp"), t0, t0 + 120, NoPace()) == {t0: (3.0, 15.0)}
    monkeypatch.setattr(fe.time, "time", lambda: t0 + 3600)
    gp = fe.bars_gate(dict(m, m="gate_perp", mult=10), t0, t0 + 120, NoPace())
    assert gp[t0] == (4.0, 12.0) and gp[t0 + 60] == (4.0, 120.0)   # sum 0 -> contracts x mult x close
    assert fe.bars_gate(dict(m, m="gate_spot"), t0, t0 + 60, NoPace())[t0] == (5.0, 11.0)
    assert fe.bars_bitget(dict(m, m="bitget_spot"), t0, t0 + 60, NoPace()) == {t0: (6.0, 12.0)}
    assert fe.bars_binance(dict(m, m="binance_spot"), t0, t0 + 60, NoPace()) == {t0: (7.0, 14.0)}
    b, a = fe.book({"m": "gate_perp", "s": "X_USDT", "mult": 10}, NoPace())
    assert b == [(1.0, 100.0)] and a == [(1.1, 50.0)]


def _write(d, m, s, base, t0, c, q, fund=None):
    p = os.path.join(d, "bars", m, s + ".json.gz")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    rec = {"m": m, "s": s, "base": base, "t0": t0, "c": [None if np.isnan(x) else float(x) for x in c], "q": list(map(float, q))}
    if fund is not None:
        rec["fund"] = fund
    with gzip.open(p, "wt") as fh:
        json.dump(rec, fh)


def test_study_finds_reverting_gap(tmp_path):
    rng = np.random.default_rng(1)
    n, t0 = 4 * 1440, 1_800_000_000 // 60 * 60
    spot = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    gap = np.zeros(n)
    for i in range(1, n):   # AR(1), half-life ~3.5 min, plus rare 2% shocks
        gap[i] = 0.82 * gap[i - 1] + rng.normal(0, 0.0005) + (0.02 if rng.random() < 0.002 else 0)
    perp = spot * np.exp(gap)
    q = np.full(n, 5000.0)
    d = str(tmp_path)
    _write(d, "bybit_spot", "XUSDT", "X", t0, spot, q)
    _write(d, "bybit_perp", "XUSDT", "X", t0, perp, q, fund=[[t0 + 8 * 3600 * k, 0.0001] for k in range(12)])
    _write(d, "bitget_spot", "XUSDT", "X", t0, spot * np.exp(rng.normal(0, 0.0002, n)), q)
    mk = lambda m, fee: {"m": m, "s": "XUSDT", "base": "X", "mult": 1, "fee": fee, "bid": 99.99, "ask": 100.01, "qv": 1e7}
    uni = {"t0": t0, "t1": t0 + n * 60, "markets": [mk("bybit_spot", 0.001), mk("bybit_perp", 0.00055), mk("bitget_spot", 0.001)],
           "borrow": {"bybit": ["X"]}}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))
    lv = [[100 - 0.01 * i, 50.0] for i in range(100)]
    with gzip.open(os.path.join(d, "books.jsonl.gz"), "wt") as fh:
        for m in ("bybit_spot", "bybit_perp", "bitget_spot"):
            fh.write(json.dumps({"m": m, "s": "XUSDT", "base": "X", "ts": t0, "b": lv,
                                 "a": [[100.01 + 0.01 * i, 50.0] for i in range(100)]}) + "\n")
    out = subprocess.run([sys.executable, os.path.join(ROOT, "study.py"), "--dir", d, "--procs", "1", "--min-n", "3"],
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    txt = out.stdout
    assert "PS-same" in txt and "SS-x" in txt and "PS-x" in txt and "DONE" in txt
    # the 2% shocks revert: the 1% / H 60 cell on the same-venue pair must be clearly positive after costs
    line = next(ln for ln in txt.splitlines() if ln.startswith("X 1.00% H    60 ef 0.0") and "n " in ln)
    sec = txt.split("-- PS-same --")[1].split("-- ")[0]
    line = next(ln for ln in sec.splitlines() if ln.startswith("X 1.00% H    60 ef 0.0"))
    mean = float(line.split("mean ")[1].split("%")[0])
    assert mean > 0.5, line
    hl = float(txt.split("PS-same")[1].split("half-life med ")[1].split(" m")[0])
    assert 1 < hl < 10
    # per-venue view: only bybit legs, PS-same labelled by venue
    out = subprocess.run([sys.executable, os.path.join(ROOT, "study.py"), "--dir", d, "--procs", "1", "--min-n", "3",
                          "--venues", "bybit", "--by-venue"], capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    assert "-- PS-same:bybit --" in out.stdout and "SS-x" not in out.stdout and "venues bybit" in out.stdout
    # one-sided views: the shocks only make the perp rich (short perp, long spot), so long-spot keeps every
    # trade of that cell and short-spot keeps none
    n_all = int(line.split("n ")[1].split()[0].replace(",", ""))
    secs = {}
    for side in ("long-spot", "short-spot"):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "study.py"), "--dir", d, "--procs", "1", "--min-n", "3",
                              "--kinds", "PS-same", "--side", side], capture_output=True, text=True, timeout=300)
        assert out.returncode == 0, out.stderr
        assert f"side {side}" in out.stdout and "DONE" in out.stdout
        secs[side] = out.stdout.split("-- PS-same --")[1] if "-- PS-same --" in out.stdout else ""
    ln = next(x for x in secs["long-spot"].splitlines() if x.startswith("X 1.00% H    60 ef 0.0"))
    assert int(ln.split("n ")[1].split()[0].replace(",", "")) == n_all
    assert not any(x.startswith("X 1.00% H    60 ef 0.0") for x in secs["short-spot"].splitlines())


def test_fetch_mexc(monkeypatch):
    fe = _mod("fetch")
    t0 = 1_800_000_000 // 60 * 60

    def fake(url, params=None, **k):
        if "api.mexc.com/api/v3/klines" in url:
            return [[t0 * 1000, "1", "1", "1", "8.0", "2", t0 * 1000 + 59999, "16"]]
        if "contract/kline/" in url:
            return {"data": {"time": [t0, t0 + 60], "close": [9.0, 9.5], "amount": [18.0, 0], "vol": [2, 3]}}
        if "funding_rate/history" in url:
            return {"data": {"resultList": [{"settleTime": (t0 + 3600) * 1000, "fundingRate": -0.001}], "totalPage": 1}}
        if "contract/depth/" in url:
            return {"data": {"bids": [[1.0, 10, 1]], "asks": [[1.1, 5, 1]]}}
        return None
    monkeypatch.setattr(fe, "get", fake)
    m = {"m": "mexc_spot", "s": "XUSDT", "base": "X"}
    assert fe.bars_mexc(m, t0, t0 + 60, NoPace()) == {t0: (8.0, 16.0)}
    pp = fe.bars_mexc(dict(m, m="mexc_perp", s="X_USDT", mult=10), t0, t0 + 120, NoPace())
    assert pp == {t0: (9.0, 18.0), t0 + 60: (9.5, 285.0)}            # amount 0 -> contracts x mult x close
    assert fe.fund_mexc(dict(m, m="mexc_perp"), t0, t0 + 7200, NoPace()) == [(t0 + 3600, -0.001)]
    b, a = fe.book({"m": "mexc_perp", "s": "X_USDT", "mult": 10}, NoPace())
    assert b == [(1.0, 100.0)] and a == [(1.1, 50.0)]


def test_gatefill_fills_only_empty_minutes(tmp_path, monkeypatch, capsys):
    gf = _mod("gatefill")
    t0 = 1_800_000_000 // 3600 * 3600
    d = str(tmp_path)
    _write(d, "gate_spot", "X_USDT", "X", t0, np.array([np.nan, np.nan, 3.0]), [0, 0, 30])
    _write(d, "gate_perp", "X_USDT", "X", t0, np.array([np.nan, 2.0, np.nan]), [0, 20, 0])
    uni = {"t0": t0, "t1": t0 + 180, "markets": [{"m": "gate_spot", "s": "X_USDT", "base": "X", "qv": 1},
                                                   {"m": "gate_perp", "s": "X_USDT", "base": "X", "mult": 10, "qv": 1}]}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))
    monkeypatch.setattr(gf, "calibrate", lambda spot, **k: (0, "base" if spot else "contracts"))
    arch = [(t0, 4.0, 1.5), (t0 + 60, 5.0, 1.6), (t0 + 120, 6.0, 9.9)]
    monkeypatch.setattr(gf, "download", lambda biz, typ, ym, mk, cache=None: ("ok", arch))
    gf.cmd_fill(type("A", (), {"dir": d, "only": ""})())
    sp = json.load(gzip.open(os.path.join(d, "bars", "gate_spot", "X_USDT.json.gz"), "rt"))
    pp = json.load(gzip.open(os.path.join(d, "bars", "gate_perp", "X_USDT.json.gz"), "rt"))
    assert sp["c"] == [1.5, 1.6, 3.0] and sp["q"][:2] == [6.0, 8.0]          # base vol x close; API minute kept
    assert pp["c"] == [1.5, 2.0, 9.9] and pp["q"][0] == 60.0 and pp["q"][1] == 20  # contracts x mult x close
    assert "FILL DONE" in capsys.readouterr().out


def test_fetch_add_markets(monkeypatch, tmp_path):
    fe = _mod("fetch")
    d = str(tmp_path)
    uni = {"t0": 1_800_000_000, "t1": 1_800_000_000 + 120, "min_qvol": 100,
           "markets": [{"m": "bybit_perp", "s": "XUSDT", "base": "X", "mult": 1, "fee": 0.00055, "bid": 1, "ask": 1, "qv": 1e6}],
           "borrow": {}}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))

    class FakeBP:
        fee, name = 0.0005, "binance_perp"
        def markets(self):
            return [{"s": "XUSDT", "base": "X", "quote": "USDT"}, {"s": "YUSDT", "base": "Y", "quote": "USDT"},
                    {"s": "ZUSDT", "base": "Z", "quote": "USDT"}]
        def tickers(self):
            return {"XUSDT": (1, 1, 1e6), "YUSDT": (1, 1, 1e6), "ZUSDT": (1, 1, 1)}
    monkeypatch.setitem(fe.tapes.REG, "binance_perp", FakeBP())
    got = []
    monkeypatch.setattr(fe, "fetch_market", lambda m, t0, t1, pace, out: got.append(m["s"]) or (1, 2, 0))
    a = type("A", (), {"out": d, "add": "binance_perp", "only": "", "days": 14, "min_qvol": 100,
                         "rps": 0, "wait_log": ""})()
    fe.cmd_bars(a)
    u = json.load(open(os.path.join(d, "universe.json")))
    # X joins (base now on 2 markets); Y is alone on its base; Z is under min volume; only the new market is fetched
    assert [(m["m"], m["s"]) for m in u["markets"]] == [("bybit_perp", "XUSDT"), ("binance_perp", "XUSDT")]
    assert got == ["XUSDT"]


def test_fetch_refetches_empty_and_rate_limited(monkeypatch, tmp_path):
    fe = _mod("fetch")
    d = str(tmp_path)
    t0 = 1_800_000_000
    mk = lambda m, s: {"m": m, "s": s, "base": s[:1], "mult": 1, "fee": 0.0005, "bid": 1, "ask": 1, "qv": 1e6}
    uni = {"t0": t0, "t1": t0 + 180, "min_qvol": 100, "borrow": {},
           "markets": [mk("binance_perp", "AUSDT"), mk("binance_perp", "BUSDT"), mk("binance_perp", "CUSDT"),
                       mk("bybit_perp", "AUSDT")]}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))

    # A: rate limited mid-fetch -> written with err; B: empty; C: good
    def fake_bars(m, a0, a1, pace):
        if m["s"] == "AUSDT":
            fe.tapes.LAST_ERR[m["m"]] = "HTTP 429 https://fapi.binance.com/fapi/v1/klines 'Too many requests'"
            return {t0: (1.0, 5.0)}
        return {} if m["s"] == "BUSDT" else {t0: (1.0, 5.0), t0 + 60: (1.1, 5.0)}
    monkeypatch.setitem(fe.BARS, "binance", fake_bars)
    monkeypatch.setitem(fe.FUND, "binance", lambda m, a0, a1, pace: [])
    for s in ("AUSDT", "BUSDT", "CUSDT"):
        fe.fetch_market(mk("binance_perp", s), t0, t0 + 180, fe.Pacer(100), d)
    ok = {s: fe.done_ok(fe.fname(d, mk("binance_perp", s))) for s in ("AUSDT", "BUSDT", "CUSDT")}
    assert ok == {"AUSDT": False, "BUSDT": False, "CUSDT": True}
    got = []
    monkeypatch.setattr(fe, "fetch_market", lambda m, a0, a1, pace, out: got.append((m["m"], m["s"])) or (1, 3, 0))
    a = type("A", (), {"out": d, "add": "", "only": "binance_perp", "days": 14, "min_qvol": 100,
                       "rps": 3, "wait_log": ""})()
    fe.cmd_bars(a)
    # only binance_perp, and only the empty / rate-limited files are fetched again
    assert sorted(got) == [("binance_perp", "AUSDT"), ("binance_perp", "BUSDT")]


def test_verify_reprices_on_tapes(monkeypatch, tmp_path, capsys):
    import gzip as _gz
    ve = _mod("verify")
    d = str(tmp_path)
    t0 = 1_800_000_000
    mk = lambda m, s, fee: {"m": m, "s": s, "base": "EUL", "mult": 1, "fee": fee, "bid": 1, "ask": 1, "qv": 1e6}
    uni = {"t0": t0, "t1": t0 + 14 * 86400, "min_qvol": 1, "borrow": {},
           "markets": [mk("binance_perp", "EULUSDT", 0.0005), mk("binance_spot", "EULUSDT", 0.001),
                       mk("bitget_perp", "EULUSDT", 0.0006)]}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))
    # one spot spike seen against two perps (PS-same + PS-x): spot rich -> short spot (needs 2)
    rows = [["PS-same", 0, 0, 0.05, 0.06, 0.0, 2000, 30, 4.0, 1, 1e6, 0, "EUL binance_perp/binance_spot", 2, 100, 130],
            ["PS-x", 0, 0, 0.04, 0.05, 0.0, 5000, 30, 4.0, 1, 1e6, 0, "EUL bitget_perp/binance_spot", 2, 102, 132],
            ["PS-x", 0, 1, 0.03, 0.04, 0.0, 2000, 30, 4.0, 1, 1e6, 0, "ONDO bitget_perp/bitget_spot", 2, 9000, 9030]]
    with _gz.open(os.path.join(d, "t.jsonl.gz"), "wt") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    def fake(m, a, b):   # entry minute: spot bids at 1.05, perp asks at 1.00; exit: both at 1.00
        lvl = 1.05 if (m["m"].endswith("spot") and a < t0 + 120 * 60) else 1.0
        return [(a + 1, lvl, 1000.0, -1), (a + 2, lvl, 1000.0, 1)]
    monkeypatch.setattr(ve, "TAPE", {"binance": fake, "bitget": fake})
    monkeypatch.setattr(sys, "argv", ["verify.py", "--dir", d, "--trades", os.path.join(d, "t.jsonl.gz"), "--drop", "ONDO"])
    ve.main()
    out = capsys.readouterr().out
    assert "raw 2 trades" in out and "-> 1 spot events" in out          # PS-x duplicate folded into the PS-same event
    ln = [x for x in out.splitlines() if x.strip().startswith("EUL")][0]
    assert "binance_perp/binance_spot" in ln and "+4.88%" in ln           # ln(1.05) = 4.88% locked at entry
    assert "tape net  mean +4." in out


def test_verify_pairs_and_hedge(monkeypatch, tmp_path, capsys):
    import gzip as _gz
    ve = _mod("verify")
    d = str(tmp_path)
    t0 = 1_800_000_000
    mk = lambda m, fee: {"m": m, "s": "EULUSDT", "base": "EUL", "mult": 1, "fee": fee, "bid": 1, "ask": 1, "qv": 1e6}
    uni = {"t0": t0, "t1": t0 + 10 * 86400, "min_qvol": 1, "borrow": {},
           "markets": [mk("binance_perp", 0.0005), mk("binance_spot", 0.001), mk("bybit_perp", 0.00055)]}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))
    os.makedirs(os.path.join(d, "bars", "bybit_perp"))
    with _gz.open(os.path.join(d, "bars", "bybit_perp", "EULUSDT.json.gz"), "wt") as fh:   # -1%/d for 10 d
        json.dump({"c": [1.0] * 14400, "fund": [[t0 + 3600 * 8 * k, -0.01 / 3] for k in range(1, 31)]}, fh)
    rows = [["PS-same", 0, 0, 0.05, 0.06, 0.0, 2000, 30, 4.0, 1, 1e6, 0, "EUL binance_perp/binance_spot", 2, 100, 130],
            ["PS-x", 0, 0, 0.04, 0.05, 0.0, 2000, 30, 4.0, 1, 1e6, 0, "EUL bybit_perp/binance_spot", 2, 102, 132]]
    with _gz.open(os.path.join(d, "t.jsonl.gz"), "wt") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    def fake(m, a, b):
        lvl = 1.05 if (m["m"].endswith("spot") and a < t0 + 120 * 60) else 1.0
        return [(a + 1, lvl, 1000.0, -1), (a + 2, lvl, 1000.0, 1)]
    monkeypatch.setattr(ve, "TAPE", {"binance": fake})
    monkeypatch.setattr(sys, "argv", ["verify.py", "--dir", d, "--trades", os.path.join(d, "t.jsonl.gz"),
                                      "--pairs", "bybit_perp/binance_spot", "--hedge", "bybit_perp"])
    ve.main()
    out = capsys.readouterr().out
    assert "raw 1 trades" in out and "cheap:bar" in out                   # only the Bybit pair; Bybit leg on bars
    assert "-10.00% over window (30 prints) $   -20.0/d" in out           # $2k short pays 1%/d


def test_verify_drops_level_mismatch_and_bad_prints(monkeypatch, tmp_path, capsys):
    import gzip as _gz
    ve = _mod("verify")
    ve._BARS.clear()
    d = str(tmp_path)
    t0 = 1_800_000_000
    mk = lambda m, s, b: {"m": m, "s": s, "base": b, "mult": 1, "fee": 0.0005, "bid": 1, "ask": 1, "qv": 1e6}
    uni = {"t0": t0, "t1": t0 + 14 * 86400, "min_qvol": 1, "borrow": {},
           "markets": [mk("okx_perp", "QNT-USDT-SWAP", "QNT"), mk("binance_spot", "QNTUSDT", "QNT"),
                       mk("okx_perp", "EUL-USDT-SWAP", "EUL"), mk("binance_spot", "EULUSDT", "EUL")]}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))
    n = 14 * 1440
    for m, s, px in (("okx_perp", "QNT-USDT-SWAP", 28.0), ("binance_spot", "QNTUSDT", 100.0),
                     ("okx_perp", "EUL-USDT-SWAP", 1.0), ("binance_spot", "EULUSDT", 1.0)):
        os.makedirs(os.path.join(d, "bars", m), exist_ok=True)
        with _gz.open(os.path.join(d, "bars", m, s + ".json.gz"), "wt") as fh:
            json.dump({"c": [px] * n}, fh)
    rows = [["PS-same", 0, 0, 0.05, 0.055, 0.0, 500, 30, 4.0, 1, 1e6, 0, "QNT okx_perp/binance_spot", 2, 3000, 3030],
            ["PS-same", 0, 0, 0.05, 0.055, 0.0, 500, 30, 4.0, 1, 1e6, 0, "EUL okx_perp/binance_spot", 2, 4000, 4030]]
    with _gz.open(os.path.join(d, "t.jsonl.gz"), "wt") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    def fake(m, a, b):   # EUL okx prints at 3.6 vs its own bar close 1.0 = bad print / units
        px = 3.6 if m["s"].startswith("EUL-") else (28.0 if m["m"] == "okx_perp" else 100.0)
        return [(a + 1, px, 10.0, -1), (a + 2, px, 10.0, 1)]
    monkeypatch.setattr(ve, "TAPE", {"binance": fake, "okx": fake})
    monkeypatch.setattr(sys, "argv", ["verify.py", "--dir", d, "--trades", os.path.join(d, "t.jsonl.gz")])
    ve.main()
    out = capsys.readouterr().out
    assert "LEVEL okx_perp/binance_spot sat -127.3% apart" in out
    assert "BAD-PX" in out and "tape 3.6 vs bar 1" in out
    assert "LEVEL (pair > 25% apart over the prior 24 h, cross-venue only = different coins) 1 events" in out and "[QNT]" in out
    assert "events re-priced 0" in out


def test_verify_binance_perp_uses_archive_past_48h(tmp_path):
    import zipfile
    ve = _mod("verify")
    ve._DAY.clear()
    ve.ARCHIVE_DIR = str(tmp_path)
    t = 1_764_547_200          # 2025-12-01 00:00 UTC, far past 48 h
    with zipfile.ZipFile(os.path.join(str(tmp_path), "EULUSDT-aggTrades-2025-12-01.zip"), "w") as z:
        z.writestr("EULUSDT-aggTrades-2025-12-01.csv",
                   "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
                   f"1,10.0,2,1,1,{(t + 5) * 1000},true\n2,10.2,3,2,2,{(t + 30) * 1000},false\n"
                   f"3,11.0,1,3,3,{(t + 90) * 1000},false\n")
    tr = ve.tape_binance({"m": "binance_perp", "s": "EULUSDT"}, t, t + 60)
    assert tr == [(t + 5, 10.0, 2.0, -1), (t + 30, 10.2, 3.0, 1)]
    v = ve.side_vwap({"m": "binance_perp", "s": "EULUSDT"}, t)
    assert v[-1] == (10.0, 20.0) and abs(v[1][0] - 10.2) < 1e-9


def test_inventory_carry_variants(tmp_path, capsys, monkeypatch):
    import gzip as _gz
    inv = _mod("inventory")
    d = str(tmp_path)
    t0 = 1_800_000_000
    n = 14 * 1440
    mk = lambda m, s: {"m": m, "s": s, "base": "EUL", "fee": 0.001}
    uni = {"t0": t0, "t1": t0 + n * 60, "markets": [mk("bybit_perp", "EULUSDT"), mk("binance_spot", "EULUSDT"),
                                                     mk("okx_perp", "EUL-USDT-SWAP")]}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))
    fund_bb = [[t0 + 3600 * 8 * (k + 1), -0.01] for k in range(42)]       # -1% per 8 h = -42% over the window
    fund_ok = [[t0 + 3600 * 8 * (k + 1), -0.001] for k in range(42)]
    spot = [1.0] * (n // 2) + [1.1] * (n - n // 2)
    for m, s, rec in (("bybit_perp", "EULUSDT", {"c": [1.0] * n, "fund": fund_bb}),
                      ("okx_perp", "EUL-USDT-SWAP", {"c": [1.0] * n, "fund": fund_ok}),
                      ("binance_spot", "EULUSDT", {"c": spot})):
        os.makedirs(os.path.join(d, "bars", m), exist_ok=True)
        with _gz.open(os.path.join(d, "bars", m, s + ".json.gz"), "wt") as fh:
            json.dump(rec, fh)
    with _gz.open(os.path.join(d, "t.jsonl.gz"), "wt") as fh:
        fh.write(json.dumps(["PS-x", 0, 0, 0.05, 0.06, 0.0, 1400, 30, 4.0, 1, 1e6, 0,
                             "EUL bybit_perp/binance_spot", 2, 100, 130]) + "\n")
    monkeypatch.setattr(sys, "argv", ["inventory.py", "--dir", d, "--trades", os.path.join(d, "t.jsonl.gz")])
    inv.main()
    out = capsys.readouterr().out
    ln = [x for x in out.splitlines() if x.strip().startswith("EUL")][0]
    assert "  -42.0      |" in ln                 # A: -42% x $1,400 / 14 d
    assert "-4.2 okx_perp" in ln                  # B: OKX -4.2% x 1,400 / 14
    assert "+10.0 (" in ln                        # C: +10% spot x 1,400 / 14
    assert "TOTAL trades(bar) $+5/d" in out and "DONE" in out


def test_gatefill_spot_from_deals(tmp_path, monkeypatch):
    import contextlib
    import io as _io
    gf = _mod("gatefill")
    t0 = 1_800_000_000 // 3600 * 3600
    raw = "\n".join([f"{t0 + 5}.1,1,2.0,10,1", f"{t0 + 50}.2,2,2.2,5,2", f"{t0 + 20},3,2.1,1,1",
                     f"{t0 + 70},4,3.0,1,1", f"{t0 - 30},5,9.0,1,1"]).encode()
    buf = _io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as g:
        g.write(raw)
    monkeypatch.setattr(gf.urllib.request, "urlopen",
                        lambda req, timeout=0: contextlib.nullcontext(_io.BytesIO(buf.getvalue())))
    st, rows = gf.deals_bars("X_USDT", "202611", t0, t0 + 180)
    assert st == "ok" and rows == [(t0, 20.0 + 11.0 + 2.1, 2.2), (t0 + 60, 3.0, 3.0)]   # last trade = close
    d = str(tmp_path)
    _write(d, "gate_spot", "X_USDT", "X", t0, np.array([np.nan, np.nan, 3.0]), [0, 0, 30])
    json.dump({"t0": t0, "t1": t0 + 180, "markets": [{"m": "gate_spot", "s": "X_USDT", "base": "X", "qv": 1}]},
              open(os.path.join(d, "universe.json"), "w"))
    monkeypatch.setattr(gf, "calibrate", lambda spot, **k: (0, "base" if spot else "contracts"))
    monkeypatch.setattr(gf, "download", lambda *a, **k: ("HTTP 404", []))
    gf.cmd_fill(type("A", (), {"dir": d, "only": ""})())
    sp = json.load(gzip.open(os.path.join(d, "bars", "gate_spot", "X_USDT.json.gz"), "rt"))
    assert sp["c"] == [2.2, 3.0, 3.0] and sp["q"][:2] == [33.1, 3.0]


def test_verify_borrow_file_and_perp_leg_split(monkeypatch, tmp_path, capsys):
    import gzip as _gz
    ve = _mod("verify")
    d = str(tmp_path)
    t0 = 1_800_000_000
    mk = lambda m, fee: {"m": m, "s": "EULUSDT", "base": "EUL", "mult": 1, "fee": fee, "bid": 1, "ask": 1, "qv": 1e6}
    uni = {"t0": t0, "t1": t0 + 14 * 86400, "min_qvol": 1, "borrow": {},
           "markets": [mk("binance_spot", 0.001), mk("bitget_perp", 0.0006)]}
    json.dump(uni, open(os.path.join(d, "universe.json"), "w"))
    with _gz.open(os.path.join(d, "t.jsonl.gz"), "wt") as fh:
        fh.write(json.dumps(["PS-x", 0, 0, 0.04, 0.05, 0.0, 2000, 30, 4.0, 1, 1e6, 0, "EUL bitget_perp/binance_spot", 2, 100, 130]) + "\n")
    # 48%/day from the history row before entry (30 min hold = 1.00% borrow); the later row must not be used
    json.dump({"assets": {"EUL": {"hist": [[(t0 - 86400) * 1000, 0.48], [(t0 + 9 * 86400) * 1000, 9.0]],
                                  "borrowable": True, "pool": 1000.0, "price": 2.0}}}, open(os.path.join(d, "b.json"), "w"))

    def fake(m, a, b):
        lvl = 1.05 if (m["m"].endswith("spot") and a < t0 + 120 * 60) else 1.0
        return [(a + 1, lvl, 1000.0, -1), (a + 2, lvl, 1000.0, 1)]
    monkeypatch.setattr(ve, "TAPE", {"binance": fake, "bitget": fake})
    monkeypatch.setattr(sys, "argv", ["verify.py", "--dir", d, "--trades", os.path.join(d, "t.jsonl.gz"),
                                      "--borrow-file", os.path.join(d, "b.json")])
    ve.main()
    out = capsys.readouterr().out
    ln = [x for x in out.splitlines() if x.strip().startswith("EUL") and "bitget_perp" in x][0]
    assert "+3.56%" in ln                                   # 4.88 - 0.32 fees - 1.00 borrow
    assert "by long/perp leg" in out and "bitget_perp n1" in out
    assert "rate used 48.000%/d, borrowable True, platform pool $2,000" in out


def test_binborrow_writes_rates(monkeypatch, tmp_path, capsys):
    bb = _mod("binborrow")

    def fake(path, params=None, signed=True, key="", secret=""):
        if signed:
            assert key == "k" and secret == "s"
        return {
            "/api/v3/time": {"serverTime": 0},
            "/sapi/v1/margin/allAssets": [{"assetName": "EUL", "isBorrowable": True}],
            "/sapi/v1/margin/available-inventory": {"assets": {"EUL": "5000"}},
            "/sapi/v1/margin/next-hourly-interest-rate": [{"asset": "EUL", "nextHourlyInterestRate": "0.0001"}],
            "/api/v3/ticker/price": [{"symbol": "EULUSDT", "price": "2"}],
            "/sapi/v1/margin/crossMarginData": [{"vipLevel": 0, "coin": "EUL", "borrowable": True, "dailyInterest": "0.002", "borrowLimit": "900"}],
            "/sapi/v1/margin/maxBorrowable": {"amount": "0", "borrowLimit": "900"},
            "/sapi/v1/margin/interestRateHistory": [{"asset": "EUL", "dailyInterestRate": "0.003", "timestamp": 1}],
        }.get(path), ""
    monkeypatch.setattr(bb, "call", fake)
    monkeypatch.setenv("BINANCE_KEY", "k")
    monkeypatch.setenv("BINANCE_SECRET", "s")
    out = os.path.join(str(tmp_path), "b.json")
    monkeypatch.setattr(sys, "argv", ["binborrow.py", "--assets", "EUL", "--out", out])
    bb.main()
    rec = json.load(open(out))["assets"]["EUL"]
    assert rec["hist"] == [[1, 0.003]] and rec["daily_now"] == 0.002 and abs(rec["next_daily"] - 0.0024) < 1e-12
    assert rec["pool"] == 5000 and rec["acct_limit"] == 900 and "10,000" in capsys.readouterr().out


def test_binborrow_strips_key_and_hides_errors(monkeypatch):
    bb = _mod("binborrow")
    seen = {}

    def boom(req, timeout=0):
        seen["key"] = req.headers.get("X-mbx-apikey")
        raise UnicodeEncodeError("latin-1", "SECRETKEY ", 9, 10, "x")
    monkeypatch.setattr(bb.urllib.request, "urlopen", boom)
    data, err = bb.call("/x", signed=False, key="ABC")
    assert data is None and "SECRETKEY" not in err and "UnicodeEncodeError" in err
    calls = []
    monkeypatch.setattr(bb, "call", lambda path, params=None, signed=True, key="", secret="": (calls.append(key), (None, "HTTP 401")))
    monkeypatch.setenv("BINANCE_KEY", "AbC123  ")
    monkeypatch.setenv("BINANCE_SECRET", "s3 ")
    monkeypatch.setattr(sys, "argv", ["binborrow.py", "--assets", "EUL"])
    import pytest
    with pytest.raises(SystemExit):
        bb.main()
    assert "AbC123" in calls and all(" " not in c for c in calls)


def test_poollog_round_and_summary(monkeypatch, tmp_path):
    pl = _mod("poollog")
    urls = {
        "https://api.binance.com/api/v3/ticker/bookTicker": [
            {"symbol": "EULUSDT", "bidPrice": "10.5", "askPrice": "10.6"},
            {"symbol": "PEPEUSDT", "bidPrice": "0.0000105", "askPrice": "0.0000106"},
            {"symbol": "QNTUSDT", "bidPrice": "100", "askPrice": "101"},
            {"symbol": "BTCUSDT", "bidPrice": "100000", "askPrice": "100001"}],
        "https://api.bybit.com/v5/market/tickers?category=linear": {"result": {"list": [
            {"symbol": "EULUSDT", "bid1Price": "9.9", "ask1Price": "10.0", "lastPrice": "9.95"},
            {"symbol": "1000PEPEUSDT", "bid1Price": "0.0099", "ask1Price": "0.01", "lastPrice": "0.01"},
            {"symbol": "BTCUSDT", "bid1Price": "100000", "ask1Price": "100001", "lastPrice": "100000"}]}},
        "https://api.gateio.ws/api/v4/futures/usdt/tickers": [
            {"contract": "QNT_USDT", "highest_bid": "30", "lowest_ask": "30.1", "last": "30"}],
        "https://contract.mexc.com/api/v1/contract/ticker": {"data": [
            {"symbol": "EUL_USDT", "bid1": 10.1, "ask1": 10.2, "lastPrice": 10.15}]},
    }
    monkeypatch.setattr(pl, "get", lambda url: urls.get(url))
    pool = {"EUL": "1000", "PEPE": "0", "QNT": "50"}

    def fake(path, params=None, signed=True, key="", secret=""):
        return {
            "/sapi/v1/margin/allAssets": [{"assetName": c, "isBorrowable": True} for c in ("EUL", "PEPE", "QNT", "BTC")],
            "/sapi/v1/margin/available-inventory": {"assets": dict(pool)},
            "/sapi/v1/margin/next-hourly-interest-rate": [{"asset": "EUL", "nextHourlyInterestRate": "0.0001"},
                                                          {"asset": "PEPE", "nextHourlyInterestRate": "0.0002"}],
        }.get(path), ""
    monkeypatch.setattr(pl, "call", fake)

    class A:
        log_min, rate_min, level = 0.01, 0.02, 0.25
    h, rows = pl.one_round("k", "s", {}, A)
    by = {r["c"]: r for r in rows}
    assert h["perps"] == {"bybit": 3, "gate": 1, "mexc": 1} and h["pool_ok"]
    assert by["EUL"]["bv"] == "bybit" and abs(by["EUL"]["best"] - 0.05) < 1e-6
    assert abs(by["EUL"]["prem"]["mexc"] - (10.5 / 10.2 - 1)) < 1e-5 and by["EUL"]["pool_usd"] == 10500
    assert abs(by["PEPE"]["best"] - 0.05) < 1e-6 and by["PEPE"]["pool_usd"] == 0  # 1000PEPE divided back
    assert by["QNT"]["best"] > 2 and "rate_d" not in by["QNT"] and "BTC" not in by  # LEVEL: no rate fetched
    assert abs(by["EUL"]["rate_d"] - 0.0024) < 1e-12
    log = os.path.join(str(tmp_path), "p.jsonl")
    with open(log, "w") as fh:
        for k in range(3):
            fh.write(json.dumps(dict(h, t=1000 + 300 * k)) + "\n")
            for r in rows:
                if k == 2 and r["c"] == "EUL":
                    continue
                fh.write(json.dumps(dict(r, t=1000 + 300 * k)) + "\n")
    out = pl.summarise(log, trade=2000)
    line3 = [ln for ln in out.splitlines() if ln.startswith(">= 3%")][0]
    # EUL (pool $10.5k) + PEPE (pool 0): 2 episodes on 2 coins, 1 with pool >= $2k
    assert " 2 " in line3 and "1/2 50%" in line3 and "QNT" in out and "SUMMARY DONE" in out


def test_hlcheck_offline(tmp_path, monkeypatch, capsys):
    import importlib.util
    import sys as _sys
    spec = importlib.util.spec_from_file_location("hlcheck", "research/basisrev/hlcheck.py")
    hl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hl)
    sm = [{"tokens": [{"index": 0, "name": "USDC"}, {"index": 1, "name": "HYPE"}, {"index": 2, "name": "UBTC"},
                      {"index": 3, "name": "PURR"}],
           "universe": [{"name": "@107", "tokens": [1, 0]}, {"name": "@142", "tokens": [2, 0]},
                        {"name": "PURR/USDC", "tokens": [3, 0]}]},
          [{"midPx": "40.0", "dayNtlVlm": "5e6"}, {"midPx": "100000", "dayNtlVlm": "1e6"}, {"midPx": "0.2", "dayNtlVlm": "5e4"}]]
    pm = [{"universe": [{"name": "HYPE"}, {"name": "BTC"}, {"name": "VANA"}]},
          [{"midPx": "40.4", "funding": "0.0000125", "dayNtlVlm": "1e8"},
           {"midPx": "100000", "funding": "0.00001", "dayNtlVlm": "1e9"}, {"midPx": "5", "dayNtlVlm": "1e6"}]]

    def fake_post(body, tries=4):
        if body["type"] == "spotMetaAndAssetCtxs":
            return sm
        if body["type"] == "metaAndAssetCtxs":
            return pm
        coin = body["req"]["coin"]
        px = {"@107": 41.6, "HYPE": 40.0, "@142": 100.0, "BTC": 100.0}[coin]
        return [{"t": 1000 * i, "c": str(px if i % 2 else 40.0 if coin in ("@107", "HYPE") else 100.0), "v": "10"}
                for i in range(10)]

    monkeypatch.setattr(hl, "post", fake_post)
    monkeypatch.setattr(hl, "get", lambda url: {"data": [
        {"chain": "Hyperliquid L1", "project": "hyperlend", "symbol": "HYPE", "tvlUsd": 1e6, "totalBorrowUsd": 5e5},
        {"chain": "Ethereum", "project": "aave-v3", "symbol": "VANA", "tvlUsd": 1e6}]})
    monkeypatch.setattr(_sys, "argv", ["hlcheck", "--out", str(tmp_path), "--coins", "VANA,HYPE"])
    hl.main()
    out = capsys.readouterr().out
    assert "HLCHECK DONE" in out
    assert "VANA     no        yes" in out          # perp only, no HL spot
    assert "HYPE     yes @107" in out
    pairs = json.load(open(tmp_path / "pairs.json"))
    btc = [p for p in pairs if p["base"] == "UBTC"][0]
    assert btc["perp"] == "BTC" and abs(btc["gap"]) < 1e-9
    hist = json.load(open(tmp_path / "hist.json"))
    assert hist["@107|1h"]["a3"] == 5 and hist["@107|1h"]["max"] > 0.039
    assert (tmp_path / "candles" / "at107_1h.json").exists()
