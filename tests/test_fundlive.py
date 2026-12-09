import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import fundlive  # noqa: E402


def _snap(eid, o, T, mid, hs=0.0005):
    bid, ask = mid * (1 - hs), mid * (1 + hs)
    lv = lambda p0, sgn: [(p0 * (1 + sgn * 0.0001 * i), 5000.0) for i in range(40)]
    s = fundlive.snap_of((lv(bid, -1), lv(ask, 1)))
    s.update({"k": "snap", "id": eid, "o": o, "t": T + o + 0.2, "lat": 0.15})
    return s


def test_vwap():
    assert fundlive.vwap([(100, 1000), (101, 1000)], 1000) == 100
    assert fundlive.vwap([(100, 1000)], 5000) is None
    v = fundlive.vwap([(100, 1000), (110, 1000)], 2000)
    assert 104 < v < 105


def test_report(tmp_path, capsys):
    path = tmp_path / "live.jsonl"
    lines = []
    for i in range(6):
        T = 1796428800 + i * 28800
        eid = f"bybit|EVAAUSDT|{T}"
        # shorts pay (f<0): price rises 2% into T, drops 1% after T
        path_px = {-900: 1.00, -300: 1.01, -60: 1.015, -5: 1.02, 1: 1.02, 2: 1.019, 5: 1.015, 10: 1.012, 30: 1.01,
                   60: 1.01, 120: 1.01, 300: 1.01, 900: 1.01, 3600: 1.01}
        for o, m in path_px.items():
            lines.append(_snap(eid, o, T, m))
        bars = [[T - 900, 1.0], [T, 1.02], [T + 60, 1.01], [T + 120, 1.01]]
        lines.append({"k": "done", "id": eid, "v": "bybit", "sym": "EVAAUSDT", "base": "EVAA", "T": T, "f_pred": -0.01,
                      "f_paid": -0.01, "found_s": 1200, "bars": bars})
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    fundlive.main(["report", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "6 settlements done" in out
    row = [ln for ln in out.splitlines() if "FADE +1s->+120s" in ln and "$10k" in ln][0]
    assert "win 100%" in row
    both = [ln for ln in out.splitlines() if "BOTH -15m->+1s->+120s" in ln and "$10k" in ln][0]
    assert "win 100%" in both
    bar = [ln for ln in out.splitlines() if "BAR FADE T->+2m" in ln][0]
    assert "win 100%" in bar


def test_low_bar_venue(tmp_path, capsys):
    T = 1796428800
    eid = f"hl|EVAA|{T}"
    lines = [_snap(eid, o, T, m) for o, m in {-900: 1.0, -5: 1.004, 1: 1.004, 60: 1.0, 120: 1.0}.items()]
    lines.append({"k": "done", "id": eid, "v": "hl", "sym": "EVAA", "base": "EVAA", "T": T, "f_pred": -0.002,
                  "f_paid": -0.002, "found_s": 1200, "bars": []})
    (tmp_path / "live.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    fundlive.main(["report", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "|f| >= 0.1..<0.5% measure-only venues below the main bar (hl): 1 settlements" in out
    assert "|f| >= 0.5% all venues" not in out
