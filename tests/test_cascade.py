"""Offline check of research/flushfade/cascade.py: 50 coins + BTC/ETH on synthetic bars, three market-wide dumps
(every coin -6% over 10 min, then +3% over the next hour). events must find 3 windows; study must buy the dumped
basket after each and win at hold 60."""
import gzip
import json
import os
import sys

HERE = os.path.join(os.path.dirname(__file__), "..", "research", "flushfade")
sys.path.insert(0, HERE)
import cascade as C  # noqa: E402

T0 = 1_760_000_000 // 3600 * 3600
DUMPS = [T0 + 86400 * k + 12 * 3600 for k in (2, 9, 20)]
SYMS = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(50)]


def px(t):
    p = 100.0
    for d in DUMPS:
        if d - 600 <= t < d:
            p *= 1 - 0.06 * (t - (d - 600)) / 600
        elif d <= t < d + 3600:
            p *= 0.94 * (1 + 0.03 * (t - d) / 3600)
        elif t >= d + 3600:
            p *= 0.94 * 1.03
    return p


def test_cascade(tmp_path, capsys):
    d, ff = tmp_path / "cs", tmp_path / "ff"
    (d / "b5").mkdir(parents=True)
    ff.mkdir()
    json.dump([{"symbol": s, "turn24h": 1e8, "launch": 0} for s in SYMS], open(d / "universe.json", "w"))
    end = T0 + 30 * 86400
    for s in SYMS:
        with gzip.open(d / "b5" / (s + ".csv.gz"), "wt") as f:
            for t in range(T0, end, 300):
                f.write("%d,%.10g,%.6g\n" % (t, px(t + 299), 1e6))
    json.dump({s: {"mid": 100, "half_spread": 0.0003, "depth_bid": 2e5, "depth_ask": 2e5} for s in SYMS},
              open(ff / "books.json", "w"))
    assert C.main(["events", "--dir", str(d)]) == 0
    out = capsys.readouterr().out
    wins = json.load(open(d / "windows.json"))
    assert len(wins) == 3, out
    (d / "win").mkdir()
    for w in wins:  # what `win` would fetch: 1m bars of every coin
        s0, s1 = w["t_first"] - 3600, w["t_last"] + 300 * 60
        bars = {s: [[t, px(t), px(t + 59), 1e5] for t in range(s0 - s0 % 60, s1, 60)] for s in SYMS}
        with gzip.open(d / "win" / f"W{w['id']}.json.gz", "wt") as f:
            json.dump({"w": w, "bars": bars}, f)
    assert C.main(["study", "--dir", str(d), "--ff", str(ff), "--days", "30"]) == 0
    out = capsys.readouterr().out
    row = [l for l in out.split("=== GRID")[1].split("D 3% B 40%")[1].splitlines() if "DUMPED  hold  60m" in l][0]
    assert "n   3" in row and "win 100%" in row, row
    assert "=== CAPACITY" in out and "your accounts" in out
    # `all` chains every stage; with every file already there nothing is fetched
    assert C.main(["all", "--dir", str(d), "--ff", str(ff), "--days", "30"]) == 0
    out = capsys.readouterr().out
    assert "== study" in out and "all done" in out, out
    assert "=== GRID" in open(d / "cascade.txt").read()
    assert "events done" in open(d / "events.txt").read()


def test_meme_base():
    import cascade as C
    assert C.meme_base("1000PEPEUSDT") == "PEPE" and C.meme_base("SHIB1000USDT") == "SHIB"
    assert C.meme_base("1000000MOGUSDT") == "MOG" and C.is_meme("WIFUSDT") and not C.is_meme("BTCUSDT")


def test_breadth_core_only():
    import cascade as C
    M = 60
    syms = [f"C{i}USDT" for i in range(C.MIN_COINS)] + ["WIFUSDT"]
    bars = {}
    for s in syms:
        drop = s == "WIFUSDT" or s in syms[:5]  # the extra meme + 5 core coins dump 6%
        bars[s] = [(t, 1.0, (0.94 if (drop and t >= 30 * M) else 1.0), 1.0) for t in range(0, 40 * M, M)]
    core = set(syms[:-1])
    b = 100.0 * 6 / len(syms) - 0.01  # breadth counting WIF would just clear this, core-only stays below
    assert C.triggers(bars, 3, b) is not None
    assert C.triggers(bars, 3, b, core) is None
    t, share, nv, dumped, rs = C.triggers(bars, 3, 100.0 * 5 / len(core) - 0.01, core)
    assert nv == len(core) and "WIFUSDT" in dumped and "WIFUSDT" in rs
