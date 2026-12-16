"""Can anything known early pick the 100x memecoins? (Jerome 12-14, after the BROK question.)

Survivorship-free: the universe is EVERY graduation the watcher saw (graduations were kept 100%, unlike curves),
not a list of winners. For each one we take the factors known at a checkpoint (default 60 min after graduation,
also 1440 min) from the existing no-peeking feature pipeline (`watch_analysis.build_dataset`: GeckoTerminal
snapshot numbers, token info (holders, dev holding, socials, gt_score), pump.fun state + creator history, Helius
bundles/snipers/holder concentration where fetched, Jupiter organic score, RugCheck, attention lists, narrative...)
and the outcome AFTER the checkpoint: the best 5-min close in the next 24 h (watch.db candles) joined with
GeckoTerminal DAILY candles up to today (free API, one call per pool).

Stages (each resumable; every file written atomically or appended line by line):

  export   (Fly helper, needs /app + bucket secrets) newest watch.db backup -> DIR/rows_<age>.jsonl.gz
           (graduation pools only, one row per mint, features + p0/mcap0/liq0 + 24 h labels)
           python hx.py export --out /tmp/hx [--ages 60,1440] [--since-days N] [--key watch/watch-...db.gz]
           [--chunk-days 7] [--warmup-days 3]: 12-15 the whole-DB build was OOM-killed on an 8 GB helper (4.9 GB
           watch.db), so each 7-day window of pool creation times runs in its own process on a slim copy of the DB
           (window pools + same-mint pools + --warmup-days of look-back history), writes DIR/parts/*_wNN files
           atomically and deletes its slim copy; a rerun skips finished windows; parts are joined at the end.
           Look-back features (developer record, theme heat) see --warmup-days of history, not the whole file.
           also DIR/rows_curve_<age>.jsonl.gz = PRE-graduation checkpoint (12-15, Jerome): pump.fun bonding-curve
           pools (the watcher kept a stable 20% sample of curves) at <age> min after the curve was created whose
           market cap then was >= --curve-min-mcap (default $20k; graduation is ~$70k), tagged graduated 0/1;
           their outcome is read on the graduated pool when the coin graduated, else on the curve pool
           (python hx.py export --out /tmp/hx --ages 5,15,60 --curve-only rebuilds just these)
  outcome  (anywhere with internet) GeckoTerminal daily candles per pool -> DIR/outcomes.jsonl (append, resumes)
           python hx.py outcome --dir /tmp/hx [--pace 2.2] [--shard k/n]
           12-16 (GT 429s, ~200 pools/h on one IP): no fetch for pools the 24 h label already settles (rugged in 24 h,
           curve pools that never graduated), pseudo-random fetch order (report on a partial run = fair sample;
           report drops unfetched rows unless --keep-unfetched), adaptive pace, --shard k/n splits pools across
           machines/IPs (each writes outcomes_s<k>of<n>.jsonl; copy them into one DIR, every outcomes*.jsonl is read)
  outcome-helius (12-16, Jerome: GT throttled to ~240 pools/h per IP) the same daily path from Helius (MAIN key in
           env HELIUS_API_KEY): per pool the newest tx, the tx at the checkpoint (vault balances = anchor price), then
           the last tx before each sample time (daily to day 14, every 2 days to 30, every 4 after) up to the pool's
           last activity; closes = p0 x on-chain price ratio (x SOL/USD ratio, Coinbase daily), close 0 once the quote
           side is < $500 (pulled); O=H=L=C so ladder/high numbers become close-based (conservative). 10 credits a
           call, ~2-10 calls a pool; --max-credits hard stop; writes outcomes_hel*.jsonl; report prefers it (--src)
           python hx.py outcome-helius --dir /tmp/hx [--probe 20] [--rps 8 --workers 8] [--max-credits 3000000]
  report   (stdlib) base rates, univariate lift, single + paired threshold rules picked on one time half and
           scored on the other (both directions), and the trade result after costs for the best rules
           python hx.py report --dir /tmp/hx [--age 60] [--label 100] [--horizon td] [--universe grad|curve]
                                [--mcap-lo X --mcap-hi Y]  (checkpoint market-cap band, e.g. the $100k-$1M zone)

Label = best CLOSE after the checkpoint >= label x the checkpoint price (closes, not wicks: one print in a thin
pool is a trade nobody else could sell into). Horizons: 7 (7 days), 30 (30 days, only pools old enough), td (to the
day the outcome was fetched).
"""
import argparse
import gzip
import json
import math
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

DAY = 86400
LAUNCHPAD_DEXES = {"pump-fun", "meteora-dbc", "raydium-launchlab", "letsbonk", "moonshot", "moonit", "boop-fun",
                   "bags-fm", "stonkfun"}
SUFFIXES = ("pump", "bonk")
SKIP_KEYS = {"pool", "mint", "dex", "created_ts", "age", "hel_selection", "x_selection", "p0", "mcap0", "liq0",
             "best_mult", "best_close_mult", "worst_mult", "pump2x", "pump5x", "clean2x", "trade_ret", "rugged",
             "launchpad", "dex_pumpfun", "dex_launchlab", "dex_bags", "dex_meteora_dbc"}


def atomic_write_gz(path, lines):
    tmp = path + ".tmp"
    with gzip.open(tmp, "wt") as fh:
        for ln in lines:
            fh.write(ln + "\n")
    os.replace(tmp, path)


def read_jsonl(path):
    op = gzip.open if path.endswith(".gz") else open
    out = []
    with op(path, "rt") as fh:
        for ln in fh:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass  # torn last line after a crash
    return out


