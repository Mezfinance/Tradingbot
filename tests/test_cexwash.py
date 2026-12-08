"""Offline tests for research/cexwash (tape adapters parse venue payloads; rhythm finds a clock bot, not noise)."""
import gzip
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "cexwash"))
import rhythm  # noqa: E402
import tapes  # noqa: E402


def _rec(trades, v="gate_spot", bid=None, ask=None):
    trades = sorted(trades)
    return {"v": v, "s": "X_USDT", "usd": 1.0, "bid": bid, "ask": ask, "fee": 0.001, "qv_usd": 1e5,
            "t": [x[0] for x in trades], "side": [x[1] for x in trades], "p": [x[2] for x in trades], "q": [x[3] for x in trades]}


def _clock_tape(seed=1, n=400, period=5.0, bump=0.002):
    rng = random.Random(seed)
    tr, p, t = [], 1.0, 0.0
    for i in range(n):            # bot: a buy of 100 every `period` s that lifts the price by `bump`
        t += period
        p *= 1 + bump
        tr.append((int(t * 1000), 1, p, 100.0))
        for _ in range(2):        # noise: small random prints in between at the same price
            tn = t + rng.uniform(0.3, period - 0.3)
            tr.append((int(tn * 1000), rng.choice([1, -1]), p, rng.uniform(1, 50)))
    return tr


def _noise_tape(seed=2, n=1200):
    rng = random.Random(seed)
    tr, t, p = [], 0.0, 1.0
    for _ in range(n):
        t += rng.expovariate(0.5)
        p *= 1 + rng.gauss(0, 0.001)
        tr.append((int(t * 1000), rng.choice([1, -1]), p, rng.uniform(1, 100)))
    return tr


def test_events_merge_same_ms_same_side():
    ev = rhythm.events(_rec([(1000, 1, 1.0, 2.0), (1000, 1, 1.01, 3.0), (1000, -1, 0.99, 1.0), (2000, 1, 1.0, 1.0)]))
    b = [e for e in ev if e[1] == 1 and e[0] == 1000][0]
    assert len(ev) == 3 and b[4] == 5.0 and b[3] == 1.01


def test_clock_bot_found_and_beats_shuffle():
    r = rhythm.analyse(_rec(_clock_tape(), bid=0.9999, ask=1.0001), [1, 5], 0.2, random.Random(0))
    c = r["rules"]["clock4 size"]
    assert c["n"] > 100 and c["hit"] > 0.95
    assert c["mv"][1][1] > 5           # the predicted buy lifts the mid (20 bps a print)
    assert r["size_share"] > 0.3


def test_noise_has_few_fires_and_no_lift():
    r = rhythm.analyse(_rec(_noise_tape()), [1, 5], 0.2, random.Random(0))
    c = r["rules"]["clock4"]
    assert c["n"] < 30
    if c["n"]:
        assert c["hit"] < 0.6


def test_report_runs(tmp_path, capsys):
    p = tmp_path / "t.jsonl.gz"
    with gzip.open(p, "wt") as fh:
        fh.write(json.dumps(_rec(_clock_tape(), bid=0.9999, ask=1.0001)) + "\n")
        fh.write(json.dumps(_rec(_noise_tape(), v="bybit_perp")) + "\n")
    sys.argv = ["rhythm", str(p), "--holds", "1,5"]
    rhythm.main()
    out = capsys.readouterr().out
    assert "UNIVERSE" in out and "gate_spot" in out and "$/DAY SCREEN" in out


