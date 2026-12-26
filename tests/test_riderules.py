"""riderules.py: both-halves rule search on the live ride trades (synthetic rows, no network)."""
import importlib.util
import os
import random
import re
import sys

import pytest

HERE = os.path.dirname(__file__)
BP = os.path.join(HERE, "..", "deploy", "box-patches")
sys.path.insert(0, BP)
sys.path.insert(0, HERE)
import riderules as rr  # noqa: E402
from test_ridehold import args, trade, write  # noqa: E402

rh = rr.rh


def sim(tmp_path, f, hold=60, **k):
    write(tmp_path, trade(1, f, hold, **k))
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    return rr.Sim(t, a.lag_used, 0.0), t


def test_exit_parts(tmp_path):
    s, t = sim(tmp_path, lambda x: x if x < 20 else 40 - x)      # up 1%/s to +20 at 20 s, then down 1%/s
    N = None
    assert s.run((10, N, N, N, N)) == (pytest.approx(10.5 - t.ov), 10)
    assert s.run((60, N, N, 15, N))[1] == pytest.approx(15)
    v, at = s.run((60, N, 10, N, N))                             # peak +20 -> 120 x 0.9 = 108 -> +8 at 32 s
    assert at == pytest.approx(32) and v == pytest.approx(7.5 - t.ov)
    assert s.run((60, (10, 2), N, N, N))[1] == pytest.approx(50)
    assert s.run((60, N, N, N, (5, 10)))[1] == 5                 # only +5 at 5 s: sold
    assert s.run((60, N, N, N, (5, 0)))[1] > 5


def test_trail_not_armed_below_cost(tmp_path):
    s, _ = sim(tmp_path, lambda x: -1 - x / 4)
    assert s.run((30, None, 10, None, None))[1] == 30


def test_blind_trade_is_not_priced_before_its_own_sell(tmp_path):
    rows = trade(1, lambda x: 10, 60)
    del rows[0]["tp"]
    rows[0]["sell"]["sell_slot"] = rows[1]["sell_slot"] = 1240
    rows.append({"kind": "garm_ride_after", "sell_sig": "S1", "sell_slot": 1240, "sell_after_mig_slots": 240})
    write(tmp_path, rows)
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    assert not t.why and t.t_sell > 30
    assert t.run(2, 30, 2, a.lag_used) is None                   # was: the 60 s result shown at 2 s
    s = rr.Sim(t, a.lag_used, 0.0)
    assert s.blind and s.run((2, None, None, None, None)) is None
    assert s.run((120, None, None, 20, None)) is None
    assert s.run((120, None, None, None, None)) is not None


def book(tmp_path, fs):
    rows = []
    for i, f in enumerate(fs):
        rows += trade(i + 1, f, 120)
    write(tmp_path, rows)


def test_finds_a_real_edge_and_says_it_is_not_luck(tmp_path, capsys):
    rnd = random.Random(1)
    book(tmp_path, [lambda x, a=rnd.gauss(8, 3), b=rnd.gauss(-30, 10): a if x < 6 else b for _ in range(30)])
    assert rr.main(["--dir", str(tmp_path), "--draws", "60"]) == 0
    out = capsys.readouterr().out
    assert "hold 2s" in out and "<- both halves +" in out
    m = re.search(r"with the open-curve losses: (\d+) rules.*as good as the best here in (\d+)%", out)
    assert int(m.group(1)) > 0 and int(m.group(2)) <= 3


def test_noise_reads_as_luck(tmp_path, capsys):
    rnd = random.Random(4)

    def walk():
        s, v = [], 0.0
        for _ in range(3000):
            v += rnd.gauss(0, 0.7)
            s.append(v)
        return lambda x: max(-95.0, s[int(x * 4)])
    book(tmp_path, [walk() for _ in range(30)])
    rr.main(["--dir", str(tmp_path), "--draws", "60"])
    out = capsys.readouterr().out
    p = [int(x) for x in re.findall(r"as good as the best here in (\d+)%", out)]
    assert p[0] >= 5


def test_short_prints_only_the_short_holds(tmp_path, capsys):
    book(tmp_path, [lambda x, i=i: i - 5 for i in range(14)])
    assert rr.main(["--dir", str(tmp_path), "--short"]) == 0
    out = capsys.readouterr().out
    assert "hold 5s" in out and "hold 6s" not in out and "== 2." not in out and out.count("   real ") == 14