# ---------------------------------------------------------------- export (Fly helper)
def stage_export(a):
    sys.path.insert(0, "/app")
    os.makedirs(a.out, exist_ok=True)
    db = a.db or os.path.join(a.out, "watch.db")
    if not os.path.exists(db):
        from tradingbot.backups import s3_client
        c = s3_client()
        if c is None:
            raise SystemExit("no bucket: BUCKET_NAME / AWS_ACCESS_KEY_ID missing")
        b = os.environ["BUCKET_NAME"]
        keys, tok = [], None
        while True:
            kw = {"Bucket": b, "Prefix": "watch/"}
            if tok:
                kw["ContinuationToken"] = tok
            r = c.list_objects_v2(**kw)
            keys += [(o["Key"], o["Size"]) for o in r.get("Contents", [])]
            if not r.get("IsTruncated"):
                break
            tok = r["NextContinuationToken"]
        keys.sort()
        for k, s in keys[-5:]:
            print(f"  {k}  {s/1e6:,.0f} MB gz", flush=True)
        key = a.key or keys[-1][0]
        print(f"free disk {shutil.disk_usage(a.out).free/1e9:.1f} GB; downloading {key}", flush=True)
        gz = db + ".gz"
        c.download_file(b, key, gz)
        with gzip.open(gz, "rb") as src, open(db + ".tmp", "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 22)
        os.replace(db + ".tmp", db)
        os.unlink(gz)
    print(f"watch.db {os.path.getsize(db)/1e9:.2f} GB", flush=True)

    from tradingbot.watcher import WatchStore
    from tradingbot import watch_analysis as wa
    store = WatchStore(db)
    lo, hi = store.query("SELECT MIN(created_ts) AS lo, MAX(created_ts) AS hi FROM watch_pools")[0]
    print(f"pools created {time.strftime('%Y-%m-%d', time.gmtime(lo))} .. "
          f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(hi))} UTC", flush=True)
    # graduation pools: a launchpad mint suffix or a launchpad sibling pool of the same mint; first pool per mint
    pad_mints = {r["mint"] for r in store.query(
        "SELECT DISTINCT mint FROM watch_pools WHERE dex IN (%s)" % ",".join("?" * len(LAUNCHPAD_DEXES)),
        tuple(LAUNCHPAD_DEXES))}
    first_pool = {}
    for r in store.query("SELECT pool, mint, dex, created_ts FROM watch_pools ORDER BY created_ts"):
        if r["dex"] in LAUNCHPAD_DEXES or not r["mint"]:
            continue
        if not (r["mint"].endswith(SUFFIXES) or r["mint"] in pad_mints):
            continue
        first_pool.setdefault(r["mint"], (r["pool"], r["dex"], r["created_ts"]))
    grads = {v[0] for v in first_pool.values()}
    by_dex = {}
    for v in first_pool.values():
        by_dex[v[1]] = by_dex.get(v[1], 0) + 1
    days = max(1.0, (hi - lo) / DAY)
    print(f"graduation pools (first per mint): {len(grads)} = {len(grads)/days:.0f}/day; by dex {by_dex}", flush=True)

    # pool list for the outcome stage (all graduations) + grad_of for the window workers
    plist = os.path.join(a.out, "grads.jsonl.gz")
    atomic_write_gz(plist, [json.dumps({"pool": p, "mint": m, "dex": d, "created_ts": t})
                            for m, (p, d, t) in first_pool.items()])
    now = wa.data_now(store)
    store.db.close()
    del store, first_pool, grads, pad_mints
    ages = [int(x) for x in a.ages.split(",")]
    start = (hi - a.since_days * DAY) if a.since_days else lo
    step = a.chunk_days * DAY
    wins = []
    w0 = start
    while w0 <= hi:
        wins.append((len(wins), w0, min(w0 + step, hi + 1)))
        w0 += step
    print(f"{len(wins)} windows of {a.chunk_days:g} days (each in its own process; finished parts are kept, "
          f"a rerun resumes); {mem()}", flush=True)
    for k, w0, w1 in wins:
        if all(os.path.exists(f) for age in ages for f in part_files(a.out, k, age, a.curve_only)):
            print(f"window {k}: done earlier, skipped", flush=True)
            continue
        cmd = [sys.executable, "-u", os.path.abspath(__file__), "export-window", "--src", db, "--out", a.out,
               "--k", str(k), "--lo", repr(w0), "--hi", repr(w1), "--now", repr(now), "--ages", a.ages,
               "--curve-min-mcap", repr(a.curve_min_mcap), "--warmup-days", repr(a.warmup_days)] + (["--curve-only"] if a.curve_only else [])
        t0 = time.time()
        rc = subprocess.call(cmd)
        if rc != 0:
            why = ("killed by signal 9: almost always OUT OF MEMORY; rerun the same command with a smaller "
                   "--chunk-days (finished windows are kept)") if rc in (-9, 137) else f"exit code {rc}"
            raise SystemExit(f"window {k} failed after {time.time()-t0:.0f} s: {why}")
    for age in ages:
        for kind in (["curve"] if a.curve_only else ["curve", "grad"]):
            final = os.path.join(a.out, f"rows_curve_{age}.jsonl.gz" if kind == "curve" else f"rows_{age}.jsonl.gz")
            n = 0

            def lines():
                nonlocal n
                for k, _w0, _w1 in wins:
                    f = part_files(a.out, k, age, False)[0 if kind == "curve" else 1]
                    with gzip.open(f, "rt") as fh:
                        for ln in fh:
                            n += 1
                            yield ln.rstrip("\n")
            atomic_write_gz(final, lines())
            print(f"age {age}: {n} {kind} rows -> {final} ({os.path.getsize(final)/1e6:.1f} MB)", flush=True)
    print(f"wrote {plist}\ndone", flush=True)


def mem():
    """Resident memory now and peak (Linux), for the log."""
    try:
        d = dict(ln.split(":", 1) for ln in open("/proc/self/status") if ":" in ln)
        return f"RSS {int(d['VmRSS'].split()[0])/1e6:.2f} GB (peak {int(d['VmHWM'].split()[0])/1e6:.2f} GB)"
    except (OSError, KeyError, ValueError):
        return "RSS ?"


def part_files(out, k, age, curve_only):
    c = os.path.join(out, "parts", f"curve_{age}_w{k:02d}.jsonl.gz")
    g = os.path.join(out, "parts", f"grad_{age}_w{k:02d}.jsonl.gz")
    return [c] if curve_only else [c, g]


def slim_db(src, dst, lo, hi):
    """Copy of watch.db holding only pools created in [lo, hi) plus every other pool of the same mints (rows of
    every table with a pool column); attention lists cut to [lo, hi + 3 days]; other tables copied whole.
    build_dataset then loads one window instead of the whole 5 GB file."""
    tmp = dst + ".tmp"
    for f in (tmp, tmp + "-journal"):
        if os.path.exists(f):
            os.unlink(f)
    con = sqlite3.connect(tmp)
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("ATTACH DATABASE ? AS s", (src,))
    con.execute("CREATE TEMP TABLE wm AS SELECT DISTINCT mint FROM s.watch_pools "
                "WHERE created_ts >= ? AND created_ts < ? AND mint IS NOT NULL", (lo, hi))
    con.execute("CREATE TEMP TABLE pp(pool TEXT PRIMARY KEY)")
    con.execute("INSERT OR IGNORE INTO pp SELECT pool FROM s.watch_pools WHERE created_ts >= ? AND created_ts < ?",
                (lo, hi))
    con.execute("INSERT OR IGNORE INTO pp SELECT pool FROM s.watch_pools WHERE mint IN (SELECT mint FROM wm)")
    objs = con.execute("SELECT type, name, tbl_name, sql FROM s.sqlite_master WHERE sql IS NOT NULL").fetchall()
    for typ, name, _tbl, sql in objs:
        if typ != "table" or name.startswith("sqlite_"):
            continue
        con.execute(sql)
        cols = [r[1] for r in con.execute(f'PRAGMA s.table_info("{name}")')]
        if "pool" in cols:
            con.execute(f'INSERT INTO main."{name}" SELECT * FROM s."{name}" WHERE pool IN (SELECT pool FROM pp)')
        elif name == "watch_lists":
            con.execute('INSERT INTO main.watch_lists SELECT * FROM s.watch_lists WHERE ts >= ? AND ts <= ?',
                        (lo, hi + 3 * DAY))
        else:
            con.execute(f'INSERT INTO main."{name}" SELECT * FROM s."{name}"')
        con.commit()
    for typ, name, _tbl, sql in objs:
        if typ == "index" and not name.startswith("sqlite_"):
            con.execute(sql)
    n = con.execute("SELECT COUNT(*) FROM pp").fetchone()[0]
    con.commit()
    con.execute("DETACH DATABASE s")
    con.close()
    os.replace(tmp, dst)
    return n


