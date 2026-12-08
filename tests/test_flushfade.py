"""Offline checks of research/flushfade/flush.py (alt flush fades): signal crossing, trade maths, one position
per coin, and the study end to end on synthetic bars. No network."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import flush as F  # noqa: E402

T0 = 1_760_000_040 // 60 * 60


def _bars(n, flush_at=(), depth=0.05, rev=0.03):
    out, px = [], 100.0
    for i in range(n):
        t = T0 + i * 60
        o = px
        if i in flush_at:
            px = px * (1 - depth)
            tv = 50000.0
        elif i - 1 in flush_at:
            px = px * (1 + rev)
            tv = 20000.0
        else:
            tv = 5000.0
        out.append((t, o, max(o, px), min(o, px), px, tv))
    return out


class A:
    fee, min_half_spread, turn_cap, book_mult = 0.00055, 0.0002, 0.02, 2.0


def test_signal_crosses_once_and_long_fade_profits():
    bars = _bars(400, flush_at={200})
    sig, t, o = F.find_signals(bars, [1, 3], [0.02, 0.03], "FOO")
    k1 = [s for s in sig if s["k"] == 1 and s["r"] < 0]
    assert len(k1) == 1 and k1[0]["xs"] == [0.02, 0.03] and k1[0]["vr"] > 5
    F.attach_exits(sig, t, o, [5])
    rs = F.run_cell(sig, {}, 1, 0.03, 3, 1, 5, 10000, A)
    assert len(rs) == 1
    assert abs(rs[0]["gross"] - 0.03) < 1e-9  # entry at the flushed open, exit after the +3% rebound minute
    assert rs[0]["net"] < rs[0]["gross"]


def test_one_position_per_coin_and_study(tmp_path, capsys):
    d = tmp_path / "ff"
    (d / "bars").mkdir(parents=True)
    flushes = set(range(300, 20000, 97))
    rows = _bars(21000, flush_at=flushes)
    F.write_bars(str(d / "bars" / "FOOUSDT.csv.gz"), rows)
    F.write_bars(str(d / "bars" / "BARUSDT.csv.gz"), _bars(21000, flush_at=set(range(350, 20000, 131))))
    F.write_bars(str(d / "bars" / "BTCUSDT.csv.gz"), _bars(21000))
    assert F.read_bars(str(d / "bars" / "FOOUSDT.csv.gz"))[5] == rows[5]
    json.dump([{"symbol": s, "turn24h": 3e6, "launch": 0} for s in ("BTCUSDT", "FOOUSDT", "BARUSDT")],
              open(d / "universe.json", "w"))
    assert F.main(["study", "--dir", str(d), "--min-n", "5", "--ks", "1", "--holds", "1,5"]) == 0
    out = capsys.readouterr().out
    assert "WALK-FORWARD WINNER" in out and "k1 down" in out and "worst 10" in out


def test_cost_book_walk():
    b = {"half_spread": 0.0005, "depth_ask": 20000, "depth_bid": 10000}
    c = F.cost_side(5000, 1e6, b, A, side=1)  # depth 20k / 2 = 10k -> 0.25% x 0.5
    assert abs(c - (0.00055 + 0.0005 + 0.00125)) < 1e-12
    assert F.cost_side(5000, 1e6, b, A, side=-1) > c  # bid side thinner