def test_holder_split(tmp_path, capsys):
    import json
    import top1check as tc
    rows, d = [], tmp_path / "rts"
    d.mkdir()
    for i in range(1, 17):
        r = trade(i, lambda x, i=i: 10 if i % 2 else -20, 120)
        r[0].update(top10=0.4, rem_sol=3.0, rts_credits=100)
        rows += r
        if i == 16:                                            # no checkpoint: unknown
            continue
        miss = 0.0 if i % 2 else 0.2e9                          # even trades: 20% of supply has no owner
        if i == 15:                                            # right on the edge between the two readings
            miss = 0.1e9 + (tc.RT0 - tc.sold_at(3.0)) / 2
        (d / ("C%d.json" % i)).write_text(json.dumps({"state": "ready", "pos": {"w": tc.RT0 - miss}}))
    write(tmp_path, rows)
    assert rr.main(["--dir", str(tmp_path), "--holders", "--rts-dir", str(d)]) == 0
    out = capsys.readouterr().out
    two = out.split("   hold 2s")[1].split("   hold 3s")[0]
    assert re.search(r"gate keeps\s+n  7  mean\s+\+9\.8", two) and re.search(r"gate skips\s+n  7  mean\s+-20\.2", two)
    assert re.search(r"borderline\s+n  1", two) and re.search(r"unknown\s+n  1", two)
    assert "of the 8 skip / borderline trades: ~800 credits" in out


def test_size_block_keeps_the_same_split_date(tmp_path, capsys):
    rows = []
    for i in range(1, 25):
        rows += trade(i, lambda x, i=i: -9 if i <= 6 else 4, 120, cost=0.2 if i <= 6 else 2.0)
    write(tmp_path, rows)
    rr.main(["--dir", str(tmp_path), "--filters", "--holders", "--rts-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "ALL SIZES: 24 landed trades (12 in half 1, 12 in half 2)" in out
    big = out.split("ONLY TRADES OF 0.5 SOL OR MORE: 18 landed trades (6 in half 1, 12 in half 2)")[1]
    assert re.search(r"no filter: mean \+3\.8%, half 1 \+3\.8% \(6\)", big)


def test_fetched_prices_are_not_cut_twice(tmp_path):
    from test_ridehold import blind
    write(tmp_path, blind(1, lambda x: 10, 60))
    (tmp_path / rh.EARLY).write_text('{"sell_sig":"S1","val0":100,"gross_sol":2.2,"mig_slot":2000,"from_slot":2000,'
                                     '"to_slot":2028,"full":true,"pages":1,"states":[[2000,100]]}\n')
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    assert rr.Sim(t, a.lag_used, -1.0).run((2, None, None, None, None))[0] == pytest.approx(t.netp)


def filter_rows(tmp_path, link):
    rnd, rows = random.Random(2), []
    for i in range(1, 49):
        good = rnd.random() < 0.5
        r = trade(i, lambda x, v=(12 if good else -15) + rnd.gauss(0, 3): v, 120)
        r[0].update(rts=(0.1 if good == link or not link and rnd.random() < 0.5 else 0.3) + rnd.random() / 50,
                    rem_sol=rnd.uniform(1, 3), holders=rnd.randint(20, 200), top1=rnd.random() / 10, top10=rnd.random() / 2)
        if i == 5:
            del r[0]["rts"]
        rows += r
    write(tmp_path, rows)


def test_filters_find_a_planted_one(tmp_path, capsys):
    filter_rows(tmp_path, True)
    assert rr.main(["--dir", str(tmp_path), "--filters", "--draws", "200", "--rts-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    top = next(x for x in out.splitlines() if "<- both halves +" in x)
    assert "rts < " in top
    assert int(re.search(r"scores this high in (\d+)%", out).group(1)) <= 2
    assert out.count("alone: rts <") == 4           # both halves, both size blocks


def test_filters_call_noise_noise(tmp_path, capsys):
    filter_rows(tmp_path, False)
    rr.main(["--dir", str(tmp_path), "--filters", "--hold", "3", "--draws", "200", "--rts-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "hold 3s" in out and int(re.search(r"scores this high in (\d+)%", out).group(1)) >= 5


def test_all_holds_finds_a_planted_filter_hold_and_stop(tmp_path, capsys):
    rnd, rows = random.Random(3), []
    for i in range(1, 61):
        good, crash = rnd.random() < 0.5, rnd.random() < 0.3
        e = rnd.gauss(0, 2)
        up = lambda x, e=e, c=crash: (-35 if x < 80 else -75) + e if c and x > 40 else min(x, 40) + e  # noqa: E731
        rows += trade(i, up if good else (lambda x, e=e: -15 + e), 300)
        rows[-2].update(rts=(0.1 if good else 0.3) + rnd.random() / 50, rem_sol=rnd.uniform(1, 3), top1=rnd.random() / 10)
    write(tmp_path, rows)
    assert rr.main(["--dir", str(tmp_path), "--all-holds", "--draws", "60", "--rts-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "buy only if rts < " in out and out.count("######## ") == 2
    m = re.search(r"NO edge at any hold finds a pick this good in (\d+)%; .* useless filters, (\d+)%", out)
    assert int(m.group(1)) <= 3 and int(m.group(2)) <= 3


def test_all_holds_calls_noise_luck(tmp_path, capsys):
    filter_rows(tmp_path, False)
    rr.main(["--dir", str(tmp_path), "--all-holds", "--draws", "60", "--rts-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert int(re.search(r"useless filters, (\d+)%", out).group(1)) >= 5