def stage_export_window(a):
    """One window [lo, hi) of pool creation times, in its own process so its memory is returned at exit."""
    sys.path.insert(0, "/app")
    from tradingbot.watcher import WatchStore
    from tradingbot import watch_analysis as wa
    os.makedirs(os.path.join(a.out, "parts"), exist_ok=True)
    k, lo, hi = a.k, a.lo, a.hi
    tag = f"window {k} ({time.strftime('%m-%d', time.gmtime(lo))}..{time.strftime('%m-%d', time.gmtime(hi))})"
    grad_of = {r["mint"]: r["pool"] for r in read_jsonl(os.path.join(a.out, "grads.jsonl.gz"))}
    grads = set(grad_of.values())
    slim = os.path.join(a.out, f"slim_w{k:02d}.db")
    t0 = time.time()
    if not os.path.exists(slim):  # look-back history (developer record, theme heat): --warmup-days before lo
        n = slim_db(a.src, slim, lo - a.warmup_days * DAY, hi)
        print(f"{tag}: slim db {os.path.getsize(slim)/1e9:.2f} GB, {n} pools ({time.time()-t0:.0f} s)", flush=True)
    store = WatchStore(slim)
    shared = {}
    for age in [int(x) for x in a.ages.split(",")]:
        files = part_files(a.out, k, age, a.curve_only)
        if all(os.path.exists(f) for f in files):
            continue
        t1 = time.time()
        rows = wa.build_dataset(store, age, now=a.now, shared=shared, since=lo - a.warmup_days * DAY)
        rows = [r for r in rows if lo <= r["created_ts"] < hi]  # mint siblings outside the window belong elsewhere
        snaps = shared["snaps"]
        cur, out = [], []
        for r in rows:
            d = snaps[r["pool"]][age][1]
            if r.get("dex") == "pump-fun":
                mc = d.get("mcap") or d.get("fdv")
                try:
                    mc = float(mc)
                except (TypeError, ValueError):
                    continue
                if mc < a.curve_min_mcap:
                    continue
                c = dict(r)
                c["p0"], c["mcap0"], c["liq0"] = d.get("price"), mc, d.get("liq")
                c["out_pool"] = grad_of.get(r["mint"]) or r["pool"]
                c["graduated"] = int(r["mint"] in grad_of)
                cur.append(json.dumps(c, default=str))
            elif r["pool"] in grads:
                r["p0"], r["mcap0"], r["liq0"] = d.get("price"), d.get("mcap") or d.get("fdv"), d.get("liq")
                out.append(json.dumps(r, default=str))
        if not a.curve_only:
            atomic_write_gz(files[1], out)
        atomic_write_gz(files[0], cur)  # written last: its presence marks the age done
        print(f"{tag} age {age}: {len(rows)} rows, {len(out)} graduations, {len(cur)} curves >= "
              f"${a.curve_min_mcap:,.0f} ({time.time()-t1:.0f} s, {mem()})", flush=True)
    store.db.close()
    if all(os.path.exists(f) for age in a.ages.split(",") for f in part_files(a.out, k, int(age), a.curve_only)):
        os.unlink(slim)


# ---------------------------------------------------------------- outcome (GeckoTerminal daily candles)
def gt_daily(pool, mint, timeout=20):
    url = (f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/day"
           f"?aggregate=1&limit=1000&currency=usd&token={mint}")
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0 research"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    rows = ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    return sorted(rows, key=lambda x: x[0])


def no_fetch(r):
    """Rows whose 24 h label already settles every multiple the report asks about, so no daily candles are fetched:
    a pool emptied within 24 h with no trading after (rugged) and a curve pool that never graduated in the data
    (still on the bonding curve: capped at ~3.5x from a $20k checkpoint)."""
    if r.get("rugged") is True:
        return "rug24"
    if "graduated" in r and not r.get("graduated"):
        return "curve_ungrad"
    return None


def hkey(pool):
    import hashlib
    return int(hashlib.sha1(pool.encode()).hexdigest()[:12], 16)


def outcome_files(d):
    return sorted(os.path.join(d, f) for f in os.listdir(d) if f.startswith("outcomes") and f.endswith(".jsonl"))


def stage_outcome(a):
    rows_files = [f for f in os.listdir(a.dir) if f.startswith("rows_") and f.endswith(".jsonl.gz")]
    want, skip_all = {}, {}
    for f in sorted(rows_files, key=lambda f: "curve" in f):  # graduations first, then curve rows
        for r in read_jsonl(os.path.join(a.dir, f)):
            p = r.get("out_pool") or r["pool"]
            want.setdefault(p, r["mint"])
            why = no_fetch(r)
            skip_all[p] = (skip_all.get(p, why) and why)  # skipped only if EVERY row of the pool says so
    skipped = {p for p, w in skip_all.items() if w}
    n_shard, k_shard = 1, 0
    if a.shard:
        k_shard, n_shard = (int(x) for x in a.shard.split("/"))
    path = os.path.join(a.dir, "outcomes.jsonl" if n_shard == 1 else f"outcomes_s{k_shard}of{n_shard}.jsonl")
    done = set()
    for f in outcome_files(a.dir):  # any machine's results count (copy them here to skip them)
        done |= {r["pool"] for r in read_jsonl(f) if r.get("status") in ("ok", "404", "empty")}
    todo = [(p, m) for p, m in want.items() if p not in done and p not in skipped
            and hkey(p) % n_shard == k_shard]
    todo.sort(key=lambda pm: hkey(pm[0]) // n_shard)  # pseudo-random order: a partial run is a fair sample
    whys = {}
    for p in skipped:
        whys[skip_all[p]] = whys.get(skip_all[p], 0) + 1
    print(f"pools with rows {len(want)}; settled by the 24 h label (no fetch) {len(skipped)} {whys}; "
          f"done {len(done)}; shard {k_shard}/{n_shard} to fetch {len(todo)}", flush=True)
    pace, cool, errs, ok_run, t0, n_ok = a.pace, 30, 0, 0, time.time(), 0
    with open(path, "a") as fh:
        for i, (pool, mint) in enumerate(todo):
            while True:
                try:
                    c = gt_daily(pool, mint)
                    rec = {"pool": pool, "status": "ok" if c else "empty", "t": time.time(), "c": c}
                    cool, errs = 30, 0
                    ok_run += 1
                    if ok_run >= 40 and pace > a.min_pace:  # adaptive: creep back toward the fastest pace
                        pace, ok_run = max(a.min_pace, pace * 0.9), 0
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        pace, ok_run = min(pace * 1.5, 30.0), 0
                        print(f"  429 at {i}: waiting {cool} s, pace now {pace:.1f} s", flush=True)
                        time.sleep(cool)
                        cool = min(cool * 2, 600)
                        continue
                    if e.code == 404:
                        rec = {"pool": pool, "status": "404", "t": time.time(), "c": []}
                        break
                    errs += 1
                    print(f"  HTTP {e.code} {pool}: retry in 30 s", flush=True)
                    time.sleep(30)
                except Exception as e:  # noqa: BLE001 (network/DNS: wait and retry the same pool)
                    errs += 1
                    w = min(600, 30 * errs)
                    print(f"  {type(e).__name__} {pool}: retry in {w} s", flush=True)
                    time.sleep(w)
                if errs >= 8:
                    rec = {"pool": pool, "status": "error", "t": time.time(), "c": []}
                    errs = 0
                    break
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            fh.flush()
            n_ok += 1
            if i % 25 == 0:
                os.fsync(fh.fileno())
                rate = n_ok / max(1.0, time.time() - t0) * 3600
                left = (len(todo) - i - 1) / max(rate, 1e-9)
                print(f"  {i+1}/{len(todo)} {time.strftime('%H:%M:%S')}  pace {pace:.1f} s  {rate:,.0f}/h  "
                      f"~{left:.1f} h left", flush=True)
            time.sleep(pace)
    print("done", flush=True)


# ---------------------------------------------------------------- outcome from Helius (12-16, GT 429s)
SOL_MINT = "So11111111111111111111111111111111111111112"
QUOTES = {SOL_MINT: "SOL", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USD",
          "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USD"}
HEL_CREDITS = 10  # getTransactionsForAddress, as booked by tradingbot/data/helius.py (HISTORY_CREDITS_PER_100)
DEAD_FRAC = 0.05  # quote reserve below this share of the checkpoint (or first read) quote reserve = pulled: close 0
# reserve product (token x quote) below this share of the checkpoint product = liquidity withdrawn: close 0. Swaps keep
# the product (fees raise it); an LP pull that empties the token side leaves a few lamports of SOL against ~0 tokens,
# which priced as quote/token reads as billions of x (12-16 probe: 2cKp 2.7e9x, CCc7)
DEAD_K_FRAC = 0.05
# (12-16: an absolute $500 floor zeroed every probe pool: many graduation pools hold only dust SOL, GT prices them too)


def sample_days(span_days):
    """Day offsets after the checkpoint to sample: daily to 14, every 2 days to 30, every 4 after."""
    out, k = [], 1
    while k <= span_days:
        out.append(k)
        k += 1 if k < 14 else (2 if k < 30 else 4)
    return out


class Hel:
    """Minimal Helius JSON-RPC client (key from env HELIUS_API_KEY = the MAIN key; never printed or logged)."""

    def __init__(self, rps, max_credits):
        import threading
        self.key = os.environ.get("HELIUS_API_KEY", "")
        if not self.key:
            raise SystemExit("HELIUS_API_KEY not set (main key: run on the Fly helper or the box)")
        self.url = "https://mainnet.helius-rpc.com/?api-key=" + self.key
        self.gap, self.lock, self.next_t = 1.0 / rps, threading.Lock(), 0.0
        self.credits, self.calls, self.max_credits, self.r429 = 0, 0, max_credits, 0
        self.debug = False

    def tx_at(self, pool, lte=None, desc=True, limit=5):
        """Newest txs touching `pool` at or before `lte` (or ever), newest first: [] = none, raises on failure.
        Several per call so a failed tx or one without the vaults can be skipped (same credits)."""
        opts = {"transactionDetails": "full", "sortOrder": "desc" if desc else "asc", "limit": limit,
                "maxSupportedTransactionVersion": 1, "encoding": "jsonParsed"}
        if lte is not None:
            opts["filters"] = {"blockTime": {"lte": int(lte)}}
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTransactionsForAddress",
                           "params": [pool, opts]}).encode()
        t_call = time.time()
        for attempt in range(8):
            with self.lock:
                if self.max_credits and self.credits + HEL_CREDITS > self.max_credits:
                    raise SystemExit(f"credit cap {self.max_credits:,} reached")
                now = time.time()
                wait = self.next_t - now
                self.next_t = max(now, self.next_t) + self.gap
                self.credits += HEL_CREDITS
                self.calls += 1
            if wait > 0:
                time.sleep(wait)
            try:
                req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    res = json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    with self.lock:
                        self.r429 += 1
                        self.gap = min(self.gap * 1.3, 2.0)
                    self._warn(attempt, pool, lte, "HTTP 429")
                    time.sleep(2 * (attempt + 1))
                    continue
                if e.code in (401, 402, 403):
                    raise SystemExit(f"Helius HTTP {e.code} (key or credits)")
                self._warn(attempt, pool, lte, f"HTTP {e.code}")
                time.sleep(3 * (attempt + 1))
                continue
            except Exception as e:  # noqa: BLE001 (network: retry)
                self._warn(attempt, pool, lte, f"{type(e).__name__}: {e}")
                time.sleep(3 * (attempt + 1))
                continue
            if "error" in res:
                self._warn(attempt, pool, lte, f"rpc error {res.get('error')}")
                time.sleep(2 * (attempt + 1))
                continue
            data = [t for t in (res.get("result") or {}).get("data") or []
                    if lte is None or (t.get("blockTime") or 0) <= lte]
            if self.debug:
                print(f"    call lte={lte} -> {len(data)} txs in {time.time() - t_call:.1f} s, blockTimes "
                      f"{[t.get('blockTime') for t in data][:5]}", flush=True)
            return data
        raise RuntimeError(f"helius call failed 8 times ({pool[:10]} lte={lte})")

    def _warn(self, attempt, pool, lte, why):
        """Every failed attempt in debug mode, else from the 3rd one: retries used to be silent (12-16 the debug
        run sat after the anchor line with no output). The key is scrubbed from the text."""
        if self.debug or attempt >= 2:
            print(f"    WARN helius attempt {attempt + 1}/8 {pool[:10]} lte={lte}: "
                  f"{str(why).replace(self.key, '***')[:300]}", file=sys.stderr, flush=True)