def test_adapters_parse(monkeypatch):
    payloads = {
        "api.binance.com/api/v3/trades": [{"id": 1, "price": "1.5", "qty": "2", "time": 1700000000000, "isBuyerMaker": True}],
        "api.bybit.com/v5/market/recent-trade": {"result": {"list": [{"price": "1.5", "size": "2", "side": "Buy", "time": "1700000000000"}]}},
        "www.okx.com/api/v5/market/trades": {"data": [{"px": "1.5", "sz": "2", "side": "sell", "ts": "1700000000000"}]},
        "api.gateio.ws/api/v4/spot/trades": [{"create_time_ms": "1700000000000.123", "side": "buy", "amount": "2", "price": "1.5"}],
        "api.gateio.ws/api/v4/futures/usdt/trades": [{"create_time": 1700000000, "create_time_ms": 1700000000.0, "size": -3, "price": "1.5"}],
        "api.bitget.com/api/v2/spot/market/fills": {"data": [{"ts": "1700000000000", "side": "Buy", "price": "1.5", "size": "2"}]},
        "api.kucoin.com/api/v1/market/histories": {"data": [{"time": 1700000000000000000, "side": "sell", "price": "1.5", "size": "2"}]},
        "contract.mexc.com/api/v1/contract/deals": {"data": [{"p": 1.5, "v": 4, "T": 2, "t": 1700000000000}]},
        "api.upbit.com/v1/trades/ticks": [{"timestamp": 1700000000000, "ask_bid": "BID", "trade_price": 1.5, "trade_volume": 2}],
        "api.exchange.coinbase.com/products": [{"time": "2023-11-14T22:13:20.000Z", "side": "sell", "price": "1.5", "size": "2"}],
        "api.kraken.com/0/public/Trades": {"result": {"X": [["1.5", "2", 1700000000.0, "s", "m", "", 1]], "last": "1"}},
        "api.huobi.pro/market/history/trade": {"data": [{"data": [{"ts": 1700000000000, "direction": "buy", "price": 1.5, "amount": 2}]}]},
    }

    def fake_get(url, params=None, post=None, tag="?", tries=3):
        for k, v in payloads.items():
            if k in url:
                return v
        return None
    monkeypatch.setattr(tapes, "get", fake_get)
    m = {"s": "X", "mult": 0.5}
    exp = {"binance_spot": -1, "bybit_spot": 1, "okx_spot": -1, "gate_spot": 1, "gate_perp": -1, "bitget_spot": 1,
           "kucoin_spot": -1, "mexc_perp": -1, "upbit_spot": 1, "coinbase_spot": 1, "kraken_spot": -1, "htx_spot": 1}
    for name, side in exp.items():
        tr = tapes.REG[name].trades(m)
        assert len(tr) == 1, name
        ts, sd, p, q = tr[0]
        assert ts == 1700000000000 and sd == side and p == 1.5, (name, tr)
    assert tapes.REG["gate_perp"].trades(m)[0][3] == 1.5       # |size| x quanto multiplier
    assert tapes.REG["mexc_perp"].trades(m)[0][3] == 2.0


def test_gate_perp_ms_from_seconds(monkeypatch):
    monkeypatch.setattr(tapes, "get", lambda *a, **k: [{"create_time_ms": 1796685189.123, "size": 2, "price": "1"}])
    assert tapes.REG["gate_perp"].trades({"s": "X", "mult": 1.0})[0][0] == 1796685189123


def test_rhythm_skips_second_stamps(tmp_path, capsys):
    rec = _rec(_clock_tape(), bid=0.9999, ask=1.0001)
    bad = dict(rec, v="gate_perp", t=[x // 1000 + 1700000000 for x in rec["t"]])
    p1, p2 = tmp_path / "a.jsonl.gz", tmp_path / "b.jsonl.gz"
    with gzip.open(p1, "wt") as fh:
        fh.write(json.dumps(bad) + "\n")
    with gzip.open(p2, "wt") as fh:
        fh.write(json.dumps(dict(rec, v="gate_perp")) + "\n")
    sys.argv = ["rhythm", str(p1), str(p2), "--holds", "1,5"]
    rhythm.main()
    out = capsys.readouterr().out
    assert "skipped 1 records" in out and "analysed 1" in out and "gate_perp" in out


def test_recheck_reprices_with_live_spread(tmp_path, monkeypatch, capsys):
    import recheck
    r = rhythm.analyse(_rec(_clock_tape(), bid=0.99995, ask=1.00005), [1, 5], 0.2, random.Random(0))
    r["v"], r["s"] = "gate_spot", "X_USDT"
    p = tmp_path / "rows.jsonl"
    p.write_text(json.dumps(r, default=str) + "\n")
    # live book: 100 bps wide -> the 5 s rule (mv ~40 bps) must stop passing
    monkeypatch.setattr(recheck, "get", lambda *a, **k: {"bids": [["0.995", "100"]], "asks": [["1.005", "100"]]})
    monkeypatch.setattr(recheck.time, "sleep", lambda s: None)
    sys.argv = ["recheck", str(p), "--samples", "2", "--gap", "0"]
    recheck.main()
    out = capsys.readouterr().out
    assert "1 pass the screen" in out and "(0 still pass)" in out
