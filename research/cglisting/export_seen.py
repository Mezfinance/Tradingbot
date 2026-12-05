"""GeckoTerminal-appearance study, step 1 (Fly helper machine in the supermeme app; free, no Helius).

The 6-minute (sz/early) books learned about a pool when it showed up in CoinGecko's on-chain API (GeckoTerminal
/networks/solana/new_pools, polled every 30 s by the watcher). watch.db keeps, per pool, GeckoTerminal's
pool_created_at (`created_ts`) and when our poll first saw it (`seen_ts`). seen_ts - created_ts is the pool age at
which the pool appeared to us via GeckoTerminal (an upper bound by up to ~30 s plus any rate-limit delay).

The supermeme machine stays stopped: this downloads the newest daily watch.db backup from the app bucket
(watch/watch-YYYY-MM-DD.db.gz, needs BUCKET_NAME + AWS_* secrets, which every machine in the app gets), then writes

  gt_seen.json.gz   {pool: [mint, dex, created_ts, seen_ts, pulled_ts or 0 or null, first_snapshot]}
                    for every hand-made pumpswap pool (dex 'pumpswap', mint not ending 'pump');
                    pulled_ts = watch_launch_live.pulled_ts (0 = scored, not pulled; null = never scored)
  flows-cache-new.jsonl.gz   (with --flurry) the watch_flurry per-tx cache, same shape as flows-cache.jsonl

and prints the appearance-age distribution.

    python export_seen.py --list                      # show backups and sizes, free disk
    python export_seen.py [--key watch/watch-2026-12-05.db.gz] [--flurry] --out /tmp/cg
"""
import argparse
import gzip
import json
import os
import shutil
import sqlite3
import sys


def bucket():
    sys.path.insert(0, "/app")
    from tradingbot.backups import s3_client  # same client the watcher uploads with
    c = s3_client()
    if c is None:
        raise SystemExit("no bucket: BUCKET_NAME / AWS_ACCESS_KEY_ID missing or boto3 not installed")
    return c, os.environ["BUCKET_NAME"]


def list_backups(c, b):
    out, token = [], None
    while True:
        kw = {"Bucket": b, "Prefix": "watch/"}
        if token:
            kw["ContinuationToken"] = token
        r = c.list_objects_v2(**kw)
        out += [(o["Key"], o["Size"]) for o in r.get("Contents", [])]
        if not r.get("IsTruncated"):
            return sorted(out)
        token = r["NextContinuationToken"]


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--key")
    ap.add_argument("--flurry", action="store_true")
    ap.add_argument("--db", help="use this watch.db instead of downloading")
    ap.add_argument("--out", default="/tmp/cg")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    free = shutil.disk_usage(a.out).free
    print(f"free disk at {a.out}: {free/1e9:.1f} GB", flush=True)

    db = a.db
    if not db:
        c, b = bucket()
        keys = list_backups(c, b)
        for k, s in keys[-10:]:
            print(f"  {k}  {s/1e6:,.0f} MB (gz)")
        if a.list:
            return 0
        key = a.key or (keys[-1][0] if keys else None)
        if not key:
            print("no watch backups in the bucket")
            return 1
        gz = os.path.join(a.out, "watch.db.gz")
        db = os.path.join(a.out, "watch.db")
        print(f"downloading {key} ...", flush=True)
        c.download_file(b, key, gz)
        print(f"gunzip -> {db} ...", flush=True)
        with gzip.open(gz, "rb") as src, open(db, "wb") as dst:
            while True:
                chunk = src.read(1 << 22)
                if not chunk:
                    break
                dst.write(chunk)
                if shutil.disk_usage(a.out).free < 300e6:
                    print("ABORT: under 300 MB disk left while unpacking; rerun on a machine with more disk")
                    return 1
        os.unlink(gz)
        print(f"watch.db {os.path.getsize(db)/1e9:.2f} GB", flush=True)

    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    pulled = {}
    if "watch_launch_live" in tables:
        pulled = {p: (t or 0) for p, t in con.execute("SELECT pool, pulled_ts FROM watch_launch_live")}
    out, lags = {}, []
    for pool, mint, dex, ct, st, first in con.execute(
            "SELECT pool, mint, dex, created_ts, seen_ts, first FROM watch_pools WHERE dex='pumpswap'"):
        if not mint or mint.endswith("pump"):
            continue
        try:
            fj = json.loads(first) if first else None
        except ValueError:
            fj = None
        out[pool] = [mint, dex, ct, st, pulled.get(pool), fj]
        lags.append(st - ct)
    path = os.path.join(a.out, "gt_seen.json.gz")
    with gzip.open(path, "wt") as fh:
        json.dump(out, fh)
    cts = [v[2] for v in out.values()]
    print(f"\nhand-made pumpswap pools in watch_pools: {len(out)}  (scored by the launch scorer: "
          f"{sum(1 for v in out.values() if v[4] is not None)})")
    if cts:
        import time
        f = lambda t: time.strftime("%Y-%m-%d %H:%M", time.gmtime(t))
        print(f"created {f(min(cts))} .. {f(max(cts))} UTC")
    print("pool age when first seen via GeckoTerminal (seen_ts - created_ts), seconds:")
    for q in (0.1, 0.25, 0.5, 0.75, 0.9, 0.99):
        print(f"  p{int(q*100):02d} {pct(lags, q):8.0f}")
    for lo, hi in ((-1e9, 0), (0, 30), (30, 60), (60, 90), (90, 120), (120, 180), (180, 300), (300, 900), (900, 1e12)):
        n = sum(1 for x in lags if lo <= x < hi)
        print(f"  {lo:>6.0f}..{hi:<6.0f} s  {n:6d}  {100*n/max(1,len(lags)):5.1f}%")
    print(f"wrote {path}  ({os.path.getsize(path)/1e6:.1f} MB)", flush=True)

    if a.flurry and "watch_flurry" in tables:
        fp = os.path.join(a.out, "flows-cache-new.jsonl.gz")
        n = 0
        with gzip.open(fp, "wt") as fh:
            for pool, data in con.execute("SELECT pool, data FROM watch_flurry"):
                try:
                    rec = json.loads(data)
                except (TypeError, ValueError):
                    continue
                if not isinstance(rec, dict) or not rec.get("txs"):
                    continue
                fh.write(json.dumps({"pool": pool, "token_mint": rec.get("token_mint") or pool,
                                     "create_ts": rec.get("create_ts") or 0, "rec": rec}) + "\n")
                n += 1
        print(f"wrote {fp}: {n} pools ({os.path.getsize(fp)/1e6:.1f} MB)", flush=True)
    print("done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