def _bal(tx):
    """Post token balances with their account address. accountIndex counts the message's static keys and then the
    lookup-table addresses (meta.loadedAddresses writable, then readonly) when the message lists only static keys:
    12-16 hmsurv probe, hand-made pool vaults sat in a lookup table, every balance read acct None and the price was
    None/None = 1.0 on every pool."""
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k.get("pubkey") if isinstance(k, dict) else k for k in msg.get("accountKeys") or []]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    loaded = list(la.get("writable") or []) + list(la.get("readonly") or [])
    if loaded and not set(loaded) & set(keys):
        keys = keys + loaded
    out = []
    for b in (tx.get("meta") or {}).get("postTokenBalances") or []:
        i = b.get("accountIndex")
        out.append({"acct": keys[i] if isinstance(i, int) and i < len(keys) else None, "owner": b.get("owner"),
                    "mint": b.get("mint"), "amt": _amt(b.get("uiTokenAmount") or {})})
    return out


def _amt(u):
    """Token amount from a uiTokenAmount. uiAmount is deprecated and can be null for live balances (12-16 probe:
    every close read 0), so use amount / 10^decimals, then uiAmountString, then uiAmount."""
    try:
        return int(u["amount"]) / 10 ** int(u.get("decimals") or 0)
    except (KeyError, TypeError, ValueError):
        pass
    for k in ("uiAmountString", "uiAmount"):
        try:
            if u.get(k) is not None:
                return float(u[k])
        except (TypeError, ValueError):
            pass
    return 0.0


def find_vaults(tx, pool, mint):
    """(token vault, quote vault, quote kind) from one tx's token balances: the owner holding both the token and a
    quote mint, preferring the pool account itself (pumpswap) over a shared authority (Raydium CPMM), largest
    token balance otherwise."""
    bal = _bal(tx)
    best = None
    bal = [b for b in bal if b["acct"]]  # an unresolved account can't be read again later
    for owner in {b["owner"] for b in bal if b["mint"] == mint}:
        tok = [b for b in bal if b["owner"] == owner and b["mint"] == mint]
        quo = [b for b in bal if b["owner"] == owner and b["mint"] in QUOTES]
        if not tok or not quo:
            continue
        t, qq = max(tok, key=lambda b: b["amt"]), max(quo, key=lambda b: b["amt"])
        score = (owner == pool, t["amt"])
        if best is None or score > best[0]:
            best = (score, t["acct"], qq["acct"], QUOTES[qq["mint"]])
    return best[1:] if best else None


def vault_px(tx, vaults):
    """(quote per token, quote reserve, token reserve) after this tx, None if a vault isn't in it."""
    tv, qv, _ = vaults
    got = {b["acct"]: b["amt"] for b in _bal(tx) if b["acct"]}
    if not tv or not qv or tv == qv or tv not in got or qv not in got:
        return None
    t, qq = got[tv], got[qv]
    return (qq / t if t > 0 else 0.0), qq, t


