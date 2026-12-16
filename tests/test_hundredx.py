import gzip
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "hundredx"))
import hx  # noqa: E402

from tradingbot.watcher import WatchStore  # noqa: E402

T0 = 1_760_000_000.0


def snap(price, buyers):
    return {"price": price, "liq": 20000.0, "fdv": 70000.0, "mcap": 70000.0, "buys_m5": buyers, "sells_m5": 10,
            "buyers_m5": buyers, "sellers_m5": 10, "vol_m5": 1000.0, "buys_h1": buyers, "sells_h1": 10,
            "buyers_h1": buyers, "sellers_h1": 10, "vol_h1": 5000.0}


def make_db(path, n=400, seed=3):
    rng = random.Random(seed)
    st = WatchStore(str(path))
    winners = {}
    for i in range(n):
        created = T0 + i * 3600
        strong = rng.random() < 0.3
        win = rng.random() < (0.25 if strong else 0.01)
        buyers = rng.randint(60, 90) if strong else rng.randint(5, 40)
        mint = f"M{i}pump" if i % 10 else f"H{i}"  # every 10th is a hand-made pool: not a graduation
        candles = [[created + (60 + 5 * k) * 60, 1, 1.1, 0.9, 1.0, 100] for k in range(4)]
        st.execute("INSERT INTO watch_pools(pool, mint, dex, name, created_ts, seen_ts, first, ohlcv, closed) "
                   "VALUES(?,?,?,?,?,?,?,?,1)", (f"P{i}", mint, "pumpswap", "X / SOL", created, created,
                                                 json.dumps(snap(1.0, buyers)), json.dumps(candles)))
        for age in (5, 15, 60):
            st.execute("INSERT INTO watch_snaps(pool, age_min, ts, data) VALUES(?,?,?,?)",
                       (f"P{i}", age, created + age * 60, json.dumps(snap(1.0, buyers))))
        winners[f"P{i}"] = win
        if i % 10:  # its bonding-curve pool, 2 h before graduation (a stable 20% sample in the real watcher)
            cc = created - 7200
            st.execute("INSERT INTO watch_pools(pool, mint, dex, name, created_ts, seen_ts, first, ohlcv, closed) "
                       "VALUES(?,?,?,?,?,?,?,?,1)", (f"C{i}", mint, "pump-fun", "X / SOL", cc, cc,
                                                     json.dumps(snap(0.5, buyers)), "[]"))
            for age in (5, 15):
                st.execute("INSERT INTO watch_snaps(pool, age_min, ts, data) VALUES(?,?,?,?)",
                           (f"C{i}", age, cc + age * 60, json.dumps({**snap(0.5, buyers), "mcap": 30000.0})))
    st.db.commit()
    return winners


def test_export_outcome_report(tmp_path, capsys):
    winners = make_db(tmp_path / "watch.db")
    hx.main(["export", "--out", str(tmp_path), "--db", str(tmp_path / "watch.db"), "--ages", "60", "--chunk-days", "5"])
    rows = [json.loads(x) for x in gzip.open(tmp_path / "rows_60.jsonl.gz", "rt")]
    assert rows and all(r["mint"].endswith("pump") for r in rows)
    with open(tmp_path / "outcomes.jsonl", "w") as fh:
        for r in rows:
            ck = r["created_ts"] + 3600
            peak = 150.0 if winners[r["pool"]] else 1.5
            c = [[ck + 86400 * d, 1, peak, 0.5, peak if d == 2 else 1.0, 10] for d in range(1, 5)]
            fh.write(json.dumps({"pool": r["pool"], "status": "ok", "t": ck + 20 * 86400, "c": c}) + "\n")
        fh.write('{"pool": "torn')  # a crash mid-line must not break the reader
    hx.main(["report", "--dir", str(tmp_path), "--age", "60", "--min-n", "10"])
    out = capsys.readouterr().out
    assert "BASE RATES" in out and "RULES picked on H1" in out and "SHUFFLED-LABEL" in out
    assert "buy" in out.split("RULES picked on H1")[1].split("\n")[3]  # planted factor is the top rule

    # pre-graduation checkpoint: curve rows, outcome read on the graduated pool
    hx.main(["export", "--out", str(tmp_path), "--db", str(tmp_path / "watch.db"), "--ages", "15", "--curve-only", "--chunk-days", "5"])
    cur = [json.loads(x) for x in gzip.open(tmp_path / "rows_curve_15.jsonl.gz", "rt")]
    assert cur and all(r["graduated"] == 1 and r["out_pool"].startswith("P") for r in cur)
    hx.main(["report", "--dir", str(tmp_path), "--age", "15", "--universe", "curve", "--min-n", "10",
             "--mcap-lo", "20000"])
    out = capsys.readouterr().out
    assert "pre-graduation" in out and "later graduated" in out and "RULES picked on H2" in out


