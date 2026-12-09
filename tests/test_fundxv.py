"""Offline check of research/flushfade/fundxv.py with fake venue adapters: two venues settle the same coin at the
same minute (counted once in COMBINED), price rises into T and drops 1% after it; FADE must win."""
import os
import shutil
import sys

HERE = os.path.join(os.path.dirname(__file__), "..", "research", "flushfade")
sys.path.insert(0, HERE)
import fundxv as X  # noqa: E402

T0 = 1_760_000_000 // 28800 * 28800
SETS = [T0 + 28800 * i for i in range(1, 41)]


class Fake:
    def universe(self):
        return [("AAAUSDT", 5e7), ("SMALLUSDT", 1e5)]

    def funding(self, s, t0):
        return [(t, -0.01) for t in SETS]

    def bars(self, s, a, b):
        out = []
        for t in range(a - a % 60, b + 1, 60):
            T = min(SETS, key=lambda x: abs(x - t))
            px = 100.0
            if -15 * 60 <= t - T < 0:
                px = 101.0
            if t == T:
                px = 101.0
            if t > T:
                px = 100.0
            out.append((t, px, 1e6))
        return out


def test_fetch_and_study(tmp_path, capsys, monkeypatch):
    shutil.copy(os.path.join(HERE, "flush.py"), tmp_path / "flush.py")
    monkeypatch.setattr(X, "ADAPT", {"bybit": Fake, "gate": Fake})
    monkeypatch.setattr(X, "VENUES", ["bybit", "gate"])
    monkeypatch.setattr(X.time, "time", lambda: SETS[-1] + 3600)
    assert X.main(["fetch", "--dir", str(tmp_path), "--venues", "bybit,gate"]) == 0
    capsys.readouterr()
    assert X.main(["study", "--dir", str(tmp_path), "--venues", "bybit,gate"]) == 0
    out = capsys.readouterr().out
    assert "bybit 40/40" in out and "gate 40/40" in out
    fade = [l for l in out.split("=== COMBINED")[0].splitlines() if "FADE T->+2m" in l][0]
    assert "win 100%" in fade
    comb = [l for l in out.split("=== COMBINED")[1].splitlines() if "FADE T->+2m" in l and "all venues" in l][0]
    assert "(" in comb and "on 2+ venues" in comb
    assert "trades n    80" in comb


class Crash(Fake):
    """Same as Fake, but on the 5th settlement the price dips 30% at T-10 m (against the long RUN leg)."""

    def bars(self, s, a, b):
        out = super().bars(s, a, b)
        T = SETS[4]
        return [(t, 70.0 if t == T - 600 else px, v) for t, px, v in out]


def test_lev(tmp_path, capsys, monkeypatch):
    shutil.copy(os.path.join(HERE, "flush.py"), tmp_path / "flush.py")
    monkeypatch.setattr(X, "ADAPT", {"bybit": Crash, "gate": Crash})
    monkeypatch.setattr(X, "base_of", lambda v, s: s.replace("USDT", ""))
    monkeypatch.setattr(X, "VENUES", ["bybit", "gate"])
    monkeypatch.setattr(X.time, "time", lambda: SETS[-1] + 3600)
    assert X.main(["fetch", "--dir", str(tmp_path), "--venues", "bybit,gate"]) == 0
    capsys.readouterr()
    assert X.main(["lev", "--dir", str(tmp_path), "--venues", "bybit,gate", "--accounts", "bybit,gate",
                   "--groups", "0.5", "--notionals", "2000", "--budgets", "6000"]) == 0
    out = capsys.readouterr().out
    every = out.split("every venue")[1].split("===")[1]
    one = out.split("one venue per coin")[1]
    assert "80 trades" in out.split("every venue")[1] and "40 trades" in out.split("one venue per coin")[1]
    # every venue: two $2k trades open at once -> peak $4,000, margin 3x $1,333
    assert "total peak $4,000" in every and "3x $1,333" in every
    # 30% dip on opens: liquidates at 5x (19.5%) but not 3x (32.8%); with wick x1.5 (45%) also at 3x
    unl = [l for l in every.splitlines() if "unlimited budget, wick x1:" in l][0]
    assert "3x liq legs 0" in unl and "5x liq legs 2" in unl
    unl15 = [l for l in every.splitlines() if "unlimited budget, wick x1.5:" in l][0]
    assert "3x liq legs 2" in unl15
    # budget $6k at 1x fits three $2k trades: both venues taken
    b1 = [l for l in every.splitlines() if "budget $6,000 1x wick x1:" in l][0]
    assert "taken 80 skipped 0" in b1
    assert "one venue per coin" in out and "taken 40" in one
