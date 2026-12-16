"""hmsurv.py (12-15, Jerome after BROK): which hand-made pools survive a day without a pull, which of those run
10x+, and is "wait until it has survived N hours, then buy" a safe way into the big runners?

Universe = every hand-made Pumpswap pool the second-4 launch scorer saw (watch.db `watch_launch_live`: pool, LP mint,
vaults, creator, SOL at second 4, scorer pull time, decide-time features). Watch data ends 12-05 (supermeme
shelved), so every pool is at least ~10 days old by now.

Stages (each resumable; every result appended / written atomically as it lands):
  export   (Fly helper with /app + bucket secrets) newest watch.db backup -> DIR/pools.jsonl.gz
           python hmsurv.py export --out /tmp/hm [--key watch/watch-...db.gz]
  chain    (Helius main key in HELIUS_API_KEY; ~1 call per 100 pools for state, +1 per dead pool for its pull time,
           +3-4 per live pool for LP holders) -> DIR/chain.jsonl
           state now: LP supply (0 = all liquidity withdrawn), SOL in the vault (< --dead-sol = drained), alive;
           death time = last LP-mint signature (withdrawn) or last pool signature (drained), scorer pull time if it
           came within the first day; live pools: LP share held by plain wallets vs program accounts (locker/burn PDA)
           python hmsurv.py chain --dir /tmp/hm [--max-calls 60000] [--rps 8]
  outcome  (GeckoTerminal, free, ~2.2 s/pool) daily candles for every pool that survived >= --min-age-h (24) h
           python hmsurv.py outcome --dir /tmp/hm [--pace 2.2]
  outcome-helius (12-16, GT ~1 pool/min) same daily closes from the pool's vault balances on Helius (MAIN key,
           needs research/hundredx/hx.py beside this file) -> DIR/outcomes_hel.jsonl; GT pools already fetched are kept
           python hmsurv.py outcome-helius --dir /tmp/hm [--probe 20] [--max-credits 1000000] [--redo-gt]
  report   (stdlib, offline) survival curve, fate after day 1, returns from entries at 1/3/7 days after creation
           (hold to now, or Jerome's thirds at 3x/10x/100x), 10x rates, early-peak 10x among pools that died, what
           separates survivors and survivor-runners (decide-time features + creator history, both time halves)
           python hmsurv.py report --dir /tmp/hm [--fee 0.02]

Pricing: GeckoTerminal daily closes priced in the token (token=mint), so day closes only: an intraday peak shows as
the daily high, a run and a pull on the same day show as nothing. A pull = -100% for whatever was still held.
Observational (untouched pools): hypotheses only, per CLAUDE.md, never a sizing call.
"""
import argparse, base64, gzip, json, math, os, random, shutil, sqlite3, sys, time, urllib.error, urllib.request

DAY = 86400
WSOL = "So11111111111111111111111111111111111111112"
SYSTEM = "11111111111111111111111111111111"
PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"


# ---------------------------------------------------------------- io

def read_jsonl(path):
    op = gzip.open if path.endswith(".gz") else open
    out = []
    try:
        with op(path, "rt") as fh:
            for ln in fh:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass                          # torn last line after a crash
    except OSError:
        pass
    return out


def atomic_write_gz(path, lines):
    tmp = path + ".tmp"
    with gzip.open(tmp, "wt") as fh:
        for ln in lines:
            fh.write(ln + "\n")
    os.replace(tmp, path)


