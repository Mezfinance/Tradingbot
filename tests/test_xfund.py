"""Offline check of research/carry/xfund.py: coin AAA pays longs 1%/8 h on venue bybit and 0 on gate for 5 days,
then both go to 0; CARRY 2% must open long bybit / short gate, earn ~3%/d of funding and close when it cools.
Coin BBB has the same rate on both venues (no spread, no trade)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "carry"))
import xfund as XF  # noqa: E402

T0 = 1_760_000_000 // 28800 * 28800
SETS = [T0 + 28800 * i for i in range(0, 40)]


def rate(v, s, t):
    if s.startswith("BBB"):
        return -0.01
    hot = SETS[3] <= t <= SETS[18]
    return -0.01 if (v == "bybit" and hot) else 0.0


def fake(v):
    class F:
        def universe(self):
            return [("AAAUSDT" if v == "bybit" else "AAA_USDT", 5e7), ("BBBUSDT" if v == "bybit" else "BBB_USDT", 5e7)]

        def funding(self, s, t0):
            return [(t, rate(v, s, t)) for t in SETS]

        def bars(self, s, a, b):
            return [(a - a % 60 + 60 * i, 100.0, 1e6) for i in range(12)]
    return F


def test_fetch_and_study(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(XF.X, "ADAPT", {"bybit": fake("bybit"), "gate": fake("gate")})
    monkeypatch.setattr(XF.time, "time", lambda: SETS[-1] + 3600)
    assert XF.main(["fetch", "--dir", str(tmp_path), "--venues", "bybit,gate", "--days", "30"]) == 0
    assert os.path.exists(tmp_path / "xf_bybit.json")
    # a rerun resumes without refetching
    assert XF.main(["fetch", "--dir", str(tmp_path), "--venues", "bybit,gate", "--days", "30"]) == 0
    capsys.readouterr()
    assert XF.main(["study", "--dir", str(tmp_path), "--venues", "bybit,gate", "--carry", "2",
                    "--spread", "", "--price"]) == 0
    out = capsys.readouterr().out
    block = out.split("=== CARRY 2%/d")[1]
    first = [l for l in block.splitlines() if l.strip().startswith("all")][0]
    assert "n    1" in first and "win 100%" in first
    assert "bybit>gate" in block
    assert "BBB" not in block.split("worst 10:")[1]
    assert "basis  +0.00" in first
    assert "=== DISPERSION" in out


def test_simulate_funding_math():
    s_l = XF.Series("A", [(SETS[i], -0.01) for i in range(10)])
    s_s = XF.Series("A", [(SETS[i], 0.0) for i in range(10)])
    assert abs(s_l.window(SETS[0], SETS[3]) + 0.03) < 1e-12
    assert s_l.trail(SETS[1]) is None and abs(s_l.trail(SETS[4]) + 0.03) < 1e-12
    assert s_s.trail(SETS[4]) == 0.0