def test_export_windows_match_whole_and_resume(tmp_path):
    """Windowed export = one-window export (same rows), and a rerun skips finished windows."""
    make_db(tmp_path / "watch.db")
    a, b = tmp_path / "a", tmp_path / "b"
    hx.main(["export", "--out", str(a), "--db", str(tmp_path / "watch.db"), "--ages", "60", "--chunk-days", "100"])
    hx.main(["export", "--out", str(b), "--db", str(tmp_path / "watch.db"), "--ages", "60", "--chunk-days", "3"])
    for f in ("rows_60.jsonl.gz", "rows_curve_60.jsonl.gz"):
        ra = sorted(json.loads(x)["pool"] for x in gzip.open(a / f, "rt"))
        rb = sorted(json.loads(x)["pool"] for x in gzip.open(b / f, "rt"))
        assert ra == rb
    assert len(list((b / "parts").iterdir())) > 4 and not list(b.glob("slim_*.db"))
    (b / "rows_60.jsonl.gz").unlink()
    hx.main(["export", "--out", str(b), "--db", str(tmp_path / "watch.db"), "--ages", "60", "--chunk-days", "3"])
    assert (b / "rows_60.jsonl.gz").exists()


def test_outcome_shards_skip_and_partial_report(tmp_path, monkeypatch, capsys):
    make_db(tmp_path / "watch.db")
    hx.main(["export", "--out", str(tmp_path), "--db", str(tmp_path / "watch.db"), "--ages", "60", "--chunk-days", "5"])
    rows = [json.loads(x) for x in gzip.open(tmp_path / "rows_60.jsonl.gz", "rt")]
    rows[0]["rugged"] = True  # settled by the 24 h label: never fetched
    with gzip.open(tmp_path / "rows_60.jsonl.gz", "wt") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
    calls = []
    monkeypatch.setattr(hx, "gt_daily", lambda pool, mint: calls.append(pool) or [[1, 1, 1, 1, 1, 1]])
    monkeypatch.setattr(hx.time, "sleep", lambda s: None)
    hx.main(["outcome", "--dir", str(tmp_path), "--shard", "0/2"])
    first = list(calls)
    hx.main(["outcome", "--dir", str(tmp_path), "--shard", "1/2"])
    assert rows[0]["pool"] not in calls and len(set(calls)) == len(calls) == len(rows) - 1
    assert (tmp_path / "outcomes_s0of2.jsonl").exists() and (tmp_path / "outcomes_s1of2.jsonl").exists()
    hx.main(["outcome", "--dir", str(tmp_path)])  # everything done on either shard: nothing refetched
    assert len(calls) == len(rows) - 1
    (tmp_path / "outcomes_s1of2.jsonl").unlink()  # partial: report keeps the fetched + settled rows only
    capsys.readouterr()
    hx.main(["report", "--dir", str(tmp_path), "--age", "60", "--min-n", "5"])
    out = capsys.readouterr().out
    assert f"{len(first) + 1}/{len(rows)} rows" in out
