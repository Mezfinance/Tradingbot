import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "tenx"))
import ceiling180 as c  # noqa: E402


def _pool(rnd, n_slots=80):
    # [sec, slot, payer, tokD, solD, tokA, solA]
    tok, sol = 1_000_000.0, 40.0
    rows = [[0, 100, "cr", tok, sol, tok, sol]]
    for s in range(101, 101 + n_slots):
        for _ in range(rnd.randint(1, 3)):
            d = rnd.uniform(-0.6, 0.65)
            dt = -tok * d / (sol + d) if d > 0 else tok * (-d) / (sol + d)
            sol, tok = sol + d, tok + dt
            rows.append([(s - 100) * 0.4, s, "w%d" % rnd.randint(0, 30), dt, d, tok, sol])
    return rows


def test_schedule_non_overlap():
    t = [(1, 3, 1.0, .1, 0), (2, 4, 1.5, .1, 0), (4, 6, 1.0, .1, 0), (5, 7, 0.2, .1, 0)]
    best = c.best_schedule(t)
    assert sum(x[2] for x in best) == 2.0          # (1,3)+(4,6): a buy must land after the previous sell
    for a, b in zip(best, best[1:]):
        assert b[0] > a[1]


def test_main_runs(tmp_path, capsys):
    rnd = random.Random(3)
    f = tmp_path / "f.jsonl"
    with open(f, "w") as fh:
        for i in range(60):
            fh.write(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": 1000 + i,
                                 "rec": {"txs": _pool(rnd), "create_ts": 1000 + i}}) + "\n")
    c.main(["--flows", str(f)])
    out = capsys.readouterr().out
    assert "N+1 entry (live fills)" in out and "same-slot entry (best case)" in out
    assert "part 2: filter" in out and "verdict" in out


def test_main_hold_flag(tmp_path, capsys):
    rnd = random.Random(4)
    f = tmp_path / "f.jsonl"
    with open(f, "w") as fh:
        for i in range(60):
            fh.write(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": 1000 + i,
                                 "rec": {"txs": _pool(rnd), "create_ts": 1000 + i}}) + "\n")
    try:
        c.main(["--flows", str(f), "--hold", "4"])
        out = capsys.readouterr().out
        assert "hold 4 slots (sell lands 4 slots after the buy)" in out and "verdict" in out
    finally:
        c.HOLD = 2


def test_main_holds_sweep(tmp_path, capsys):
    rnd = random.Random(5)
    f = tmp_path / "f.jsonl"
    with open(f, "w") as fh:
        for i in range(60):
            fh.write(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": 1000 + i,
                                 "rec": {"txs": _pool(rnd), "create_ts": 1000 + i}}) + "\n")
    c.main(["--flows", str(f), "--holds", "2,4,8", "--fixed-sol", "0.01"])
    out = capsys.readouterr().out
    assert "# HOLD 8" in out and "SUMMARY BY HOLD" in out and "first row where" in out
    assert c.HOLD == 2


def test_main_fracs_and_weeks(tmp_path, capsys):
    rnd = random.Random(6)
    f = tmp_path / "f.jsonl"
    week = 7 * 86400
    with open(f, "w") as fh:
        for i in range(60):
            ct = 1_760_000_000 + (i % 3) * week + i
            fh.write(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": ct,
                                 "rec": {"txs": _pool(rnd), "create_ts": ct}}) + "\n")
    c.main(["--flows", str(f), "--holds", "2,3", "--fracs", "0.002,0.01", "--fixed-sol", "0.0025"])
    out = capsys.readouterr().out
    assert "SIZE 0.2% of pool SOL" in out and "SIZE 1% of pool SOL" in out
    assert "SUMMARY BY HOLD x SIZE" in out and "week of " in out and "winner   0%-1%" in out
    assert c.HOLD == 2 and c.FRAC == 0.005
