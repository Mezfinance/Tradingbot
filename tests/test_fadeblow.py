import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import fadeblow  # noqa: E402


def _xv(tmp, rows):
    """rows = [(sym, T, f, {minute: price})] -> xv_bybit.json with 1m opens + turnover around T."""
    st = {"funding": {}, "bars": {}}
    for sym, T, f, px in rows:
        st["funding"].setdefault(sym, []).extend([[T - 4 * 3600, -0.001], [T, f]])
        bars = []
        for m in range(-125, 20):
            bars.append([T + m * 60, px.get(m, px.get(0, 1.0) if m < 0 else None) or 1.0, 50_000.0])
        for m, p in px.items():
            bars = [b for b in bars if b[0] != T + m * 60] + [[T + m * 60, p, 50_000.0]]
        st["bars"][f"{sym}|{T}"] = sorted(bars)
    (tmp / "xv_bybit.json").write_text(json.dumps(st))
    (tmp / "flush.py").write_text(open(os.path.join(os.path.dirname(__file__), "..", "research", "flushfade",
                                                    "flush.py")).read())


def test_path_exit_gap_fills_past_stop():
    path = [(1, 1.02, 1.02), (2, 1.15, 1.15)]
    assert abs(fadeblow.path_exit(path, 1.0, -1, 8, 0.0) - 1.15) < 1e-12          # short, gapped to +15%
    assert abs(fadeblow.path_exit([(1, 1.09, 1.0)], 1.0, -1, 8, 0.0) - 1.08) < 1e-12  # wick: fills at the level
    assert fadeblow.path_exit([(1, 1.05, 1.05)], 1.0, -1, 8, 0.0) is None
    assert fadeblow.cap_liq(-0.6, 3) == -(1 / 3 - fadeblow.MM)


def test_blow_report_runs_and_leverage_scales(tmp_path, capsys):
    T0 = 1_760_000_000 - 1_760_000_000 % 3600
    rows = []
    for k in range(40):
        T = T0 + k * 4 * 3600
        squeeze = k % 10 == 3
        px = {0: 1.0, 15: 1.20 if squeeze else 0.985}
        if squeeze:
            px.update({1: 1.0, 2: 1.20})                   # gaps past the 8% stop in minute 2
        rows.append((f"C{k}USDT", T, -0.008, px))
    _xv(tmp_path, rows)
    rc = fadeblow.main(["--xv-dir", str(tmp_path), "--venues", "bybit", "--boot", "20", "--horizon-d", "10"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "HISTORY" in out and "RESAMPLED" in out and "P(ruin)" in out
    a = fadeblow.main.__wrapped__ if hasattr(fadeblow.main, "__wrapped__") else None
    assert a is None
    import argparse
    ns = argparse.Namespace(xv_dir=str(tmp_path), venues="bybit", sides=("short",), thr=0.5, cap=5000, exit=900,
                            stop=8.0, slip=0.0, use=0.9, min_n=200, halt=0.10, start=1500, ruin=0.1)
    evs = fadeblow.xv_events(ns, {})
    assert sum(e["stopped"] for e in evs) == 4
    B = fadeblow.group_batches(evs)
    r1, r3 = fadeblow.simulate(B, ns, 1), fadeblow.simulate(B, ns, 3)
    assert r3["worst"][0] < r1["worst"][0] * 2.5            # 3x hits ~3x harder per squeeze batch
    assert r1["worst"][0] < -0.15                          # 0.9 x -20% gap, not -8%
