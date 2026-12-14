"""Offline check of research/flushfade/fundhold.py: coins with funding -1% every 8 h drift down 0.5% per hour after
each settlement, so the short-and-hold rule must win on price and pay funding; a stop must cut a +30% spike."""
import os
import shutil
import sys

HERE = os.path.join(os.path.dirname(__file__), "..", "research", "flushfade")
sys.path.insert(0, HERE)
import fundhold as H  # noqa: E402
import fundxv as X  # noqa: E402

T0 = 1_760_000_000 // 28800 * 28800
SETS = [T0 + 28800 * i for i in range(1, 31)]
SPIKE = SETS[10]


class Fake:
    def universe(self):
        return [("AAAUSDT", 5e7)]

    def funding(self, s, t0):
        return [(t, -0.01) for t in SETS]

    def bars(self, s, a, b):
        out = []
        for t in range(a - a % 60, b + 1, 60):
            if s == "BTCUSDT":
                out.append((t, 50000.0, 1e9))
                continue
            T = max([x for x in SETS if x <= t] or [SETS[0]])
            px = 100.0 * (1 - 0.005 * min((t - T) / 3600, 8))
            if SPIKE + 3600 <= t < SPIKE + 7200:
                px *= 1.3
            out.append((t, px, 1e6))
        return out


def test_fetch_and_study(tmp_path, capsys, monkeypatch):
    shutil.copy(os.path.join(HERE, "flush.py"), tmp_path / "flush.py")
    monkeypatch.setattr(X, "ADAPT", {"bybit": Fake, "gate": Fake})
    monkeypatch.setattr(X, "VENUES", ["bybit", "gate"])
    monkeypatch.setattr(X.time, "time", lambda: SETS[-1] + 3600)
    monkeypatch.setattr(H.time, "time", lambda: SETS[-1] + 3600)
    assert X.main(["fetch", "--dir", str(tmp_path), "--venues", "bybit,gate"]) == 0
    assert H.main(["fetch", "--dir", str(tmp_path), "--venues", "bybit,gate", "--days", "12"]) == 0
    capsys.readouterr()
    assert H.main(["study", "--dir", str(tmp_path), "--venues", "bybit,gate", "--groups", "1"]) == 0
    out = capsys.readouterr().out
    short = out.split("=== SHORT")[1].split("=== LONG")[0]
    row = [l for l in short.splitlines() if "4h    stop none" in l and "all venues" in l][0]
    assert "fund +0.00" in row and "price +2.00" in row and "worst -29" in row  # no settlement inside 4 h
    r24 = [l for l in short.splitlines() if "24h   stop none" in l and "all venues" in l][0]
    assert "fund -2.9" in r24 or "fund -3.0" in r24  # pays 3 settlements of -1%
    row8 = [l for l in short.splitlines() if "4h    stop 8%" in l and "all venues" in l][0]
    assert "stops 2" in row8  # the +30% spike on both venues
    assert "ex-top3" in out.split("ROBUSTNESS")[1] or "all $" in out.split("ROBUSTNESS")[1]
    assert "worst " in out.split("top coins and worst 10")[1]


def test_bracket_tp_sl_and_live_events(tmp_path):
    import json
    T = 1_700_000_000 // 60 * 60
    p = {T + i * 60: 100 * (1 + 0.001 * i) for i in range(300)}
    D = {"p": p, "last": max(p), "fund": [(T - 3600, -0.01), (T, -0.01), (T + 3600, -0.01)]}
    e = {"v": "bybit", "sym": "X", "base": "X", "T": T, "f": -0.01}
    r = H.run_bracket(e, 1, 0.08, 0.04, 4 * 3600, D, 0.001)
    assert r["why"] == "tp" and abs(r["price"] - 0.08) < 1e-9 and r["fund"] > 0      # long receives negative funding
    assert H.run_bracket(e, -1, 0.08, 0.04, 4 * 3600, D, 0.001)["why"] == "sl"
    assert H.interval_of(D, T) == 1
    live = tmp_path / "live.jsonl"
    live.write_text(json.dumps({"k": "done", "v": "bybit", "sym": "A", "T": T, "f_paid": -0.006}) + "\n"
                    + json.dumps({"k": "done", "v": "bybit", "sym": "B", "T": T, "f_paid": 0.006}) + "\n")
    bk = tmp_path / "drift_live"
    bk.mkdir()
    (bk / "trades.jsonl").write_text(json.dumps({"k": "skip", "v": "bitget", "sym": "C", "T": T, "f": -0.0035}) + "\n")
    import types
    ev = H.rec_events(types.SimpleNamespace(live=str(live), books=str(bk / "trades.jsonl")))
    assert set(ev) == {("bybit", "A", T), ("bitget", "C", T)} and ev[("bitget", "C", T)][1] == "book:drift_live"
