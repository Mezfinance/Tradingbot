"""Offline check of research/flushfade/fundticks.py: fake archive trades with a 1% drop 1.5 s after each negative-
funding settlement; fetch -> report must show the fade from 'first'/+1s winning and from +2s flat, plus section E."""
import gzip
import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import fundticks as K  # noqa: E402

T0 = 1_760_000_000 // 28800 * 28800
HEAD = "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional\n"


def test_fetch_and_report(tmp_path, capsys, monkeypatch):
    d = tmp_path
    (d / "bars").mkdir()
    sets = [T0 + 28800 * i for i in range(1, 41)]
    rows = []
    for k in range(0, 28800 * 41 // 60):
        t = T0 + k * 60
        nxt = min((s for s in sets if s > t - 60), default=None)
        px = 101.0 if nxt is not None and 0 <= nxt - t <= 900 else 100.0  # up into T (bar at T still 101)
        rows.append((t, px, px, px, px, 500000.0))
    with gzip.open(d / "bars" / "XUSDT.csv.gz", "wt") as f:
        for r in rows:
            f.write("%d,%.10g,%.10g,%.10g,%.10g,%.6g\n" % r)
    json.dump({"XUSDT": [[t, -0.01] for t in sets]}, open(d / "funding.json", "w"))
    json.dump([{"symbol": "XUSDT"}], open(d / "universe.json", "w"))

    def fake_open(sym, day, timeout=120):
        out = [HEAD]
        for T in sets:
            if K.day(T) != day:
                continue
            for ts, side, p in ((T - 30, "Buy", 101.0), (T - 0.5, "Buy", 101.0), (T + 0.2, "Sell", 101.0),
                                (T + 1.5, "Sell", 100.0), (T + 30, "Sell", 100.0), (T + 400, "Buy", 100.0)):
                out.append(f"{ts:.4f},{sym},{side},10,{p},PlusTick,x,1,10,{10 * p}\n")
        return io.StringIO("".join(out))

    monkeypatch.setattr(K, "open_day", fake_open)
    assert K.main(["fetch", "--dir", str(d), "--thr", "0.5", "--rps", "1000"]) == 0
    tk = json.load(open(d / "ticks.json"))
    assert len(tk) == 40
    capsys.readouterr()
    assert K.main(["report", "--dir", str(d), "--thr", "0.5"]) == 0
    out = capsys.readouterr().out
    assert "40 settlements" in out
    assert "within 0.1% for 40/40" in out
    grid = out.split("=== B")[1].split("=== C")[0]
    first = [l for l in grid.splitlines() if "in first out +  60s" in l and ">= 0.5" in l][0]
    late = [l for l in grid.splitlines() if "in   +2s out +  60s" in l and ">= 0.5" in l][0]
    assert "win 100%" in first and "win   0%" in late
    e = out.split("=== E")[1].split("=== D")[0]
    row = [l for l in e.splitlines() if "in T-15m flip T+1s out T+ 60s" in l and ">= 0.5" in l][0]
    assert "BOTH" in row and "win 100%" in row  # +1% run-up... bar at T-15 is 101 -> leg1 = funding only
