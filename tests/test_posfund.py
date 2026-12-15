"""Offline check of research/carry/posfund.py: AAA pays shorts 0.5%/8 h on bybit (1.5%/d) for 5 days then 0;
POS 1% must open a short on bybit, earn the funding, close when it cools, buy spot on bybit, basis 0.
BBB has zero funding (no trade)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "carry"))
import posfund as PF  # noqa: E402
import xfund as XF  # noqa: E402

T0 = 1_760_000_000 // 28800 * 28800
SETS = [T0 + 28800 * i for i in range(0, 40)]


def rate(v, s, t):
    if s.startswith("BBB"):
        return 0.0
    return 0.005 if (v == "bybit" and SETS[3] <= t <= SETS[18]) else 0.0


def fake(v):
    class F:
        def universe(self):
            return [("AAAUSDT" if v == "bybit" else "AAA_USDT", 5e7), ("BBBUSDT" if v == "bybit" else "BBB_USDT", 5e7)]

        def funding(self, s, t0):
            return [(t, rate(v, s, t)) for t in SETS]

        def bars(self, s, a, b):
            return [(a - a % 60 + 60 * i, 100.0, 1e6) for i in range(12)]
    return F


def test_posfund(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(XF.X, "ADAPT", {"bybit": fake("bybit"), "gate": fake("gate")})
    monkeypatch.setattr(XF.time, "time", lambda: SETS[-1] + 3600)
    monkeypatch.setattr(PF, "spot_bars", lambda v, base, t: [(t - t % 60 + 60 * i, 50.0) for i in range(12)])
    assert XF.main(["fetch", "--dir", str(tmp_path), "--venues", "bybit,gate", "--days", "30"]) == 0
    capsys.readouterr()
    assert PF.main(["study", "--dir", str(tmp_path), "--venues", "bybit,gate", "--thr", "1", "--price"]) == 0
    out = capsys.readouterr().out
    block = out.split("=== POS 1%/d all perp venues")[1].split("=== POS")[0]
    first = [l for l in block.splitlines() if l.strip().startswith("all")][0]
    assert "n     1" in first and "win 100%" in first and "basis  +0.00" in first
    assert "perp venue: bybit 1" in block and "spot venue: bybit 1" in block
    assert "BBB" not in block
    assert os.path.exists(tmp_path / "pf_prices.json")
    assert "POSFUND DONE" in out
