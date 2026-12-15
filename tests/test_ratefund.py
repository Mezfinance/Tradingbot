import json
import os

from carrybook import ratefund as rf

H, DAY = 3600, 86400


def _write(d, name, obj):
    json.dump(obj, open(os.path.join(d, name), "w"))


def test_report_finds_spike(tmp_path, capsys):
    d = str(tmp_path)
    t0 = 1_700_000_000 // H * H
    _write(d, "universe.json", {"AAA": "AAAUSDT", "BBB": "BBBUSDT"})
    for b in ("AAA", "BBB"):
        fund, rate = [], []
        for k in range(0, 60 * 24):
            t = t0 + k * H
            spike = b == "AAA" and 30 * 24 <= k < 31 * 24
            deep = b == "AAA" and 31 * 24 <= k < 34 * 24
            if k % 8 == 0:
                fund.append([t, -0.03 if deep else -0.002])
            rate.append([t, 2.0 if spike else 0.1])
        _write(d, f"fund_{b}.json", {"sym": b + "USDT", "rows": fund})
        _write(d, f"bybit_{b}.json", {"rows": rate, "err": ""})
    rf.main(["report", "--dir", d])
    out = capsys.readouterr().out
    assert "RATEFUND DONE" in out
    assert "SPIKE (ratio>=3" in out
    assert "AAA" in out.split("best SPIKE events:")[1]


def test_trail_min():
    rows = [(i * 8 * H, -0.01) for i in range(10)]
    assert abs(rf.trail_min(rows) + 3.0) < 1e-9