def sol_usd_daily():
    """{utc day start: SOL/USD close} from Coinbase public daily candles (300 per call); {} on failure."""
    out, end = {}, int(time.time())
    try:
        for _ in range(2):
            start = end - 299 * DAY
            url = ("https://api.exchange.coinbase.com/products/SOL-USD/candles?granularity=86400"
                   f"&start={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(start))}"
                   f"&end={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(end))}")
            req = urllib.request.Request(url, headers={"User-Agent": "research"})
            with urllib.request.urlopen(req, timeout=20) as r:
                for t, lo, hi, op, cl, v in json.loads(r.read()):
                    out[int(t) // DAY * DAY] = float(cl)
            end = start
    except Exception as e:  # noqa: BLE001
        print(f"SOL/USD candles failed ({type(e).__name__}): SOL-quoted closes not re-priced in USD", flush=True)
    return out


def _qusd(kind, t, sol):
    if kind != "SOL" or not sol:
        return 1.0
    d = int(t) // DAY * DAY
    for back in range(0, 5 * DAY, DAY):  # today's candle may not exist yet
        if d - back in sol:
            return sol[d - back]
    return 1.0


def hel_path(h, pool, mint, ck, p0, now, sol):
    """Daily-boundary closes after the checkpoint rebuilt from the pool's vault balances (O=H=L=C, so the report's
    high-based numbers become close-based = conservative). Closes are p0 x on-chain price ratio vs the checkpoint
    (x the SOL/USD ratio for SOL-quoted pools), so they are in the same units as the 24 h label."""
    lasts = h.tx_at(pool)
    if not lasts:
        return {"status": "empty", "c": []}
    anchors = h.tx_at(pool, lte=ck)
    # every call returns the newest txs <= its lte with nothing missing between them, so a later sample time t that
    # falls inside an earlier result (oldest tx < t <= lte) is answered from it without a call: quiet pools used to
    # spend one call per sample day on the same old tx (12-16 probe ~111 credits/pool)
    seen = [(float("inf"), lasts), (ck, anchors)]
    vaults = None
    for tx in [t for t in anchors + lasts if (t.get("meta") or {}).get("err") is None] + anchors + lasts:
        vaults = find_vaults(tx, pool, mint)
        if vaults:
            break
    if not vaults:
        return {"status": "novault", "c": []}
    kind = vaults[2]

    def pick(txs):  # newest successful tx whose balances show both vaults
        for t in txs:
            if (t.get("meta") or {}).get("err") is None and vault_px(t, vaults) is not None:
                return t
        for t in txs:
            if vault_px(t, vaults) is not None:
                return t
        return None
    last, anchor = pick(lasts), pick(anchors)
    if h.debug:
        print(f"  vaults token {vaults[0]} quote {vaults[1]} ({kind}); anchor {anchor and anchor.get('blockTime')} "
              f"ck {int(ck)}; last {last and last.get('blockTime')}", flush=True)
        for nm, t in (("anchor", anchor), ("last", last)):
            if t:
                for b in _bal(t):
                    print(f"    {nm} bal owner {str(b['owner'])[:8]} mint {str(b['mint'])[:8]} acct "
                          f"{str(b['acct'])[:8]} amt {b['amt']:.6g}", flush=True)
    if last is None and anchor is None:
        return {"status": "novault", "c": []}
    a = vault_px(anchor, vaults) if anchor else None
    if a and a[0] > 0:  # scaled: p0 x on-chain ratio (removes any GT vs on-chain price offset)
        q0, mode = a[0] * _qusd(kind, ck, sol), "ratio"
    else:  # pool younger than the checkpoint (a curve row's later graduated pool): plain USD price
        q0, mode = p0, "usd"
    # newest txs may not show the vaults (non-swap txs that only list the pool): keep the newest tx time and let the
    # daily samples find the last swap
    t_last = float((last or lasts[0]).get("blockTime") or now)
    ref = {"q": a[1] if a else None, "k": a[1] * a[2] if a else None}  # reserves the pull tests compare against
    q0_usd = a[1] * _qusd(kind, ck, sol) if (a and (kind != "SOL" or sol)) else None
    if h.debug:
        print(f"  anchor px {a} q0 {q0:.6g} mode {mode} p0 {p0:.6g} quote at checkpoint "
              f"{'$%.2f' % q0_usd if q0_usd is not None else '?'}", flush=True)

    def close(tx, t):
        v = vault_px(tx, vaults)
        if v is None:
            return None
        px, qres, tres = v
        qu = _qusd(kind, t, sol)
        if h.debug:
            print(f"    t {int(t)} tx {tx.get('blockTime')} px {px:.6g} quote {qres:.6g} x ${qu:.0f} -> "
                  f"{p0 * px * qu / q0 / p0 if q0 else 0:.3f}x p0", flush=True)
        if ref["q"] is None:
            ref["q"], ref["k"] = qres, qres * tres
        if px <= 0 or qres < DEAD_FRAC * ref["q"] or qres * tres < DEAD_K_FRAC * ref["k"]:  # LP pulled / drained
            return 0.0
        return p0 * px * qu / q0
    c = []
    days = sample_days((min(t_last, now) - ck) / DAY)
    if h.debug:
        print(f"  sampling {len(days)} days: {days}", flush=True)
    def at(t):
        for lte, res in seen:
            ok = [x for x in res if x.get("blockTime") is not None]
            if lte >= t and ok and ok[-1]["blockTime"] < t:
                cand = [x for x in ok if x["blockTime"] <= t and (x.get("meta") or {}).get("err") is None
                        and vault_px(x, vaults) is not None]
                if cand:
                    h.cached = getattr(h, "cached", 0) + 1
                    return cand[0]
        res = h.tx_at(pool, lte=t)
        seen.append((t, res))
        return pick(res)
    for k in days:
        t = ck + k * DAY
        tx = at(t)
        if tx is None:
            continue
        cl = close(tx, t)
        if cl is None:
            continue
        c.append([int(t), cl, cl, cl, cl, 0])
        if cl == 0:
            break
    if last is not None and t_last > ck and (not c or (c[-1][4] > 0 and t_last > c[-1][0])):
        cl = close(last, t_last)
        if cl is not None:
            c.append([int(t_last), cl, cl, cl, cl, 0])
    return {"status": "ok", "c": c, "quote": kind, "t_last": int(t_last), "mode": mode,
            "q0_usd": round(q0_usd, 2) if q0_usd is not None else None}


def stage_outcome_helius(a):
    """Same outcome as `outcome` (daily path to today) from Helius instead of GeckoTerminal. Writes
    DIR/outcomes_hel.jsonl (or _hel_s<k>of<n>); resumes on its own file(s) only; report prefers these records."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    rows_files = sorted((f for f in os.listdir(a.dir) if f.startswith("rows_") and f.endswith(".jsonl.gz")),
                        key=lambda f: "curve" in f)
    want, skip_all = {}, {}
    for f in rows_files:
        for r in read_jsonl(os.path.join(a.dir, f)):
            p = r.get("out_pool") or r["pool"]
            p0 = r.get("p0")
            try:
                p0 = float(p0)
            except (TypeError, ValueError):
                p0 = 0.0
            ck = r["created_ts"] + int(r.get("age") or 60) * 60
            if p0 > 0 and p not in want:  # the pool's own graduation row anchors it (grad files are read first)
                want[p] = (r["mint"], ck, p0)
            why = no_fetch(r)
            skip_all[p] = (skip_all.get(p, why) and why)
    skipped = {p for p, w in skip_all.items() if w}
    n_shard, k_shard = 1, 0
    if a.shard:
        k_shard, n_shard = (int(x) for x in a.shard.split("/"))
    path = os.path.join(a.dir, "outcomes_hel.jsonl" if n_shard == 1 else f"outcomes_hel_s{k_shard}of{n_shard}.jsonl")
    done = set()
    for f in outcome_files(a.dir):
        if os.path.basename(f).startswith("outcomes_hel"):
            done |= {r["pool"] for r in read_jsonl(f) if r.get("status") in ("ok", "empty", "novault", "noanchor")}
    todo = [(p, *v) for p, v in want.items() if p not in done and p not in skipped and hkey(p) % n_shard == k_shard]
    todo.sort(key=lambda x: hkey(x[0]) // n_shard)
    gt = {}
    if a.debug:  # named pools (prefixes ok), verbose, nothing written
        pre = [x for x in a.debug.split(",") if x]
        todo = [x for x in ((p, *v) for p, v in want.items()) if any(x[0].startswith(q) for q in pre)]
        h = Hel(a.rps, a.max_credits)
        h.debug = True
        sol = sol_usd_daily()
        for pool, mint, ck, p0 in todo:
            print(f"== {pool} mint {mint}", flush=True)
            t0 = time.time()
            try:
                rec = hel_path(h, pool, mint, ck, p0, time.time(), sol)
            except Exception:  # noqa: BLE001 (debug: show it and go on to the next pool)
                import traceback
                traceback.print_exc()
                continue
            print(f"  -> {rec['status']} {len(rec['c'])} closes in {time.time() - t0:.0f} s: "
                  f"{[round(x[4] / p0, 3) for x in rec['c']]}", flush=True)
        print(f"credits {h.credits}", flush=True)
        return
    if a.probe:  # probe on pools GT already fetched first, so both sources can be compared line by line
        for f in outcome_files(a.dir):
            if not os.path.basename(f).startswith("outcomes_hel"):
                gt.update({r["pool"]: r["c"] for r in read_jsonl(f) if r.get("status") == "ok" and r.get("c")})
        todo.sort(key=lambda x: x[0] not in gt)
        todo = todo[:a.probe]
    print(f"pools {len(want)}; settled by the 24 h label {len(skipped)}; done {len(done)}; to fetch {len(todo)}; "
          f"rps {a.rps}, workers {a.workers}, credit cap {a.max_credits:,}", flush=True)
    sol = sol_usd_daily()
    print(f"SOL/USD days {len(sol)}", flush=True)
    h, now, lock, t0 = Hel(a.rps, a.max_credits), time.time(), threading.Lock(), time.time()
    stats = {"n": 0, "ok": 0}
    with open(path, "a") as fh:
        def one(item):
            pool, mint, ck, p0 = item
            try:
                rec = hel_path(h, pool, mint, ck, p0, now, sol)
            except Exception as e:  # noqa: BLE001 (one bad pool must not stop the run; logged, retried next run)
                rec = {"status": "error", "c": [], "why": f"{type(e).__name__}: {e}"[:300]}
                print(f"  ERROR {pool[:10]} {rec['why']}", file=sys.stderr, flush=True)
            rec.update(pool=pool, t=now, src="helius")
            with lock:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
                stats["n"] += 1
                stats["ok"] += rec["status"] == "ok"
                n = stats["n"]
                if a.probe:
                    mc = max([x[4] / p0 for x in rec["c"]] or [0])
                    print(f"  {pool[:10]} {rec['status']} quote {rec.get('quote')} {len(rec['c'])} closes, "
                          f"best close {mc:.2f}x p0, last {rec['c'][-1][4]/p0 if rec['c'] else 0:.3f}x", flush=True)
                    g = [x for x in gt.get(pool, []) if x[0] > ck]
                    if g:
                        print(f"      GT: {len(g)} daily candles, best close {max(float(x[4]) for x in g)/p0:.2f}x, "
                              f"last {float(g[-1][4])/p0:.3f}x", flush=True)
                if n % 100 == 0 or n == len(todo):
                    os.fsync(fh.fileno())
                    el = time.time() - t0
                    rate = n / max(el, 1) * 3600
                    print(f"  {n}/{len(todo)} {time.strftime('%H:%M:%S')}  ok {stats['ok']}  {rate:,.0f}/h  "
                          f"~{(len(todo)-n)/max(rate,1e-9):.1f} h left  credits {h.credits:,} "
                          f"(~{h.credits/n:.0f}/pool, ~{h.credits/n*len(todo)/1e6:.2f}M projected)  429s {h.r429}",
                          flush=True)
        with ThreadPoolExecutor(a.workers) as ex:
            list(ex.map(one, todo))
    print(f"done; credits {h.credits:,} in {h.calls:,} calls", flush=True)


# ---------------------------------------------------------------- report
def wilson_lo(k, n, z=1.64):
    if n == 0:
        return 0.0
    p = k / n
    d = 1 + z * z / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def build(a):
    name = f"rows_curve_{a.age}.jsonl.gz" if a.universe == "curve" else f"rows_{a.age}.jsonl.gz"
    rows = read_jsonl(os.path.join(a.dir, name))
    if a.mcap_lo or a.mcap_hi:
        def mc(r):
            try:
                return float(r.get("mcap0") or 0)
            except (TypeError, ValueError):
                return 0.0
        rows = [r for r in rows if mc(r) >= a.mcap_lo and (not a.mcap_hi or mc(r) <= a.mcap_hi)]
    oc = {}
    for op in sorted(outcome_files(a.dir), key=lambda f: os.path.basename(f).startswith("outcomes_hel")):
        is_hel = os.path.basename(op).startswith("outcomes_hel")
        if (a.src == "gt" and is_hel) or (a.src == "helius" and not is_hel):
            continue
        for r in read_jsonl(op):  # Helius files are read last, so a Helius path wins over a GT one
            if r.get("status") in ("ok", "empty", "404") or r["pool"] not in oc:
                oc[r["pool"]] = r
    out, n_all, n_miss, n_gtdust, suspect, n_dust = [], 0, 0, [0], [], [0]
    for r in rows:
        n_all += 1
        o = oc.get(r.get("out_pool") or r["pool"])
        settled = no_fetch(r) is not None
        if not settled and not (o and o.get("status") in ("ok", "empty", "404")) and not a.keep_unfetched:
            n_miss += 1  # fetch order is pseudo-random, so the fetched rows are a fair sample
            continue
        p0 = r.get("p0")
        try:
            p0 = float(p0)
        except (TypeError, ValueError):
            continue
        if not p0 > 0:
            continue
        ck = r["created_ts"] + a.age * 60
        r["_has_daily"] = bool(settled or (o and o.get("status") in ("ok", "empty", "404")))
        fetched = o["t"] if o else ck + DAY
        r["_age_days"] = (fetched - ck) / DAY
        c = [x for x in (o["c"] if o else []) if x[0] > ck]  # daily candles that start after the checkpoint
        q0u = (o or {}).get("q0_usd")
        try:
            liq0 = float(r.get("liq0") or 0)
        except (TypeError, ValueError):
            liq0 = 0.0
        if a.min_liq > 0 and ((r.get("liq0") is not None and liq0 < a.min_liq)
                              or (q0u is not None and 2 * q0u < a.min_liq)):
            n_dust[0] += 1  # pool already drained at the checkpoint (8Xk: 1.1 tokens vs $0.03): any multiple is noise
            continue
        if o and o.get("src") != "helius" and a.gt_min_vol > 0:
            # GT closes on a drained pool (LP pulled, a few lamports vs ~0 tokens) read as millions of x on dust
            # volume (12-16 probe: CCc7 4e7x): a GT candle counts only with real volume, and stops counting after
            # the first dust candle (the pool is dead from there)
            keep = []
            for x in c:
                if len(x) < 6 or float(x[5] or 0) < a.gt_min_vol:
                    n_gtdust[0] += 1
                    break
                keep.append(x)
            c = keep
        b_hi0 = max([float(r.get("best_mult") or 1)] + [float(x[2]) / p0 for x in c])
        if b_hi0 > a.max_mult:  # implausible: keep the row out of the labels, list it for a manual check
            suspect.append((b_hi0, r["pool"], (o or {}).get("src") or ("gt" if o else "24h label")))
            continue
        b_hi, b_cl = float(r.get("best_mult") or 1), float(r.get("best_close_mult") or 1)
        for name, h in (("7", 7), ("30", 30), ("td", 10 ** 6)):
            w = [x for x in c if x[0] <= ck + h * DAY]
            r[f"mh_{name}"] = max([b_hi] + [float(x[2]) / p0 for x in w])
            r[f"mc_{name}"] = max([b_cl] + [float(x[4]) / p0 for x in w])
        r["_c"] = c
        r["_p0"] = p0
        out.append(r)
    if n_dust[0]:
        print(f"DUST POOLS: {n_dust[0]} rows left out: liquidity at the checkpoint under ${a.min_liq:,.0f} "
              f"(GT liq0, or 2x the Helius quote reserve)")
    if n_gtdust[0]:
        print(f"GT DUST: {n_gtdust[0]} GT paths cut at their first candle under ${a.gt_min_vol:,.0f} volume "
              f"(drained-pool prints)")
    if suspect:
        suspect.sort(reverse=True)
        print(f"SUSPECT: {len(suspect)} rows with a best multiple > {a.max_mult:,.0f}x left out of every table "
              f"(check by hand): " + ", ".join(f"{p[:10]} {m:,.0f}x ({src})" for m, p, src in suspect[:10]))
    if n_miss:
        print(f"OUTCOME COVERAGE: {n_all - n_miss}/{n_all} rows have daily candles or a settled 24 h label; "
              f"{n_miss} not fetched yet are left out (a fair sample: fetch order is pseudo-random)")
    return out


def feats(rows, min_cov):
    names = {}
    for r in rows:
        for k, v in r.items():
            if k in SKIP_KEYS or k in ("graduated", "out_pool") or k.startswith(("_", "mh_", "mc_")) or isinstance(v, bool):
                continue
            if isinstance(v, (int, float)) and math.isfinite(v):
                names[k] = names.get(k, 0) + 1
    return sorted(k for k, n in names.items() if n >= min_cov * len(rows))


def trade(r, size, fee, h_close=7, ladder=(3, 8, 20, 37)):
    """Return of buying at p0 with `size` USD. A: hold to day h_close close. B: Jerome's ladder (sell 25% at each
    level, daily highs = optimistic), rest at the day-30 close or the last close. Cost: fee + impact 2*size/liq."""
    liq = float(r.get("liq0") or 0)
    cost = fee + (min(0.5, 2 * size / liq) if liq > 0 else 0.5)
    p0, ck, c = r["_p0"], r["created_ts"] + r["age"] * 60, r["_c"]
    b24 = float(r.get("best_close_mult") or 1)

    def close_at(days):
        w = [x for x in c if x[0] <= ck + days * DAY]
        return float(w[-1][4]) / p0 if w else (0.0 if r.get("rugged") else 1.0)
    a_ret = close_at(h_close) - 1 - cost
    peak = max([b24] + [float(x[2]) / p0 for x in c if x[0] <= ck + 30 * DAY])
    sold, got = 0.0, 0.0
    for lv in ladder:
        if peak >= lv:
            sold += 0.25
            got += 0.25 * lv
    got += (1 - sold) * close_at(30)
    return a_ret, got - 1 - cost


def stage_report(a):
    rows = build(a)
    if not rows:
        raise SystemExit("no rows")
    H, L = a.horizon, a.label
    lab = f"mc_{H}"
    if H == "30":
        rows = [r for r in rows if r["_age_days"] >= 30]
    nd = sum(r["_has_daily"] for r in rows)
    rows.sort(key=lambda r: r["created_ts"])
    span = (rows[-1]["created_ts"] - rows[0]["created_ts"]) / DAY
    f = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t))
    what = "after the CURVE was created (pre-graduation)" if a.universe == "curve" else "after graduation"
    band = f", checkpoint mcap ${a.mcap_lo:,.0f}..{'$'+format(a.mcap_hi, ',.0f') if a.mcap_hi else 'any'}" \
        if (a.mcap_lo or a.mcap_hi) else ""
    print(f"=== 100x filter study: checkpoint {a.age} min {what}{band}, label close >= {L}x, horizon {H}")
    if a.universe == "curve":
        g = sum(int(r.get("graduated") or 0) for r in rows)
        print(f"curve pools: {len(rows)} (20% stable sample of pump.fun launches); later graduated {g} "
              f"({100*g/max(1,len(rows)):.0f}%)")
    print(f"graduations with a checkpoint price: {len(rows)} ({f(rows[0]['created_ts'])} .. "
          f"{f(rows[-1]['created_ts'])}, {len(rows)/max(1,span):.0f}/day); daily candles joined for {nd} "
          f"({100*nd/len(rows):.0f}%), rest judged on the first 24 h only")
    m0 = [float(r["mcap0"]) for r in rows if r.get("mcap0")]
    print(f"market cap at checkpoint: p10 ${q(m0,.1):,.0f}  median ${q(m0,.5):,.0f}  p90 ${q(m0,.9):,.0f}")
    ad = [r["_age_days"] for r in rows]
    print(f"days of outcome after checkpoint: min {min(ad):.1f}, median {q(ad,.5):.1f}")

    print("\n-- BASE RATES (share of ALL graduations reaching x times the checkpoint price) --")
    print(f"{'mult':>6} | {'close 7d':>9} {'close 30d*':>10} {'close td':>9} | {'high td':>8}")
    old = [r for r in rows if r["_age_days"] >= 30]
    for m in (2, 5, 10, 30, 100, 300):
        c7 = sum(r["mc_7"] >= m for r in rows)
        c30 = sum(r["mc_30"] >= m for r in old)
        ctd = sum(r["mc_td"] >= m for r in rows)
        htd = sum(r["mh_td"] >= m for r in rows)
        pc = lambda k, n: f"{100*k/max(1,n):6.2f}% ({k})"
        print(f"{m:>5}x | {pc(c7,len(rows)):>14} {pc(c30,len(old)):>14} {pc(ctd,len(rows)):>14} | "
              f"{pc(htd,len(rows)):>14}")
    print(f"  (* 30d only for the {len(old)} pools with >= 30 days of outcome)")
    winners = [r for r in rows if r[lab] >= L]
    print(f"\n-- the {len(winners)} coins at >= {L}x (close, {H}) --")
    for r in sorted(winners, key=lambda r: -r[lab])[:40]:
        print(f"  {f(r['created_ts'])}  {r['mint'][:8]}..  mcap0 ${float(r.get('mcap0') or 0):>11,.0f}  "
              f"close x{r[lab]:,.0f}  high x{r['mh_td']:,.0f}")

    y = lambda r: r[lab] >= L
    names = feats(rows, a.min_cov)
    half = len(rows) // 2
    A, B = rows[:half], rows[half:]
    print(f"\n{len(names)} numeric factors with >= {int(100*a.min_cov)}% coverage; time halves: "
          f"H1 {f(A[0]['created_ts'])}..{f(A[-1]['created_ts'])} base {100*sum(map(y,A))/len(A):.2f}% "
          f"({sum(map(y,A))}), H2 {f(B[0]['created_ts'])}..{f(B[-1]['created_ts'])} base "
          f"{100*sum(map(y,B))/len(B):.2f}% ({sum(map(y,B))})")

    # univariate: hit rate by quintile on all rows (descriptive only)
    print("\n-- UNIVARIATE (all rows): label rate in the top and bottom fifth of each factor, sorted by spread --")
    uni = []
    base_all = sum(map(y, rows)) / len(rows)
    for k in names:
        have = [r for r in rows if isinstance(r.get(k), (int, float))]
        if len(have) < 50:
            continue
        have.sort(key=lambda r: r[k])
        n5 = len(have) // 5
        lo, hi = have[:n5], have[-n5:]
        rl, rh = sum(map(y, lo)) / max(1, len(lo)), sum(map(y, hi)) / max(1, len(hi))
        uni.append((max(rl, rh) / max(base_all, 1e-9), k, rl, rh, len(have), sum(map(y, lo)), sum(map(y, hi))))
    uni.sort(reverse=True)
    for lift, k, rl, rh, n, kl, kh in uni[:25]:
        print(f"  {k:<34} n {n:5d}  bottom5th {100*rl:5.2f}% ({kl:3d})  top5th {100*rh:5.2f}% ({kh:3d})  "
              f"best lift x{lift:4.1f}")

    def rules_on(train):
        base = sum(map(y, train)) / len(train)
        minn = max(a.min_n, int(a.min_frac * len(train)))
        out = []
        for k in names:
            vals = sorted(r[k] for r in train if isinstance(r.get(k), (int, float)))
            if len(vals) < minn:
                continue
            ths = sorted({vals[int(p / 10 * (len(vals) - 1))] for p in range(1, 10)})
            for th in ths:
                for d in (">=", "<="):
                    sel = [r for r in train if isinstance(r.get(k), (int, float)) and
                           (r[k] >= th if d == ">=" else r[k] <= th)]
                    if len(sel) < minn:
                        continue
                    hk = sum(map(y, sel))
                    out.append((wilson_lo(hk, len(sel)), (k, d, th), hk, len(sel)))
        out.sort(key=lambda x: -x[0])
        best, seen = [], set()
        for s in out:
            if s[1][0] in seen:
                continue
            seen.add(s[1][0])
            best.append(s)
        return best, base, minn

    def passes(r, rule):
        return all(isinstance(r.get(k), (int, float)) and (r[k] >= th if d == ">=" else r[k] <= th)
                   for k, d, th in rule)

    def score(rule, rows_):
        sel = [r for r in rows_ if passes(r, rule)]
        return sel, sum(map(y, sel))

    for tr_name, train, test in (("H1 -> H2", A, B), ("H2 -> H1", B, A)):
        best, base, minn = rules_on(train)
        tbase = sum(map(y, test)) / len(test)
        print(f"\n-- RULES picked on {tr_name.split()[0]} (min {minn} coins), scored on {tr_name.split()[-1]} "
              f"(base {100*tbase:.2f}%) --")
        print(f"  {'rule':<46} {'train n':>7} {'hit%':>6} {'lift':>5} | {'test n':>6} {'hits':>4} {'hit%':>6} "
              f"{'lift':>5}")
        singles = [((s[1],), s) for s in best[:15]]
        pairs = []
        top = [s[1] for s in best[:a.pair_pool]]
        for i in range(len(top)):
            for j in range(i + 1, len(top)):
                rule = (top[i], top[j])
                sel, hk = score(rule, train)
                if len(sel) >= minn:
                    pairs.append((wilson_lo(hk, len(sel)), rule, hk, len(sel)))
        pairs.sort(key=lambda x: -x[0])
        for rule, s in singles + [(p[1], p) for p in pairs[:10]]:
            tsel, thk = score(rule, test)
            txt = " & ".join(f"{k}{d}{th:.3g}" for k, d, th in rule)
            tr_rate = s[2] / s[3]
            te_rate = thk / len(tsel) if tsel else 0
            print(f"  {txt[:46]:<46} {s[3]:>7} {100*tr_rate:6.2f} {tr_rate/max(base,1e-9):5.1f} | "
                  f"{len(tsel):>6} {thk:>4} {100*te_rate:6.2f} {te_rate/max(tbase,1e-9):5.1f}")

        # trade result on the TEST half for the 3 best singles and the best pair, vs buying everything
        print(f"  trade on {tr_name.split()[-1]} at ${a.size:.0f}/coin, fee {100*a.fee:.0f}% + impact 2*size/liq: "
              f"A = hold 7 d close, B = sell 25% at 3/8/20/37x (daily highs, optimistic), rest day-30 close")
        cand = [("buy every graduation", ())] + [(" & ".join(f"{k}{d}{th:.3g}" for k, d, th in rule), rule)
                                                 for rule, _ in singles[:3]]
        if pairs:
            cand.append((" & ".join(f"{k}{d}{th:.3g}" for k, d, th in pairs[0][1]), pairs[0][1]))
        for txt, rule in cand:
            sel = [r for r in test if passes(r, rule)]
            if not sel:
                continue
            ts = [trade(r, a.size, a.fee) for r in sel]
            ra, rb = [t[0] for t in ts], [t[1] for t in ts]
            exa = sorted(ra)[:-1] or [0]
            exb = sorted(rb)[:-1] or [0]
            print(f"    {txt[:44]:<44} n {len(sel):5d} | A mean {100*sum(ra)/len(ra):+7.1f}% med "
                  f"{100*q(ra,.5):+6.1f}% win {100*sum(x>0 for x in ra)/len(ra):3.0f}% ex-best {100*sum(exa)/len(exa):+7.1f}% "
                  f"| B mean {100*sum(rb)/len(rb):+7.1f}% med {100*q(rb,.5):+6.1f}% ex-best {100*sum(exb)/len(exb):+7.1f}%")

    # shuffled control: same search on randomly permuted labels shows how much lift chance alone finds
    rnd = random.Random(1)
    labs = [y(r) for r in rows]
    rnd.shuffle(labs)
    for r, v in zip(rows, labs):
        r["_shuf"] = v
    y_real = y
    y = lambda r: r["_shuf"]  # noqa: E731
    best, base, minn = rules_on(A)
    tsel, thk = score((best[0][1],), B) if best else ([], 0)
    tb = sum(map(y, B)) / len(B)
    print(f"\n-- SHUFFLED-LABEL CONTROL: best H1 rule {best[0][1] if best else None} train lift "
          f"x{(best[0][2]/best[0][3])/max(base,1e-9):.1f}, test lift x{(thk/max(1,len(tsel)))/max(tb,1e-9):.1f} "
          f"(chance level for the tables above)")
    y = y_real
    print("done")


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--out", default="/tmp/hx")
    e.add_argument("--db")
    e.add_argument("--key")
    e.add_argument("--ages", default="60,1440")
    e.add_argument("--since-days", type=float, default=0)
    e.add_argument("--curve-min-mcap", type=float, default=20000)
    e.add_argument("--curve-only", action="store_true")
    e.add_argument("--chunk-days", type=float, default=7, help="pool-creation window per process (memory)")
    e.add_argument("--warmup-days", type=float, default=3, help="look-back history loaded before each window")
    w = sub.add_parser("export-window")  # internal: one window, started by export
    w.add_argument("--src", required=True)
    w.add_argument("--out", required=True)
    w.add_argument("--k", type=int, required=True)
    w.add_argument("--lo", type=float, required=True)
    w.add_argument("--hi", type=float, required=True)
    w.add_argument("--now", type=float, required=True)
    w.add_argument("--ages", required=True)
    w.add_argument("--curve-min-mcap", type=float, default=20000)
    w.add_argument("--curve-only", action="store_true")
    w.add_argument("--warmup-days", type=float, default=3)
    o = sub.add_parser("outcome")
    o.add_argument("--dir", default="/tmp/hx")
    o.add_argument("--pace", type=float, default=2.2, help="starting seconds between calls (adapts on 429)")
    o.add_argument("--min-pace", type=float, default=2.0)
    o.add_argument("--shard", default="", help="k/n: this machine fetches pools with hash %% n == k")
    hz = sub.add_parser("outcome-helius")
    hz.add_argument("--dir", default="/tmp/hx")
    hz.add_argument("--rps", type=float, default=8, help="Helius calls per second (shared by the workers)")
    hz.add_argument("--workers", type=int, default=8)
    hz.add_argument("--max-credits", type=int, default=3_000_000, help="hard stop (10 credits per call)")
    hz.add_argument("--shard", default="")
    hz.add_argument("--probe", type=int, default=0, help="only the first N pools, one line each")
    hz.add_argument("--debug", default="", help="comma list of pool prefixes: verbose trace, nothing written")
    r = sub.add_parser("report")
    r.add_argument("--dir", default="/tmp/hx")
    r.add_argument("--age", type=int, default=60)
    r.add_argument("--label", type=float, default=100)
    r.add_argument("--horizon", default="td", choices=("7", "30", "td"))
    r.add_argument("--min-cov", type=float, default=0.3)
    r.add_argument("--min-n", type=int, default=30)
    r.add_argument("--min-frac", type=float, default=0.03)
    r.add_argument("--pair-pool", type=int, default=20)
    r.add_argument("--size", type=float, default=500)
    r.add_argument("--fee", type=float, default=None, help="round-trip fee (default 2%%; 3.6%% on the curve)")
    r.add_argument("--universe", default="grad", choices=("grad", "curve"))
    r.add_argument("--mcap-lo", type=float, default=0)
    r.add_argument("--mcap-hi", type=float, default=0)
    r.add_argument("--src", default="any", choices=("any", "helius", "gt"), help="daily-path source (any = Helius wins)")
    r.add_argument("--keep-unfetched", action="store_true", help="keep rows without daily candles (24 h label only)")
    r.add_argument("--gt-min-vol", type=float, default=1000,
                   help="GT daily candle needs this USD volume to count; the path stops at the first one below")
    r.add_argument("--min-liq", type=float, default=2000,
                   help="leave out pools with less USD liquidity than this at the checkpoint (drained / dust)")
    r.add_argument("--max-mult", type=float, default=5000,
                   help="rows whose best multiple is above this are listed as SUSPECT and left out")
    a = ap.parse_args(argv)
    if a.cmd == "report" and a.fee is None:
        a.fee = 0.036 if a.universe == "curve" else 0.02  # pump.fun curve fees measured 12-05: 1.93% buy + 1.66% sell
    {"export": stage_export, "export-window": stage_export_window, "outcome": stage_outcome,
     "outcome-helius": stage_outcome_helius, "report": stage_report}[a.cmd](a)


if __name__ == "__main__":
    main()
