"""What does sz's data cover past minute 3? (12-05, Jerome: "sz has trade data for 6 minutes does it not?") Read only.

Prints, from watch.db: watch_trade_path (sz holds: per-tx pool reserves from 5 s before our buy to 10 s after our sale;
rows [blockTime, pool SOL, pool tokens], no payer), watch_launch_path (scorer exit reserves at fixed seconds),
watch_flurry (flows-cache: per-tx rows WITH payers, first ~180 s), their pool overlap, and LP-pull coverage.

    python szcheck.py --db /data/watch.db
"""
import argparse
import json
import sqlite3
from collections import Counter


def med(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def q(c, sql, args=()):
    try:
        return c.execute(sql, args).fetchall()
    except sqlite3.Error as e:
        print(f"  ({sql.split()[3] if len(sql.split()) > 3 else sql}: {e})")
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    a = ap.parse_args()
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    create = {p: ts for p, ts in q(c, "SELECT pool, create_ts FROM watch_launch_live WHERE create_ts IS NOT NULL")}
    pulled = {p for (p,) in q(c, "SELECT pool FROM watch_launch_live WHERE pulled_ts IS NOT NULL")}
    print(f"watch_launch_live: {len(create)} scored pools, {len(pulled)} with pulled_ts")

    tp = {}
    for p, d in q(c, "SELECT pool, data FROM watch_trade_path"):
        try:
            tp[p] = json.loads(d)
        except Exception:
            pass
    print(f"\nwatch_trade_path (sz hold paths): {len(tp)} pools")
    if tp:
        rows = [len(v.get("rows") or []) for v in tp.values()]
        comp = sum(bool(v.get("complete")) for v in tp.values())
        start = [v["lo"] - create[p] for p, v in tp.items() if p in create and v.get("lo")]
        end = [v["hi"] - create[p] for p, v in tp.items() if p in create and v.get("hi")]
        ex = next((v["rows"][1] for v in tp.values() if len(v.get("rows") or []) > 1), None)
        print(f"  complete {comp}/{len(tp)}; txs per path median {med(rows)}; row example {ex} (fields: blockTime, SOL, tokens)")
        if start:
            print(f"  path start vs pool creation: median {med(start):.0f} s; end: median {med(end):.0f} s, "
                  f"min {min(end):.0f}, max {max(end):.0f}")

    lp = Counter(s for (s,) in q(c, "SELECT sec FROM watch_launch_path"))
    lpp = {p for (p,) in q(c, "SELECT DISTINCT pool FROM watch_launch_path")}
    print(f"\nwatch_launch_path (scorer reserves at fixed seconds): {len(lpp)} pools; seconds: "
          + ", ".join(f"{s}:{n}" for s, n in sorted(lp.items())[:20]))

    fl, span, payers = set(), [], 0
    for p, d in q(c, "SELECT pool, data FROM watch_flurry"):
        try:
            r = json.loads(d)
        except Exception:
            continue
        rec = r.get("rec") or r
        txs = rec.get("txs") or []
        if txs:
            fl.add(p)
            span.append(max(t[0] for t in txs))
            payers += any(len(t) > 2 and t[2] for t in txs)
    print(f"\nwatch_flurry (flows-cache, per-tx payers): {len(fl)} pools ({payers} with payers); "
          f"last tx at median {med(span)} s after creation")
    print(f"\noverlap: flurry & trade_path {len(fl & set(tp))}; flurry & launch_path {len(fl & lpp)}; "
          f"flurry & scored {len(fl & set(create))}")
    wp = q(c, "SELECT COUNT(*), SUM(pull_ts IS NOT NULL) FROM watch_pulls")
    if wp:
        print(f"watch_pulls: {wp[0][0]} pools checked, {wp[0][1]} with an LP pull found")
    fp = {p for (p,) in q(c, "SELECT pool FROM watch_pulls")}
    print(f"flurry pools with a pull check: {len(fl & fp)}")


if __name__ == "__main__":
    main()
