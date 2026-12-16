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


def migration_check(rec, a):
    """'' when the first successful row is a deposit into empty vaults of seed-lo..hi SOL and tok-lo..hi tokens."""
    for r in rec.get("txs") or []:
        if len(r) > 8 and r[8]:
            continue
        td, sd, ta, sa = r[3] or 0.0, r[4] or 0.0, r[5] or 0.0, r[6] or 0.0
        if not (td > 0 and sd > 0 and abs(sa - sd) <= 1e-6 * max(1.0, sa) and abs(ta - td) <= 1e-6 * max(1.0, ta)):
            return "no-creation-tx"
        if not (a.seed_lo <= sa <= a.seed_hi):
            return "seed-sol-%.2f" % sa
        if not (a.tok_lo <= ta <= a.tok_hi):
            return "seed-tok-%.4g" % ta
        return ""
    return "no-rows"


JITO_TIP = {"96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
            "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
            "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
            "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"}


def slot_c_extras(txs, slots=2):
    """Who competes in the migration slot (12-16, Jerome: what would landing first take?). For every tx (failed
    too) in the first `slots` slots, in history order: [slot offset, payer, fee lamports (base + priority), Jito tip
    lamports (paid to the 8 Jito tip accounts; Helius Sender tips land there too), failed, tx index in block or
    None]."""
    out, c = [], None
    for tx in txs:
        sl = tx.get("slot")
        if sl is None:
            continue
        if c is None:
            c = sl
        if sl - c >= slots:
            break
        meta = tx.get("meta") or {}
        keys = he._keys(tx)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        tip = sum(post[i] - pre[i] for i, k in enumerate(keys)
                  if k in JITO_TIP and i < len(pre) and i < len(post) and post[i] > pre[i])
        out.append([sl - c, keys[0] if keys else None, meta.get("fee"), tip, meta.get("err") is not None,
                    tx.get("transactionIndex", tx.get("indexWithinBlock"))])
    return out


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
    ap.add_argument("--migrations-only", action="store_true",
                    help="12-16 graduation snipe: read page 1 first (10 credits) and keep only pools whose creation tx "
                         "seeds --seed-lo..--seed-hi SOL and --tok-lo..--tok-hi tokens (pump.fun MigrateV2); others "
                         "go to OUT.skip so --resume never pays for them again; --max-pools counts kept pools")
    ap.add_argument("--seed-lo", type=float, default=50.0)
    ap.add_argument("--seed-hi", type=float, default=100.0)
    ap.add_argument("--tok-lo", type=float, default=1.9e8)
    ap.add_argument("--tok-hi", type=float, default=2.2e8)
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
    done, notmig = set(), set()
    skip_path = a.out + ".skip"
    if a.resume and os.path.exists(a.out):
        for line in open(a.out):
            try:
                done.add(json.loads(line)["pool"])
            except (ValueError, KeyError):
                pass
    if a.resume and os.path.exists(skip_path):
        notmig = {ln.split()[0] for ln in open(skip_path) if ln.strip()}
    if a.migrations_only:
        print("migrations only: %d kept, %d known non-migrations from earlier runs" % (len(done), len(notmig)),
              flush=True)
    credits, wrote, skipped, nm = 0, 0, 0, 0
    with open(a.out, "a") as fh, open(skip_path, "a") as fs:
        for pool, mint, ts in rows:
            if wrote + len(done) >= a.max_pools:
                break
            if pool in done or pool in notmig:
                continue
            if credits + a.max_pages * 10 > a.max_credits:
                print("credit cap reached", flush=True)
                break
            before = hl.credits_used
            if a.migrations_only:
                txs, reached, ok = hl.history_from_start(pool, a.span_s, 1)
                credits += max(hl.credits_used - before, 10)
                if not ok or not txs:
                    skipped += 1
                    continue
                why = migration_check(he.launch_record(txs, pool, mint, window_s=a.span_s), a)
                if why:
                    fs.write("%s %s\n" % (pool, why))
                    fs.flush()
                    nm += 1
                    if nm % 100 == 0:
                        print("non-migrations %d, kept %d, credits ~%d" % (nm, wrote, credits), flush=True)
                    continue
                if not reached:
                    before = hl.credits_used
                    txs, _reached, ok = hl.history_from_start(pool, a.span_s, a.max_pages)
                    credits += max(hl.credits_used - before, 10)
            else:
                txs, _reached, ok = hl.history_from_start(pool, a.span_s, a.max_pages)
                credits += max(hl.credits_used - before, 10)
            if not ok or not txs:
                skipped += 1
                continue
            rec = he.launch_record(txs, pool, mint, window_s=a.span_s)
            if not rec.get("txs"):
                skipped += 1
                continue
            if a.migrations_only:
                rec["slotc"] = slot_c_extras(txs)
            fh.write(json.dumps({"pool": pool, "token_mint": mint, "create_ts": rec.get("create_ts") or ts,
                                 "kind": a.kind, "rec": rec}) + "\n")
            fh.flush()
            wrote += 1
            if wrote % 25 == 0:
                print("wrote %d pools, skipped %d, credits ~%d" % (wrote, skipped, credits), flush=True)
    print("done: wrote %d, skipped %d, non-migrations %d, credits ~%d -> %s" % (wrote, skipped, nm, credits, a.out),
          flush=True)
    return 0


if __name__ == "__main__":
    main()
