"""Slot-level flows for pump.fun GRADUATED pumpswap pools (12-04, Jerome: does the clock-buys 4%+ rule hold on a
bigger pumpswap universe, with volume bots in graduations too?). Every flows file so far is hand-made only (the
merge and the scorer drop mints ending in 'pump'), so this fetches a sample of graduations from watch.db.

Run on Fly (supermeme) with the MAIN key from the environment (HELIUS_API_KEY), never the backup key:
    python research/gradflows/fetch_grad.py --dry-run                     # selection only, no Helius
    python research/gradflows/fetch_grad.py --max-pools 300 --max-credits 30000 --out /data/gradflows/flows-grad.jsonl

Selection: watch_pools rows with dex 'pumpswap' and a mint ending in 'pump', created in the last --days, in a stable
hash order (a credit cap leaves an even sample). Each pool's first --span-s seconds from its first transaction are
read with history_from_start (up to --max-pages pages of 100 txs, 10 credits a page) and written as a Helius
launch_record rec, the same shape as flows-cache.jsonl, so `wash_rhythm` reads it as is:
    {"pool", "token_mint", "create_ts", "kind": "grad", "rec": {...}}
--kind handmade fetches the same window for hand-made pools of the same days instead (a same-period control).
Streams one line per pool; --resume skips pools already in --out. Read only on chain.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tradingbot.data import helius as he  # noqa: E402


def select(db, days, kind, now=None):
    now = now or time.time()
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    rows = con.execute("SELECT pool, mint, created_ts FROM watch_pools WHERE dex = 'pumpswap' AND created_ts >= ?",
                       (now - days * 86400,)).fetchall()
    con.close()
    want = (lambda m: m.endswith("pump")) if kind == "grad" else (lambda m: not m.endswith("pump"))
    rows = [r for r in rows if r[1] and want(r[1])]
    rows.sort(key=lambda r: hashlib.sha1(("grad:" + r[0]).encode()).hexdigest())
    return rows


WEEK = 7 * 86400
MONDAY0 = 4 * 86400                     # 1970-01-05 00:00 UTC was a Monday


def week_of(ts):
    return int((ts - MONDAY0) // WEEK)


def week_label(w):
    return time.strftime("%Y-%m-%d", time.gmtime(MONDAY0 + w * WEEK))


def per_week(rows, n):
    """At most n pools per UTC week (Monday start), keeping the hash order inside a week, then dealt round robin
    across weeks so a credit cap stops with every week evenly covered. Returns (rows, {week: (available, kept)})."""
    by = {}
    for r in rows:
        by.setdefault(week_of(r[2]), []).append(r)
    counts = {w: (len(v), min(n, len(v))) for w, v in by.items()}
    lists = [by[w][:n] for w in sorted(by)]
    out = []
    for i in range(max((len(x) for x in lists), default=0)):
        out += [x[i] for x in lists if i < len(x)]
    return out, counts


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--out", default="/data/gradflows/flows-grad.jsonl")
    ap.add_argument("--kind", choices=("grad", "handmade"), default="grad")
    ap.add_argument("--days", type=float, default=14)
    ap.add_argument("--span-s", type=float, default=180.0, help="seconds from the first tx (flows-cache uses 180)")
    ap.add_argument("--max-pools", type=int, default=300)
    ap.add_argument("--max-pages", type=int, default=10)
    ap.add_argument("--max-credits", type=int, default=30000)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--per-week", type=int, default=0,
                    help="at most N pools per UTC week, dealt round robin across weeks (history over time)")
    ap.add_argument("--credits-per-pool", type=float, default=71.0, help="dry-run estimate (12-04 grad run: ~71)")
    ap.add_argument("--pools", help="file with one pool per line (export_ops.py --pools-out): fetch exactly these, "
                                    "in file order, if they are in the --days window of --kind")
    a = ap.parse_args(argv)
    rows = select(a.db, a.days, a.kind)
    print("%d %s pumpswap pools in watch.db over %g d" % (len(rows), a.kind, a.days), flush=True)
    if a.pools:
        want = [ln.strip() for ln in open(a.pools) if ln.strip()]
        by = {r[0]: r for r in rows}
        rows = [by[p] for p in want if p in by]
        print("--pools: %d listed, %d found in the window; ~%d credits for all (cap %d)" % (
            len(want), len(rows), len(rows) * a.credits_per_pool, a.max_credits), flush=True)
    if a.per_week:
        rows, counts = per_week(rows, a.per_week)
        for w in sorted(counts):
            print("  week of %s: %6d pools, take %d" % (week_label(w), counts[w][0], counts[w][1]))
        k = min(len(rows), a.max_pools)
        print("selected %d pools over %d weeks; first %d would cost ~%d credits (cap %d)" % (
            len(rows), len(counts), k, k * a.credits_per_pool, a.max_credits), flush=True)
    if a.dry_run:
        for p, m, ts in rows[:10]:
            print("  %s %s %s" % (p, m, time.strftime("%m-%d %H:%M", time.gmtime(ts))))
        print("would fetch up to %d pools, <= %d credits (%d per pool max)" % (
            min(a.max_pools, len(rows)), a.max_credits, a.max_pages * 10))
        return 0
    key = os.environ.get("HELIUS_API_KEY", "")
    if not key:
        raise SystemExit("HELIUS_API_KEY is not set (main key only)")
    hl = he.Helius(api_key=key)                       # a fixed key never falls back to the backup
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    done = set()
    if a.resume and os.path.exists(a.out):
        for line in open(a.out):
            try:
                done.add(json.loads(line)["pool"])
            except (ValueError, KeyError):
                pass
    credits, wrote, skipped = 0, 0, 0
    with open(a.out, "a") as fh:
        for pool, mint, ts in rows:
            if wrote + len(done) >= a.max_pools:
                break
            if pool in done:
                continue
            if credits + a.max_pages * 10 > a.max_credits:
                print("credit cap reached", flush=True)
                break
            before = hl.credits_used
            txs, _reached, ok = hl.history_from_start(pool, a.span_s, a.max_pages)
            credits += max(hl.credits_used - before, 10)
            if not ok or not txs:
                skipped += 1
                continue
            rec = he.launch_record(txs, pool, mint, window_s=a.span_s)
            if not rec.get("txs"):
                skipped += 1
                continue
            fh.write(json.dumps({"pool": pool, "token_mint": mint, "create_ts": rec.get("create_ts") or ts,
                                 "kind": a.kind, "rec": rec}) + "\n")
            fh.flush()
            wrote += 1
            if wrote % 25 == 0:
                print("wrote %d pools, skipped %d, credits ~%d" % (wrote, skipped, credits), flush=True)
    print("done: wrote %d, skipped %d, credits ~%d -> %s" % (wrote, skipped, credits, a.out), flush=True)
    return 0


if __name__ == "__main__":
    main()