def http_json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json",
                                                          "Accept": "application/json",
                                                          "User-Agent": "Mozilla/5.0 research"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def b58(b):
    n = int.from_bytes(b, "big")
    alpha = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    out = ""
    while n > 0:
        n, r = divmod(n, 58)
        out = alpha[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


# ---------------------------------------------------------------- export

def stage_export(a):
    os.makedirs(a.out, exist_ok=True)
    db = a.db or os.path.join(a.out, "watch.db")
    if not os.path.exists(db):
        sys.path.insert(0, "/app")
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
        key = a.key or keys[-1][0]
        print(f"free disk {shutil.disk_usage(a.out).free/1e9:.1f} GB; downloading {key}", flush=True)
        # stream S3 -> gunzip -> file: no .gz copy on disk (peak disk = db size only), constant RAM
        body = c.get_object(Bucket=b, Key=key)["Body"]
        with gzip.GzipFile(fileobj=body) as src, open(db + ".tmp", "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 22)
        os.replace(db + ".tmp", db)
        print(f"watch.db {os.path.getsize(db)/1e9:.2f} GB", flush=True)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    cols = {r[1] for r in con.execute("PRAGMA table_info(watch_launch_live)")}
    want = [c for c in ("pool", "lp_mint", "token_mint", "creator", "create_ts", "notified_ts", "sol_at_decide",
                        "peak_sol", "liq_usd", "pulled_ts", "sol_vault", "token_vault", "score", "rw", "status",
                        "feat") if c in cols]
    n, days = 0, {}
    tmp = os.path.join(a.out, "pools.jsonl.gz.tmp")
    fo = gzip.open(tmp, "wt")
    for r in con.execute("SELECT %s FROM watch_launch_live" % ",".join(want)):
        d = dict(r)
        d["t0"] = d.get("create_ts") or d.get("notified_ts")
        if not d["t0"] or not d.get("pool"):
            continue
        try:
            d["feat"] = json.loads(d["feat"]) if d.get("feat") else {}
        except ValueError:
            d["feat"] = {}
        fo.write(json.dumps(d, separators=(",", ":")) + "\n")
        days[time.strftime("%Y-%m-%d", time.gmtime(d["t0"]))] = days.get(
            time.strftime("%Y-%m-%d", time.gmtime(d["t0"])), 0) + 1
        n += 1
    fo.close()
    os.replace(tmp, os.path.join(a.out, "pools.jsonl.gz"))
    print(f"hand-made pools: {n} over {len(days)} days ({min(days)} .. {max(days)}); "
          f"median/day {sorted(days.values())[len(days)//2]}", flush=True)
    print("wrote", os.path.join(a.out, "pools.jsonl.gz"), flush=True)


# ---------------------------------------------------------------- chain

class Rpc:
    def __init__(self, key, rps, max_calls, used):
        self.url = "https://mainnet.helius-rpc.com/?api-key=" + key
        self.gap = 1.0 / rps
        self.max = max_calls
        self.n = used
        self.last = 0.0

    def __call__(self, method, params):
        if self.n >= self.max:
            raise SystemExit(f"STOP: --max-calls {self.max} reached (rerun with a higher cap to resume)")
        wait = 1.0
        for _ in range(10):
            d = self.gap - (time.time() - self.last)
            if d > 0:
                time.sleep(d)
            self.last = time.time()
            try:
                r = http_json(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                self.n += 1
                if "error" in r:
                    if "rate" in str(r["error"]).lower() or r["error"].get("code") in (-32429, 429):
                        raise IOError(str(r["error"]))
                    raise RuntimeError(f"{method}: {r['error']}")
                return r.get("result")
            except (IOError, OSError) as e:
                print(f"  rpc retry {method}: {str(e)[:80]}", flush=True)
                time.sleep(wait)
                wait = min(wait * 2, 60)
        raise RuntimeError("rpc failed: " + method)


def parse_pool(raw):
    if len(raw) < 211:
        return None
    k = lambda o: b58(raw[o:o + 32])
    base, quote = k(43), k(75)
    sol_is_base = base == WSOL
    return {"lp_mint": k(107), "lp_supply": int.from_bytes(raw[203:211], "little"),
            "sol_vault": k(139) if sol_is_base else k(171), "tok_vault": k(171) if sol_is_base else k(139),
            "quote_is_sol": WSOL in (base, quote)}


def last_sig_time(rpc, addr):
    r = rpc("getSignaturesForAddress", [addr, {"limit": 1}]) or []
    return r[0].get("blockTime") if r else None


def lp_holders(rpc, lp_mint):
    """Share of LP held by plain wallets vs program accounts (lockers / burn PDAs) now."""
    big = (rpc("getTokenLargestAccounts", [lp_mint]) or {}).get("value", [])
    if not big:
        return None
    accts = [b["address"] for b in big[:10]]
    info = (rpc("getMultipleAccounts", [accts, {"encoding": "jsonParsed"}]) or {}).get("value", [])
    owners = []
    for b, v in zip(big[:10], info):
        o = (((v or {}).get("data") or {}).get("parsed") or {}).get("info", {}).get("owner") if v else None
        owners.append((o, float(b.get("uiAmount") or 0)))
    os_ = [o for o, _ in owners if o]
    progs = {}
    if os_:
        ov = (rpc("getMultipleAccounts", [os_, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}])
              or {}).get("value", [])
        progs = {o: (v["owner"] if v else SYSTEM) for o, v in zip(os_, ov)}
    tot = sum(x for _, x in owners) or 1.0
    wal = sum(x for o, x in owners if o and progs.get(o) == SYSTEM)
    prg = sum(x for o, x in owners if o and progs.get(o) not in (None, SYSTEM))
    top = max(owners, key=lambda z: z[1])
    return {"lp_wallet": wal / tot, "lp_prog": prg / tot, "lp_top_owner": top[0],
            "lp_top_prog": progs.get(top[0]), "lp_top_share": top[1] / tot}


def stage_chain(a):
    key = os.environ.get("HELIUS_KEY") or os.environ.get("HELIUS_API_KEY")
    if not key:
        raise SystemExit("set HELIUS_API_KEY (main key; on the supermeme helper it is an app secret)")
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    path = os.path.join(a.dir, "chain.jsonl")
    done = {r["pool"] for r in read_jsonl(path)}
    used = (json.load(open(os.path.join(a.dir, "calls.json"))) if os.path.exists(os.path.join(a.dir, "calls.json"))
            else {"n": 0})["n"]
    rpc = Rpc(key, a.rps, a.max_calls, used)
    todo = [p for p in pools if p["pool"] not in done]
    print(f"pools {len(pools)}, done {len(done)}, to read {len(todo)}; calls used so far {used}", flush=True)
    now = time.time()
    try:
        with open(path, "a") as fh:
            for i in range(0, len(todo), 100):
                batch = todo[i:i + 100]
                accs = (rpc("getMultipleAccounts", [[p["pool"] for p in batch], {"encoding": "base64"}])
                        or {}).get("value", [])
                parsed = []
                for p, v in zip(batch, accs):
                    pp = parse_pool(base64.b64decode(v["data"][0])) if v and v.get("owner") == PUMPSWAP else None
                    parsed.append(pp)
                vaults = [pp["sol_vault"] for pp in parsed if pp]
                vbal = {}
                for j in range(0, len(vaults), 100):
                    vv = (rpc("getMultipleAccounts", [vaults[j:j + 100], {"encoding": "jsonParsed"}]) or {}).get(
                        "value", [])
                    for addr, v in zip(vaults[j:j + 100], vv):
                        amt = (((v or {}).get("data") or {}).get("parsed") or {}).get("info", {}).get(
                            "tokenAmount", {}).get("uiAmount") if v else None
                        vbal[addr] = float(amt or 0)
                for p, pp in zip(batch, parsed):
                    rec = {"pool": p["pool"], "t_read": int(now)}
                    t0 = p["t0"]
                    if pp is None:
                        rec.update(state="closed", death_ts=p.get("pulled_ts"))
                    else:
                        sol = vbal.get(pp["sol_vault"], 0.0)
                        rec.update(lp_supply=pp["lp_supply"], sol_now=sol, quote_is_sol=pp["quote_is_sol"])
                        if pp["lp_supply"] == 0:
                            rec["state"] = "withdrawn"
                        elif pp["quote_is_sol"] and sol < a.dead_sol:
                            rec["state"] = "drained"
                        else:
                            rec["state"] = "alive"
                        pulled = p.get("pulled_ts")
                        if rec["state"] == "withdrawn":
                            if pulled and pulled < t0 + DAY:
                                rec["death_ts"], rec["death_src"] = pulled, "scorer"
                            else:
                                rec["death_ts"], rec["death_src"] = last_sig_time(rpc, pp["lp_mint"]), "lp_mint"
                        elif rec["state"] == "drained":
                            rec["death_ts"], rec["death_src"] = last_sig_time(rpc, p["pool"]), "last_trade"
                        else:
                            rec["last_trade"] = last_sig_time(rpc, p["pool"])
                            h = lp_holders(rpc, pp["lp_mint"])
                            if h:
                                rec.update(h)
                    fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
                with open(os.path.join(a.dir, "calls.json.tmp"), "w") as cf:
                    json.dump({"n": rpc.n}, cf)
                os.replace(os.path.join(a.dir, "calls.json.tmp"), os.path.join(a.dir, "calls.json"))
                print(f"  {min(i+100, len(todo))}/{len(todo)}  calls {rpc.n}  {time.strftime('%H:%M:%S')}",
                      flush=True)
    finally:
        with open(os.path.join(a.dir, "calls.json.tmp"), "w") as cf:
            json.dump({"n": rpc.n}, cf)
        os.replace(os.path.join(a.dir, "calls.json.tmp"), os.path.join(a.dir, "calls.json"))
    print("chain done", flush=True)


# ---------------------------------------------------------------- outcome

def gt_daily(pool, mint, timeout=20):
    url = (f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/day"
           f"?aggregate=1&limit=1000&currency=usd&token={mint}")
    data = http_json(url, timeout=timeout)
    rows = ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    return sorted(rows, key=lambda x: x[0])


def survivors(pools, chain, min_age_h):
    out = []
    for p in pools:
        c = chain.get(p["pool"])
        if not c:
            continue
        d = c.get("death_ts")
        if c["state"] == "alive" or (d and d >= p["t0"] + min_age_h * 3600):
            out.append(p)
    return out


def stage_outcome(a):
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    want = survivors(pools, chain, a.min_age_h)
    path = os.path.join(a.dir, "outcomes.jsonl")
    done = {r["pool"] for r in read_jsonl(path) if r.get("status") in ("ok", "404", "empty")}
    todo = [p for p in want if p["pool"] not in done]
    print(f"survivors >= {a.min_age_h} h: {len(want)}, done {len(done)}, to fetch {len(todo)} "
          f"(~{len(todo)*a.pace/3600:.1f} h)", flush=True)
    cool, errs, ok_run = 60, 0, 0
    pace = a.pace
    with open(path, "a") as fh:
        for i, p in enumerate(todo):
            while True:
                try:
                    c = gt_daily(p["pool"], p["token_mint"])
                    rec = {"pool": p["pool"], "status": "ok" if c else "empty", "c": c}
                    cool, errs = 60, 0
                    ok_run += 1
                    if ok_run >= 100 and pace > a.pace:  # 100 clean calls: speed back up 10%
                        pace, ok_run = max(a.pace, pace * 0.9), 0
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        # shared egress IPs: slow the steady pace too, not just this one wait
                        pace, ok_run = min(a.max_pace, pace * 1.5), 0
                        print(f"  429: waiting {cool} s, pace now {pace:.1f} s/pool", flush=True)
                        time.sleep(cool)
                        cool = min(cool * 2, 900)
                        continue
                    if e.code == 404:
                        rec = {"pool": p["pool"], "status": "404", "c": []}
                        break
                    errs += 1
                    time.sleep(30)
                except Exception as e:  # noqa: BLE001 (network: wait, retry the same pool)
                    errs += 1
                    print(f"  {type(e).__name__}: retry in {min(600, 30*errs)} s", flush=True)
                    time.sleep(min(600, 30 * errs))
                if errs >= 8:
                    rec, errs = {"pool": p["pool"], "status": "error", "c": []}, 0
                    break
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            fh.flush()
            if i % 25 == 0:
                os.fsync(fh.fileno())
                print(f"  {i+1}/{len(todo)} {time.strftime('%H:%M:%S')} pace {pace:.1f} s", flush=True)
            time.sleep(pace)
    print("outcome done", flush=True)


def _hx():
    """research/hundredx/hx.py (Helius reader: Hel, vault_px, find_vaults, sol_usd_daily), beside this file or in the
    repo layout."""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (here, os.path.join(here, "..", "hundredx")):
        if os.path.exists(os.path.join(d, "hx.py")) and d not in sys.path:
            sys.path.insert(0, d)
    import hx
    return hx


def hel_daily(hx, h, p, now, sol, max_day=None):
    """Daily closes (UTC day start, O=H=L=C, USD) rebuilt from the pool's vault balances on Helius, in the same
    shape as GeckoTerminal's ohlcv_list: close = SOL per token at the last tx before the day's end x that day's
    SOL/USD close. Daily for the first 15 days after creation, then every 2 days to 30, every 4 after (the report's
    entries are days 1/3/7, peaks read the later closes). Close 0 once the quote reserve is under DEAD_FRAC or the
    reserve product under DEAD_K_FRAC of the creation day's (LP pull / drain); the path stops there."""
    pool = p["pool"]
    lasts = h.tx_at(pool)
    if not lasts:
        return {"status": "empty", "c": []}
    def infer(txs):
        """Vaults from the tx balances: the pool account's own token + quote accounts (pumpswap pools own their
        vaults); token mint from the export if it is a real non-quote mint, else the pool's non-quote balance."""
        mint = p.get("token_mint")
        for t in txs:
            v = hx.find_vaults(t, pool, mint) if mint and mint not in hx.QUOTES else None
            if v and v[0] != v[1]:
                return v
            own = [b for b in hx._bal(t) if b["owner"] == pool and b["acct"]]
            tok = [b for b in own if b["mint"] not in hx.QUOTES]
            quo = [b for b in own if b["mint"] in hx.QUOTES]
            if tok and quo:
                return (max(tok, key=lambda b: b["amt"])["acct"], max(quo, key=lambda b: b["amt"])["acct"],
                        hx.QUOTES[max(quo, key=lambda b: b["amt"])["mint"]])
        return None
    vaults = None
    tv, sv = p.get("token_vault"), p.get("sol_vault")
    if tv and sv and tv != sv:
        vaults = (tv, sv, "SOL")
        if not any(hx.vault_px(t, vaults) for t in lasts):
            vaults = None  # columns may be swapped or missing: fall back to the tx balances
    if vaults is None:
        vaults = infer(lasts)
    if h.debug:
        print(f"  {pool}: export vaults token {tv} sol {sv} mint {p.get('token_mint')}; using {vaults}", flush=True)
        for t in lasts[:1]:
            for b in hx._bal(t):
                print(f"    newest tx {t.get('blockTime')} bal acct {b['acct']} owner {b['owner']} mint "
                      f"{b['mint']} amt {b['amt']:.6g}", flush=True)
    seen = [(float("inf"), lasts)]

    def pick(txs):
        for t in txs:
            if (t.get("meta") or {}).get("err") is None and vaults and hx.vault_px(t, vaults) is not None:
                return t
        return None

    def at(t):  # newest good tx <= t, answered from an earlier result when t falls inside it (no call)
        for lte, res in seen:
            ok = [x for x in res if x.get("blockTime") is not None]
            if lte >= t and ok and ok[-1]["blockTime"] < t:
                c = [x for x in ok if x["blockTime"] <= t and (x.get("meta") or {}).get("err") is None
                     and hx.vault_px(x, vaults) is not None]
                if c:
                    return c[0]
        res = h.tx_at(pool, lte=t)
        seen.append((t, res))
        if vaults is None:
            return None
        return pick(res)
    t_last = float(lasts[0].get("blockTime") or now)
    if vaults is None:  # newest txs don't show the vaults: try txs from the first day
        vaults = infer(h.tx_at(pool, lte=p["t0"] + DAY))
    if vaults is None:
        return {"status": "novault", "c": []}
    kind = vaults[2]
    d0 = int(p["t0"]) // DAY * DAY
    span = (min(t_last, now) - d0) / DAY
    if max_day:
        span = min(span, max_day)
    ks = [0] + [k for k in hx.sample_days(span) if k <= span]
    ref, c = {}, []
    for k in ks:
        d = d0 + k * DAY
        te = min(d + DAY - 1, now)
        tx = at(te)
        if tx is None:
            continue
        px, qres, tres = hx.vault_px(tx, vaults)
        if h.debug:
            print(f"    day {k} tx {tx.get('blockTime')} px {px:.6g} quote {qres:.6g} token {tres:.6g}", flush=True)
        if not ref:
            ref = {"q": qres, "k": qres * tres}
        if px <= 0 or qres < hx.DEAD_FRAC * ref["q"] or qres * tres < hx.DEAD_K_FRAC * ref["k"]:
            c.append([d, 0.0, 0.0, 0.0, 0.0, 0])
            break
        cl = px * hx._qusd(kind, d, sol)
        c.append([d, cl, cl, cl, cl, 0])
    return {"status": "ok" if c else "empty", "c": c, "quote": kind, "t_last": int(t_last),
            "q0": round(ref.get("q", 0), 4)}


def stage_outcome_helius(a):
    """Same daily path as `outcome` from Helius (main key HELIUS_API_KEY, getTransactionsForAddress 10 credits/call,
    --max-credits hard stop) -> DIR/outcomes_hel.jsonl; resumes on it. Pools GeckoTerminal already fetched ok keep
    their GT candles (--redo-gt refetches them); the report prefers Helius where both exist."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    hx = _hx()
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    want = survivors(pools, chain, a.min_age_h)
    gt_ok = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "outcomes.jsonl")) if r.get("status") == "ok"}
    path = os.path.join(a.dir, "outcomes_hel.jsonl")
    done = {r["pool"] for r in read_jsonl(path) if r.get("status") in ("ok", "empty", "novault")}
    todo = [p for p in want if p["pool"] not in done and (a.redo_gt or p["pool"] not in gt_ok)]
    if a.debug:
        pre = [x for x in a.debug.split(",") if x]
        todo = [p for p in want if any(p["pool"].startswith(x) for x in pre)]
    if a.probe:
        todo = todo[:a.probe]
    print(f"survivors >= {a.min_age_h} h: {len(want)}; GT ok {len(gt_ok & {p['pool'] for p in want})} "
          f"({'refetched' if a.redo_gt else 'kept'}); Helius done {len(done)}; to fetch {len(todo)}; rps {a.rps}, "
          f"workers {a.workers}, credit cap {a.max_credits:,}", flush=True)
    sol = hx.sol_usd_daily()
    print(f"SOL/USD days {len(sol)}", flush=True)
    h, now, lock, t0 = hx.Hel(a.rps, a.max_credits), time.time(), threading.Lock(), time.time()
    h.debug = bool(a.debug)
    stats = {"n": 0, "ok": 0}
    with open(path if not a.debug else os.devnull, "a") as fh:
        def one(p):
            try:
                rec = hel_daily(hx, h, p, now, sol)
            except Exception as e:  # noqa: BLE001 (one bad pool must not stop the run; retried next run)
                rec = {"status": "error", "c": [], "why": f"{type(e).__name__}: {e}"[:300]}
                print(f"  ERROR {p['pool'][:10]} {rec['why']}", file=sys.stderr, flush=True)
            rec.update(pool=p["pool"], t=int(now), src="helius")
            with lock:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
                stats["n"] += 1
                stats["ok"] += rec["status"] == "ok"
                n = stats["n"]
                if a.debug or a.probe:
                    cs = rec["c"]
                    print(f"  {p['pool'][:10]} {rec['status']} {len(cs)} closes, q0 {rec.get('q0')} SOL: "
                          f"{[round(x[4] / cs[0][4], 3) if cs and cs[0][4] else 0 for x in cs][:20]}", flush=True)
                if n % 50 == 0 or n == len(todo):
                    os.fsync(fh.fileno())
                    rate = n / max(time.time() - t0, 1) * 3600
                    print(f"  {n}/{len(todo)} {time.strftime('%H:%M:%S')}  ok {stats['ok']}  {rate:,.0f}/h  "
                          f"~{(len(todo)-n)/max(rate,1e-9):.1f} h left  credits {h.credits:,} "
                          f"(~{h.credits/n:.0f}/pool, ~{h.credits/n*len(todo)/1e6:.2f}M projected)  429s {h.r429}",
                          flush=True)
        with ThreadPoolExecutor(a.workers) as ex:
            list(ex.map(one, todo))
    print(f"outcome-helius done; credits {h.credits:,} in {h.calls:,} calls", flush=True)


# ---------------------------------------------------------------- report

def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def trade(candles, t_entry, death_ts, fee, ladder=(3, 10, 100)):
    """Buy at the close of the day candle containing t_entry. Returns (hold_ret, ladder_ret, peak_mult) or None.
    hold = held to the last close (0 if pulled); ladder = Jerome's thirds at 3x/10x/100x of entry, rest held."""
    day0 = (int(t_entry) // DAY) * DAY
    cs = [c for c in candles if c[0] >= day0]
    if not cs or cs[0][0] != day0 or not cs[0][4]:
        return None
    px = cs[0][4]
    later = [c for c in cs[1:] if not death_ts or c[0] + DAY <= death_ts]
    pulled = bool(death_ts and death_ts > t_entry)
    peak = max([c[4] for c in later], default=px) / px
    last = (later[-1][4] / px) if later else 1.0
    end = 0.0 if pulled else last
    hold = end * (1 - fee) - 1
    held, got = 1.0, 0.0
    for m in ladder:
        part = 1.0 / len(ladder)
        if peak >= m:
            got += part * m
            held -= part
    lad = (got + held * end) * (1 - fee) - 1
    return hold, lad, peak


def stage_report(a):
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    outc = {r["pool"]: r["c"] for r in read_jsonl(os.path.join(a.dir, "outcomes.jsonl")) if r.get("c")}
    n_gt = len(outc)
    hel = {r["pool"]: r["c"] for r in read_jsonl(os.path.join(a.dir, "outcomes_hel.jsonl"))
           if r.get("status") == "ok" and r.get("c")}
    src_line = f"daily closes: Helius {len(hel)} pools, GeckoTerminal {len(set(outc) - set(hel))} (of {n_gt} GT)"
    outc.update(hel)  # Helius wins where both exist
    pools = [p for p in pools if p["pool"] in chain]
    pools.sort(key=lambda p: p["t0"])
    out = []

    def pr(s=""):
        out.append(s)
        print(s, flush=True)

    n = len(pools)
    if not n:
        raise SystemExit("no pools with chain data yet")
    lo, hi = pools[0]["t0"], pools[-1]["t0"]
    days = max(1.0, (hi - lo) / DAY)
    pr(f"=== HAND-MADE PUMPSWAP POOLS: {n} ({n/days:.0f}/day), created "
       f"{time.strftime('%Y-%m-%d', time.gmtime(lo))} .. {time.strftime('%Y-%m-%d', time.gmtime(hi))} UTC ===")
    st = {}
    for p in pools:
        s = chain[p["pool"]]["state"]
        st[s] = st.get(s, 0) + 1
    pr(src_line)
    pr("state now: " + ", ".join(f"{k} {v} ({v/n*100:.1f}%)" for k, v in sorted(st.items(), key=lambda x: -x[1])))

    # survival curve
    pr("")
    pr("SURVIVAL (share of pools with liquidity still in at each age; dead = withdrawn / drained / closed)")
    ages = [(600, "10 min"), (3600, "1 h"), (6 * 3600, "6 h"), (DAY, "1 day"), (3 * DAY, "3 days"),
            (7 * DAY, "7 days")]
    row = []
    for s, lab in ages:
        elig = [p for p in pools if chain[p["pool"]]["t_read"] - p["t0"] >= s]
        alive = [p for p in elig if chain[p["pool"]]["state"] == "alive" or
                 (chain[p["pool"]].get("death_ts") and chain[p["pool"]]["death_ts"] >= p["t0"] + s)]
        unk = sum(1 for p in elig if chain[p["pool"]]["state"] != "alive" and not chain[p["pool"]].get("death_ts"))
        row.append(f"{lab} {len(alive)/max(1,len(elig))*100:.2f}% ({len(alive)}/{len(elig)})")
    pr("  " + " | ".join(row) + (f"   [{unk} dead pools have no death time: counted dead]" if unk else ""))

    # fate after day 1
    s1 = survivors(pools, chain, 24)
    later_dead = [p for p in s1 if chain[p["pool"]]["state"] != "alive"]
    pr("")
    pr(f"SURVIVED 1 DAY: {len(s1)} pools ({len(s1)/n*100:.2f}%, {len(s1)/days:.1f}/day). Since then: alive now "
       f"{len(s1)-len(later_dead)}, died later {len(later_dead)} ("
       f"{len(later_dead)/max(1,len(s1))*100:.0f}%), median day of later death "
       f"{q([(chain[p['pool']]['death_ts']-p['t0'])/DAY for p in later_dead if chain[p['pool']].get('death_ts')], .5):.1f}")
    alive = [chain[p["pool"]] for p in s1 if chain[p["pool"]]["state"] == "alive"]
    if alive:
        pr(f"  alive survivors: median SOL in pool now {q([c.get('sol_now', 0) for c in alive], .5):.1f}; LP mostly "
           f"in program accounts (locked/burned) {sum(1 for c in alive if c.get('lp_prog', 0) >= .5)} / "
           f"{len(alive)}; LP mostly wallet-held (pullable) {sum(1 for c in alive if c.get('lp_wallet', 0) >= .5)}; "
           f"last trade > 3 days ago {sum(1 for c in alive if c.get('last_trade') and c['t_read']-c['last_trade'] > 3*DAY)}")

    # early-peak 10x (scorer window SOL peak; price ~ SOL^2 in a constant-product pool)
    pk = [((p.get("peak_sol") or 0) / p["sol_at_decide"]) ** 2 for p in pools
          if p.get("sol_at_decide") and p.get("peak_sol")]
    if pk:
        pr("")
        pr(f"EARLY PEAK (scorer watch window, price ~ (peak SOL / SOL at second 4)^2, {len(pk)} pools): "
           + ", ".join(f">= {m}x {sum(1 for x in pk if x >= m)} ({sum(1 for x in pk if x >= m)/len(pk)*100:.2f}%)"
                       for m in (2, 5, 10, 100)))
        tenx = [p for p in pools if p.get("sol_at_decide") and p.get("peak_sol")
                and (p["peak_sol"] / p["sol_at_decide"]) ** 2 >= 10]
        if tenx:
            sv = sum(1 for p in tenx if p in s1)
            pr(f"  of the {len(tenx)} early 10x pools, {sv} survived 1 day, {len(tenx)-sv} died inside day 1")

    # entries after surviving N days
    for ent_d in (1, 3, 7):
        rows = []
        for p in survivors(pools, chain, ent_d * 24):
            c = outc.get(p["pool"])
            if not c:
                continue
            r = trade(c, p["t0"] + ent_d * DAY, chain[p["pool"]].get("death_ts"), a.fee)
            if r:
                rows.append((p, r))
        if not rows:
            continue
        h = [r[0] for _, r in rows]
        lad = [r[1] for _, r in rows]
        pkm = [r[2] for _, r in rows]
        pr("")
        pr(f"ENTRY {ent_d} DAY(S) AFTER CREATION (buy at that day's close, survivors with daily closes: {len(rows)}; "
           f"fee {a.fee*100:.0f}% round trip, pull after entry = -100% of what is held)")
        pr("  later peak close >= entry x: " + ", ".join(
            f"{m}x {sum(1 for x in pkm if x >= m)} ({sum(1 for x in pkm if x >= m)/len(pkm)*100:.1f}%)"
            for m in (2, 3, 5, 10, 30, 100)))
        pr(f"  hold to now: mean {sum(h)/len(h)*100:+.0f}%  median {q(h,.5)*100:+.0f}%  win {sum(1 for x in h if x>0)/len(h)*100:.0f}%  "
           f"pulled after entry {sum(1 for p, _ in rows if chain[p['pool']].get('death_ts'))}")
        pr(f"  thirds at 3x/10x/100x: mean {sum(lad)/len(lad)*100:+.0f}%  median {q(lad,.5)*100:+.0f}%  "
           f"win {sum(1 for x in lad if x>0)/len(lad)*100:.0f}%")
        half = len(rows) // 2
        for lab, part in (("first half", rows[:half]), ("second half", rows[half:])):
            if part:
                ll = [r[1] for _, r in part]
                pr(f"    {lab}: n {len(part)} thirds mean {sum(ll)/len(ll)*100:+.0f}% median {q(ll,.5)*100:+.0f}%")
        top = sorted(rows, key=lambda x: -x[1][2])[:5]
        pr("  top runners: " + "; ".join(f"{p['pool'][:8]} {r[2]:.0f}x" for p, r in top))
        ex = sorted(lad)[:-3] if len(lad) > 3 else lad
        pr(f"  thirds mean without the best 3: {sum(ex)/max(1,len(ex))*100:+.0f}%")

    # what separates survivors (and survivor runners) at second 4: univariate fifths + creator history
    surv_set = {p["pool"] for p in s1}
    hist = {}
    for p in pools:                                   # rebuild with survival known only once 1 day has passed
        cr = p.get("creator")
        lst = hist.setdefault(cr, [])
        p["_cr_prior_surv"] = sum(1 for t0, sv in lst if t0 + DAY <= p["t0"] and sv)
        p["_cr_prior_done"] = sum(1 for t0, sv in lst if t0 + DAY <= p["t0"])
        lst.append((p["t0"], p["pool"] in surv_set))
    keys = {}
    for p in pools:
        for k, v in (p.get("feat") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                keys[k] = keys.get(k, 0) + 1
    for k in ("sol_at_decide", "liq_usd", "score", "rw", "_cr_prior_done", "_cr_prior_surv"):
        keys[k] = n
    feats = [k for k, c in keys.items() if c >= 0.5 * n]

    def val(p, k):
        v = p.get(k) if k in p else (p.get("feat") or {}).get(k)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    pr("")
    pr(f"WHAT SEPARATES 1-DAY SURVIVORS at second 4 (base rate {len(s1)/n*100:.2f}%): survival rate by fifth of each "
       "feature (lowest -> highest), both time halves must agree; top 15 by spread")
    half_t = pools[n // 2]["t0"]
    res = []
    for k in feats:
        xs = [(val(p, k), p["pool"] in surv_set, p["t0"] < half_t) for p in pools if val(p, k) is not None]
        if len(xs) < 200:
            continue
        xs.sort(key=lambda z: z[0])
        fifths = [xs[i * len(xs) // 5:(i + 1) * len(xs) // 5] for i in range(5)]
        rate = [sum(1 for z in f if z[1]) / max(1, len(f)) for f in fifths]
        agree = []
        for hh in (True, False):
            sub = [z for z in xs if z[2] == hh]
            ff = [sub[i * len(sub) // 5:(i + 1) * len(sub) // 5] for i in range(5)]
            rr = [sum(1 for z in f if z[1]) / max(1, len(f)) for f in ff]
            agree.append(rr[-1] - rr[0])
        same = agree[0] * agree[1] > 0
        res.append((abs(rate[-1] - rate[0]) if same else 0, k, rate, agree, same, fifths[-1][0][0], fifths[0][-1][0]))
    for spread, k, rate, agree, same, top_lo, bot_hi in sorted(res, key=lambda r: -r[0])[:15]:
        pr(f"  {k:28s} " + " ".join(f"{r*100:5.2f}%" for r in rate) +
           f"   halves {agree[0]*100:+.2f}/{agree[1]*100:+.2f}  {'agree' if same else 'DISAGREE'}  "
           f"(bottom fifth <= {bot_hi:.4g}, top fifth >= {top_lo:.4g})")
    with open(os.path.join(a.dir, "report.txt.tmp"), "w") as fh:
        fh.write("\n".join(out) + "\n")
    os.replace(os.path.join(a.dir, "report.txt.tmp"), os.path.join(a.dir, "report.txt"))


def main(argv=None):
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    e = sp.add_parser("export")
    e.add_argument("--out", default="/tmp/hm")
    e.add_argument("--db")
    e.add_argument("--key")
    c = sp.add_parser("chain")
    c.add_argument("--dir", default="/tmp/hm")
    c.add_argument("--max-calls", type=int, default=60000)
    c.add_argument("--rps", type=float, default=8)
    c.add_argument("--dead-sol", type=float, default=1.0)
    o = sp.add_parser("outcome")
    o.add_argument("--dir", default="/tmp/hm")
    o.add_argument("--pace", type=float, default=2.2)
    o.add_argument("--min-age-h", type=float, default=24)
    o.add_argument("--max-pace", type=float, default=20)
    oh = sp.add_parser("outcome-helius")
    oh.add_argument("--dir", default="/tmp/hm")
    oh.add_argument("--min-age-h", type=float, default=24)
    oh.add_argument("--rps", type=float, default=8)
    oh.add_argument("--workers", type=int, default=8)
    oh.add_argument("--max-credits", type=int, default=1000000)
    oh.add_argument("--redo-gt", action="store_true", help="refetch pools GT already has (default: keep GT)")
    oh.add_argument("--probe", type=int, default=0, help="first N pools only, closes printed")
    oh.add_argument("--debug", default="", help="comma-separated pool prefixes: verbose, nothing written")
    r = sp.add_parser("report")
    r.add_argument("--dir", default="/tmp/hm")
    r.add_argument("--fee", type=float, default=0.02)
    a = ap.parse_args(argv)
    {"export": stage_export, "chain": stage_chain, "outcome": stage_outcome,
     "outcome-helius": stage_outcome_helius, "report": stage_report}[a.cmd](a)


if __name__ == "__main__":
    main()
