"""Offline checks of research/flushfade/live.py: book walk VWAP, volume ratio from klines, one event end to end
(entry book, exits, bar prices) with stubbed REST, and the report. No network."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import live as L  # noqa: E402

T0 = 1_760_000_040 // 60 * 60


def test_walk():
    vw, got = L.walk([(10.0, 100), (11.0, 100)], 1500)  # 1000$ at 10 (100 qty) + 500$ at 11
    assert got == 1500 and abs(vw - 1500 / (100 + 500 / 11)) < 1e-9
    vw, got = L.walk([(10.0, 1)], 100)  # book runs out
    assert got == 10 and vw == 10


def test_vol_ratio(monkeypatch):
    rows = [[str((T0 - i * 60) * 1000), "1", "1", "1", "1", "0", "100"] for i in range(3, 75)]
    rows += [[str((T0 - i * 60) * 1000), "1", "1", "1", "1", "0", "1000"] for i in range(3)]
    monkeypatch.setattr(L.flush, "get", lambda path, params, tries=4: {"list": rows})
    assert abs(L.vol_ratio("X", 3, T0) - 10.0) < 1e-9
    monkeypatch.setattr(L.flush, "get", lambda path, params, tries=4: {"list": rows[:20]})
    assert L.vol_ratio("X", 3, T0) is None  # not enough base minutes


def _book(mid):
    b = [(mid * (1 - 0.001 * i), 1000 / mid) for i in range(1, 50)]
    a = [(mid * (1 + 0.001 * i), 1000 / mid) for i in range(1, 50)]
    return {"t": 0, "bid": b[0][0], "ask": a[0][0], "mid": mid, "d_bid": 5000, "d_ask": 5000, "b": b, "a": a}


def test_event_and_report(monkeypatch, tmp_path, capsys):
    path = str(tmp_path / "live.jsonl")
    mids = iter([100.0, 101.0, 102.0, 103.0, 104.0])
    monkeypatch.setattr(L, "book", lambda sym: _book(next(mids)))
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    t0 = T0
    kl = [[str((t0 + i * 60) * 1000), str(100 + i * 0.1), "0", "0", "0", "0", "0"] for i in range(-5, 62)]
    monkeypatch.setattr(L.flush, "get", lambda path, params, tries=4: {"list": kl})

    class A:
        venues = 0
    ev = {"id": f"XUSDT-{t0 - 60}", "sym": "XUSDT", "t_signal": t0 + 2, "t_cross_min": t0 - 60, "t_entry_min": t0,
          "r": -0.09, "vr": 5.0, "xs": [5.0, 8.0], "detect_lag_s": 2.0}
    L.handle_event(A, ev, path)
    evs = L.load(path)
    assert len(evs) == 1 and set(evs[0]["exits"]) == {"5", "15", "30", "60"}
    assert evs[0]["bars"]["entry_open"] == 100 and abs(evs[0]["bars"]["exit_open"]["15"] - 101.5) < 1e-9
    L.main(["report", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "flush >= 5%: 1 events" in out and "flush >= 8%: 1 events" in out and "XUSDT" in out
    assert " 15m   1" in out
