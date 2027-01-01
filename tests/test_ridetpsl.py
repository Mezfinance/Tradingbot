"""ridetpsl.py: TP x SL grid on the live ride trades (synthetic rows, no network)."""
import os
import random
import re
import sys

import pytest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "deploy", "box-patches"))
sys.path.insert(0, HERE)
import ridetpsl as rt  # noqa: E402
from test_ridehold import args, trade, write  # noqa: E402

rh = rt.rh


def sim(tmp_path, f, hold=60, **k):
    write(tmp_path, trade(1, f, hold, **k))
    a = args(tmp_path)
    return rt.Sim(rh.prep(a)[0][0], a.lag_used)


def test_first_level_wins_and_fills_late(tmp_path):
    s = sim(tmp_path, lambda t: -12 if 5 <= t < 6 else t)           # dips to -12 at 5 s, then climbs 1%/s
    v, how, at = s.run(20, 10)
    assert how == "sl" and at == 5 and v == pytest.approx(-12 - s.t.ov)
    v, how, at = s.run(20, 15)
    assert how == "tp" and at == 20 and v == pytest.approx(20.5 - s.t.ov)     # lag 0.5 s, not the trigger price
    assert s.run(20, 15, "r1")[0] == pytest.approx(20.25 - s.t.ov)
    assert s.run(20, 15, "r2")[0] == pytest.approx(20.5 - s.t.ov)
    assert s.dip_before(60) == -12


def test_stop_waits_two_seconds_but_tp_does_not(tmp_path):
    s = sim(tmp_path, lambda t: -20 if t < 1 else 6 if t < 1.5 else 1)
    assert s.run(5, 10)[1:] == ("tp", 1.0)
    assert s.run(30, 10) is None                                    # neither reached: not guessed
    assert s.dip_before(1.0) is None and s.dip_before(1.0, False) == -20


def test_trigger_on_our_real_exit_read_is_the_booked_result(tmp_path):
    s = sim(tmp_path, lambda t: 5 if t < 30 else -25 - 10 * (t - 30), hold=30, exit_="sl")
    assert s.run(30, 25)[0] == pytest.approx(s.t.netp) and s.t.netp < -29


def test_thinned_peak_is_put_back(tmp_path):
    rows = trade(1, lambda t: 1, 60)
    rows[0]["tp"].update(best_pct=14.0, best_s=10.1)
    write(tmp_path, rows)
    a = args(tmp_path)
    assert rt.Sim(rh.prep(a)[0][0], a.lag_used).run(13, 20)[1:] == ("tp", 10.1)


def _report(tmp_path, capsys, paths):
    rows = []
    for i, f in enumerate(paths):
        rows += trade(i, f, 40)
    rows += [{"kind": "garm_trade", "ride": True, "t": 1.8e9 + 5500, "mint": "Open", "curve": "O", "landed_sig": "LO",
              "tokens": 5, "cost_lam": 10 ** 9, "true_net_sol": -0.1, "exit": "curve_not_complete", "sell": {"on_curve": True}}]
    write(tmp_path, rows)
    assert rt.main(["--dir", str(tmp_path), "--draws", "100", "--show", "Mint3"]) == 0
    return capsys.readouterr().out


def test_report_no_edge_says_so(tmp_path, capsys):
    rnd, fs = random.Random(3), []
    for _ in range(30):
        w, x = [], 0.0
        for _k in range(1500):
            x += rnd.gauss(-0.05, 1.5)
            w.append(x)
        fs.append(lambda t, w=w: w[int(t * 4)])
    out = _report(tmp_path, capsys, fs)
    assert "NO TP + SL pair beats luck" in out and "30 with our own price reads" in out and "1 open-curve" in out
    assert re.search(r"Mint3 ", out)


def test_report_real_edge_found(tmp_path, capsys):
    out = _report(tmp_path, capsys, [lambda t, i=i: (11 if t < 20 else -30) if i % 6 else -30 for i in range(36)])
    assert "pair beats luck in every count" in out


def test_unfinished_rules_are_not_ranked_on_their_winners(tmp_path, capsys):
    """Live stopped at -25: SL 30 only ever finishes winners and must not be picked for it."""
    rows = []
    for i in range(30):
        rows += trade(i, (lambda t: t * 2) if i % 2 else (lambda t: -t * 2), 15 if i % 2 else 12.5, exit_="tp" if i % 2 else "sl")
    write(tmp_path, rows)
    assert rt.main(["--dir", str(tmp_path), "--draws", "50"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"TP 30\s+SL 30 \*", out) and "TP 30 SL 30 (half" not in out.split("rest as booked:")[0]
