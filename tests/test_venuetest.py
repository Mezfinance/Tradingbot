import json
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "drifttrader"))
import venuetest  # noqa: E402


def test_venuetest_runs_and_drops(tmp_path, capsys):
    rows = []
    for i in range(12):
        T = 1797000000 + 14400 * (i // 2)
        for v, sym, ret in (("mexc", "EWY_USDT" if i == 0 else "ZETA_USDT", 13.0 if i == 0 else 1.0),
                            ("bybit", "ZETAUSDT", 0.2)):
            rid = f"{v}|{sym}|{T}#{i}"
            rows.append({"k": "enter", "id": rid, "v": v, "sym": sym, "T": T, "side": -1, "t": T})
            rows.append({"k": "close", "id": rid, "v": v, "sym": sym, "ret_pct": ret, "net": ret * 10, "t": T + 900})
    (tmp_path / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    venuetest.main(["--dir", str(tmp_path), "--boot", "100"])
    out = capsys.readouterr().out
    assert "PERMUTATION" in out and "PAIRED mexc vs bybit" in out and "EWY" in out
    venuetest.main(["--dir", str(tmp_path), "--boot", "100", "--drop", "EWY"])
    out = capsys.readouterr().out
    assert "left out: EWY" in out and "EWY +" not in out
