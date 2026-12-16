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
           python hmsurv.py outcome-helius --dir /tmp/hm [--probe 20] [--max-credits 100000] [--redo-gt]
           (12-16: only pools survive-helius read alive at 24 h; --all-survivors = old chain-only set)
  survive-curve (12-16, Jerome: survival inside the first day, buy earlier?) reserves at 1 min .. 7 d for a fair
           sample of ALL pools + every 24 h survivor -> DIR/surv_curve.jsonl; curve-report = survival by age,
           P(alive 24 h | alive X), when pulls happen, payoff of buying every pool alive at X
           python hmsurv.py survive-curve --dir /tmp/hm [--sample 2000]; python hmsurv.py curve-report --dir /tmp/hm
  report   (stdlib, offline) survival curve, fate after day 1, returns from entries at 1/3/7 days after creation
           (hold to now, or Jerome's thirds at 3x/10x/100x), 10x rates, early-peak 10x among pools that died, what
           separates survivors and survivor-runners (decide-time features + creator history, both time halves)
           python hmsurv.py report --dir /tmp/hm [--fee 0.02]

Pricing: GeckoTerminal daily closes priced in the token (token=mint), so day closes only: an intraday peak shows as
the daily high, a run and a pull on the same day show as nothing. A pull = -100% for whatever was still held.
Observational (untouched pools): hypotheses only, per CLAUDE.md, never a sizing call.
"""
from collections import defaultdict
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


def survivors(pools, chain, min_age_h, only=None):
    """Chain-stage survivors (alive, or dated dead >= min_age_h after creation). only = a set of pools to keep
    (verified(): the pools survive-helius READ alive at 24 h)."""
    out = []
    for p in pools:
        c = chain.get(p["pool"])
        if not c or (only is not None and p["pool"] not in only):
            continue
        d = c.get("death_ts")
        if c["state"] == "alive" or (d and d >= p["t0"] + min_age_h * 3600):
            out.append(p)
    return out


def stage_outcome(a):
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    print(f"reserve check (surv_hel.jsonl) moved {apply_surv(chain, a.dir)} pools to dead", flush=True)
    only, line = verified(a.dir, a.all_survivors)
    print(line, flush=True)
    want = survivors(pools, chain, a.min_age_h, only)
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


def pool_account_vaults(hx, h, pool):
    """(token vault, quote vault, quote kind, token mint) read from the pumpswap pool account itself (getAccountInfo,
    1 credit): base mint at 43, quote mint at 75, base vault at 139, quote vault at 171 (the layout stage_chain
    reads). The authoritative vault pair (12-16: the export / tx-balance guesses read dust on probe pools). None if
    the account is gone, isn't a pumpswap pool, or neither side is a quote mint."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                       "params": [pool, {"encoding": "base64"}]}).encode()
    for attempt in range(5):
        with h.lock:
            h.credits += 1
            h.calls += 1
        try:
            req = urllib.request.Request(h.url, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.loads(r.read())
            break
        except Exception as e:  # noqa: BLE001 (network / 429: retry)
            if attempt == 4:
                raise RuntimeError(f"getAccountInfo failed: {type(e).__name__}") from None
            time.sleep(2 * (attempt + 1))
    v = (res.get("result") or {}).get("value")
    if not v or v.get("owner") != PUMPSWAP:
        return None
    raw = base64.b64decode(v["data"][0])
    if len(raw) < 211:
        return None
    k = lambda o: b58(raw[o:o + 32])
    base, quote, bv, qv = k(43), k(75), k(139), k(171)
    if quote in hx.QUOTES and base not in hx.QUOTES:
        return bv, qv, hx.QUOTES[quote], base
    if base in hx.QUOTES and quote not in hx.QUOTES:
        return qv, bv, hx.QUOTES[base], quote
    return None


def hel_daily(hx, h, p, now, sol, max_day=None, log=None):
    """Daily closes (UTC day start, O=H=L=C, USD) rebuilt from the pool's vault balances on Helius, in the same
    shape as GeckoTerminal's ohlcv_list: close = quote per token at the last tx before the day's end x that day's
    SOL/USD close. Daily for the first 15 days after creation, then every 2 days to 30, every 4 after (the report's
    entries are days 1/3/7, peaks read the later closes).
    Vaults come from the pool account (`pool_account_vaults`); the export's vault columns are only a fallback.
    Reference = the pool's opening reserves (its first txs, oldest first) and then the running peak of every read,
    so a pool drained before the first day's end reads close 0 on day 0 (12-16: the chain stage dates a drained /
    withdrawn pool's death by its LAST signature, so pulled pools with later stray txs pass the 24 h survivor
    filter; with the reference taken at the first day-end read they never looked dead). Close 0 once the quote
    reserve is under DEAD_FRAC or the reserve product under DEAD_K_FRAC of the reference; the path stops there and
    `t_dead` = blockTime of the first dead read (upper bound on the pull time)."""
    say = log if log is not None else (lambda s: None)
    pool = p["pool"]
    src = "pool account"
    pv = pool_account_vaults(hx, h, pool)
    if pv:
        vaults, mint = pv[:3], pv[3]
    else:
        tv, sv = p.get("token_vault"), p.get("sol_vault")
        vaults, mint, src = ((tv, sv, "SOL") if tv and sv and tv != sv else None), p.get("token_mint"), "export"
    say(f"  {pool}: vaults from {src}: token {vaults and vaults[0]} quote {vaults and vaults[1]} "
        f"({vaults and vaults[2]}), mint {mint}; export token_vault {p.get('token_vault')} sol_vault "
        f"{p.get('sol_vault')} mint {p.get('token_mint')}")
    if vaults is None:
        return {"status": "novault", "c": []}
    good = lambda x: (x.get("meta") or {}).get("err") is None and hx.vault_px(x, vaults) is not None
    first = h.tx_at(pool, desc=False)
    if not first:
        return {"status": "empty", "c": []}
    lasts = h.tx_at(pool)
    opening = [x for x in first if good(x) and hx.vault_px(x, vaults)[1] > 0]
    for x in (first[:2] + lasts[:1]):
        for b_ in hx._bal(x):
            say(f"    tx {x.get('blockTime')} bal acct {b_['acct']} owner {b_['owner']} mint {b_['mint']} "
                f"amt {b_['amt']:.6g}{'  <- VAULT' if b_['acct'] in vaults[:2] else ''}")
    if not opening:
        say("    no opening tx holds both vaults")
        return {"status": "novault", "c": []}
    _, q_open, t_open = hx.vault_px(opening[-1], vaults)
    say(f"    opening tx {opening[-1].get('blockTime')} quote {q_open:.6g} token {t_open:.6g}")
    seen = [(float("inf"), lasts)]

    def at(t):  # newest good tx <= t, answered from an earlier result when t falls inside it (no call)
        for lte, res in seen:
            ok = [x for x in res if x.get("blockTime") is not None]
            if lte >= t and ok and ok[-1]["blockTime"] < t:
                c = [x for x in ok if x["blockTime"] <= t and good(x)]
                if c:
                    return c[0]
        res = h.tx_at(pool, lte=t)
        seen.append((t, res))
        return next((x for x in res if good(x)), None)
    t_last = float((lasts[0] if lasts else first[-1]).get("blockTime") or now)
    kind = vaults[2]
    d0 = int(p["t0"]) // DAY * DAY
    span = (min(t_last, now) - d0) / DAY
    if max_day:
        span = min(span, max_day)
    ks = [0] + [k for k in hx.sample_days(span) if k <= span]
    ref = {"q": q_open, "k": q_open * t_open}
    c, t_dead = [], None
    for k in ks:
        d = d0 + k * DAY
        te = min(d + DAY - 1, now)
        tx = at(te)
        if tx is None:
            continue
        px, qres, tres = hx.vault_px(tx, vaults)
        dead = px <= 0 or qres < hx.DEAD_FRAC * ref["q"] or qres * tres < hx.DEAD_K_FRAC * ref["k"]
        say(f"    day {k} tx {tx.get('blockTime')} px {px:.6g} quote {qres:.6g} token {tres:.6g} "
            f"(ref quote {ref['q']:.6g}){'  DEAD' if dead else ''}")
        if dead:
            c.append([d, 0.0, 0.0, 0.0, 0.0, 0])
            t_dead = int(tx.get("blockTime") or te)
            break
        ref = {"q": max(ref["q"], qres), "k": max(ref["k"], qres * tres)}
        cl = px * hx._qusd(kind, d, sol)
        c.append([d, cl, cl, cl, cl, 0])
    return {"status": "ok" if c else "empty", "c": c, "quote": kind, "t_last": int(t_last),
            "q0": round(q_open, 4), "t_dead": t_dead, "vsrc": src}


def verified(d, allow_all=False):
    """12-16 (Jerome: outcome-helius set out to fetch 6,253 pools at ~240 credits each for ~219 real survivors):
    the set of pools survive-helius READ alive at 24 h (status ok, alive true). apply_surv only demotes pools read
    dead, so pools the reserve check never read (no record, empty / novault / error) stayed 'survivors' on the chain
    stage's last-signature date. Returns (set or None, line): None = no surv_hel.jsonl or allow_all (old behaviour)."""
    rows = read_jsonl(os.path.join(d, "surv_hel.jsonl"))
    if allow_all or not rows:
        why = "--all-survivors" if allow_all else "no surv_hel.jsonl"
        return None, f"survivor set: chain stage only ({why}; pools the reserve check never read are included)"
    last = {}
    for r in rows:
        last[r["pool"]] = r
    alive = {k for k, r in last.items() if r.get("status") == "ok" and r.get("alive")}
    n_ok = sum(1 for r in last.values() if r.get("status") == "ok")
    return alive, (f"survivor set: read alive at 24 h by survive-helius {len(alive):,} (of {n_ok:,} read ok, "
                   f"{len(last) - n_ok:,} unread / no vault / error left out; --all-survivors = old chain-only set)")


def apply_surv(chain, d):
    """Fold DIR/surv_hel.jsonl (stage survive-helius) into the chain records: a pool whose quote vault held under
    DEAD_FRAC of its scorer SOL at its last tx before the cut-off is dead by then (death_ts = that tx's time, an
    upper bound), whatever the chain stage dated. 12-16 Jerome: most hand-made pools rug within hours; the chain
    stage dates a drained / withdrawn pool by its LAST signature (stray txs, LP-mint closes), so 44,009 'survived
    24 h'. Returns the number of pools moved."""
    n = 0
    for r in read_jsonl(os.path.join(d, "surv_hel.jsonl")):
        cr = chain.get(r["pool"])
        if cr is None or r.get("status") != "ok" or r.get("alive"):
            continue
        td = r.get("t_tx")
        if cr["state"] == "alive" or not cr.get("death_ts") or (td and td < cr["death_ts"]):
            cr.update(state=cr["state"] if cr["state"] != "alive" else "drained", death_ts=td,
                      death_src="helius_reserve")
            n += 1
    return n


def stage_survive_helius(a):
    """Reserve check of the survivor set: for each chain-stage survivor (>= --min-age-h), the pool's quote vault
    (vaults from the pool account) at its newest tx at or before creation + min-age, vs the scorer's SOL (max of
    sol_at_decide and peak_sol; opening reserves when those are missing or the quote isn't SOL). alive = still
    >= DEAD_FRAC of it. One getTransactionsForAddress (10 credits) + one getAccountInfo (1) per pool.
    --sample N = N pools in hash order (a fair sample: the survivor share is known long before the full pass).
    Writes DIR/surv_hel.jsonl (resumes; outcome-helius / outcome / report read it through apply_surv)."""
    from concurrent.futures import ThreadPoolExecutor
    import hashlib
    import threading
    hx = _hx()
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    want = survivors(pools, chain, a.min_age_h)
    want.sort(key=lambda p: hashlib.md5(p["pool"].encode()).hexdigest())
    path = os.path.join(a.dir, "surv_hel.jsonl")
    prev = {r["pool"]: r for r in read_jsonl(path) if r.get("status") in ("ok", "novault", "empty")}
    pick = want[:a.sample] if a.sample else want
    if a.debug:
        pre = [x for x in a.debug.split(",") if x]
        pick = [p for p in want if any(p["pool"].startswith(x) for x in pre)]
    todo = [p for p in pick if p["pool"] not in prev or a.debug]
    cut = a.min_age_h * 3600
    h, lock, t_start = hx.Hel(a.rps, a.max_credits), threading.Lock(), time.time()
    h.debug = bool(a.debug)
    st = {"n": 0, "ok": 0, "alive": 0}
    for r in prev.values():
        if r["pool"] in {p["pool"] for p in pick} and r.get("status") == "ok":
            st["ok"] += 1
            st["alive"] += bool(r.get("alive"))
    print(f"chain-stage survivors >= {a.min_age_h} h: {len(want)}; checking {len(pick)} "
          f"({'sample' if a.sample else 'all'}), done {len(pick) - len(todo)}, to read {len(todo)}; ~11 credits/pool",
          flush=True)

    def one(p):
        pool, lines = p["pool"], []
        rec = {"pool": pool, "t": int(time.time())}
        try:
            pv = pool_account_vaults(hx, h, pool)
            if pv:
                vaults, rec["vsrc"] = pv[:3], "pool account"
            else:
                tv, sv = p.get("token_vault"), p.get("sol_vault")
                vaults, rec["vsrc"] = ((tv, sv, "SOL") if tv and sv and tv != sv else None), "export"
            if vaults is None:
                rec["status"] = "novault"
            else:
                good = lambda x: (x.get("meta") or {}).get("err") is None and hx.vault_px(x, vaults) is not None
                res = h.tx_at(pool, lte=p["t0"] + cut)
                tx = next((x for x in res if good(x)), None)
                ref = max(p.get("sol_at_decide") or 0, p.get("peak_sol") or 0) if vaults[2] == "SOL" else 0
                if tx is not None and ref <= 0:
                    op = next((x for x in reversed(h.tx_at(pool, desc=False)) if good(x)), None)
                    ref = hx.vault_px(op, vaults)[1] if op else 0
                if tx is None or ref <= 0:
                    rec["status"] = "empty"
                else:
                    _, q, tk = hx.vault_px(tx, vaults)
                    rec.update(status="ok", q=round(q, 6), ref=round(ref, 4), t_tx=int(tx.get("blockTime") or 0),
                               alive=q >= hx.DEAD_FRAC * ref, kind=vaults[2])
                lines.append(f"  {pool[:10]} vaults {rec['vsrc']} {vaults[:2]} tx {tx and tx.get('blockTime')} "
                             f"(cut {int(p['t0'] + cut)}) quote {rec.get('q')} ref {rec.get('ref')} -> "
                             f"{'ALIVE' if rec.get('alive') else 'dead' if rec['status'] == 'ok' else rec['status']}")
        except Exception as e:  # noqa: BLE001 (one bad pool must not stop the run; retried next run)
            rec.update(status="error", why=f"{type(e).__name__}: {e}"[:200])
            lines.append(f"  ERROR {pool[:10]} {rec['why']}")
        with lock:
            if a.debug or a.verbose:
                for ln in lines:
                    print(ln, flush=True)
            if not a.debug:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
            st["n"] += 1
            st["ok"] += rec["status"] == "ok"
            st["alive"] += bool(rec.get("alive"))
            n = st["n"]
            if n % 200 == 0 or n == len(todo):
                if not a.debug:
                    os.fsync(fh.fileno())
                sh = st["alive"] / max(st["ok"], 1)
                print(f"  {n}/{len(todo)} {time.strftime('%H:%M:%S')}  read ok {st['ok']}  alive at "
                      f"{a.min_age_h:g} h {st['alive']} ({sh*100:.1f}% -> ~{sh*len(want):,.0f} of {len(want):,} "
                      f"chain-stage survivors)  credits {h.credits:,}", flush=True)
    with open(path if not a.debug else os.devnull, "a") as fh:
        with ThreadPoolExecutor(a.workers) as ex:
            list(ex.map(one, todo))
    sh = st["alive"] / max(st["ok"], 1)
    print(f"survive-helius done: {st['alive']} of {st['ok']} read pools alive at {a.min_age_h:g} h ({sh*100:.1f}%); "
          f"projected {sh*len(want):,.0f} real survivors of {len(want):,}; credits {h.credits:,} "
          f"in {time.time()-t_start:.0f} s", flush=True)


def stage_survive_check(a):
    """False-death checks on surv_hel.jsonl (free, no calls): status counts (unread pools), how far the quote vault
    fell (q / ref), hours from creation to the dead read, and the GeckoTerminal cross-check: a pool read dead at
    24 h whose GT daily candles still show >= --gt-vol USD of volume on day 2 or later contradicts the read (pool
    still trading). Prints the contradictions and a sample of dead pools with GeckoTerminal links."""
    pools = {p["pool"]: p for p in read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))}
    recs = [r for r in read_jsonl(os.path.join(a.dir, "surv_hel.jsonl"))]
    gt = {r["pool"]: r["c"] for r in read_jsonl(os.path.join(a.dir, "outcomes.jsonl")) if r.get("c")}
    st = {}
    for r in recs:
        k = r.get("status") + ("/alive" if r.get("alive") else "/dead" if r.get("status") == "ok" else "")
        st[k] = st.get(k, 0) + 1
    print(f"surv_hel rows {len(recs)}: " + ", ".join(f"{k} {v}" for k, v in sorted(st.items(), key=lambda x: -x[1])))
    errs = [r.get("why", "") for r in recs if r.get("status") == "error"]
    if errs:
        print("  errors e.g.: " + " | ".join(sorted(set(e[:80] for e in errs))[:3]))
    ok = [r for r in recs if r.get("status") == "ok"]
    dead = [r for r in ok if not r.get("alive")]
    alive = [r for r in ok if r.get("alive")]
    fr = sorted(r["q"] / r["ref"] for r in dead if r.get("ref"))
    if fr:
        cut = lambda x: sum(1 for v in fr if v < x) / len(fr) * 100
        print(f"dead pools: quote left / scorer SOL: under 0.1% {cut(.001):.0f}%, under 1% {cut(.01):.0f}%, "
              f"under 5% {cut(.05):.0f}%; median {q(fr, .5):.2g}")
    hrs = [(r["t_tx"] - pools[r["pool"]]["t0"]) / 3600 for r in dead if r.get("t_tx") and r["pool"] in pools]
    if hrs:
        print(f"  hours from creation to the dead read (last tx before 24 h, upper bound on the pull): median "
              f"{q(hrs, .5):.1f}, p25 {q(hrs, .25):.1f}, p75 {q(hrs, .75):.1f}")
    sols = [r["ref"] for r in ok]
    print(f"scorer SOL (ref) median {q(sols, .5):.1f}; alive pools: " +
          ", ".join(f"{r['pool'][:10]} q {r['q']:.1f}/{r['ref']:.1f}" for r in alive[:10]))
    # GeckoTerminal cross-check
    chk, bad = 0, []
    for r in dead:
        c = gt.get(r["pool"])
        p = pools.get(r["pool"])
        if not c or not p:
            continue
        chk += 1
        d2 = int(p["t0"]) // DAY * DAY + 2 * DAY
        v = sum(float(x[5] or 0) for x in c if x[0] >= d2)
        if v >= a.gt_vol:
            bad.append((r, v))
    print(f"GT cross-check: {chk} dead pools have GT candles; {len(bad)} still show >= ${a.gt_vol:,.0f} volume from "
          f"day 2 on (possible false deaths)")
    for r, v in sorted(bad, key=lambda x: -x[1])[:15]:
        print(f"  {r['pool']} q {r['q']:.3g} / ref {r['ref']:.1f} SOL, GT vol day2+ ${v:,.0f}  "
              f"https://www.geckoterminal.com/solana/pools/{r['pool']}")
    print("sample dead pools (check by hand on GeckoTerminal / Solscan):")
    for r in sorted(dead, key=lambda r: r["pool"])[:8]:
        p = pools.get(r["pool"], {})
        print(f"  {r['pool']} q {r['q']:.3g} / ref {r['ref']:.1f} SOL, dead read "
              f"{(r['t_tx'] - p.get('t0', r['t_tx'])) / 3600:.1f} h after creation  "
              f"https://www.geckoterminal.com/solana/pools/{r['pool']}")


CURVE_AGES_MIN = (1, 2, 3, 6, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 360, 480, 720, 1080, 1440, 2880, 4320,
                  10080)


def curve_read(hx, h, p, ages_min=CURVE_AGES_MIN, log=None):
    """Reserve path of one pool at fixed ages after creation (12-16, Jerome: is there a point inside the first day
    where survival already looks like the 24 h survivors', so we buy earlier and cheaper?). Vaults from the pool
    account; the opening read (oldest txs) gives age 0; each age reads the newest good tx at or before t0 + age
    (reserves only change on a tx, so that tx's balances ARE the pool at that age). Reference = max of the scorer SOL
    (sol_at_decide, peak_sol; SOL pools), the opening reserve and every earlier read; dead = quote under DEAD_FRAC or
    reserve product under DEAD_K_FRAC of it. A pull is final: the path stops at the first dead read (later ages
    dead, no more calls). One call answers several ages when they fall inside an earlier result.
    reads = [[age_min, t_tx, px (quote per token), quote reserve, alive]]."""
    say = log if log is not None else (lambda s: None)
    pool, t0 = p["pool"], int(p["t0"])
    pv = pool_account_vaults(hx, h, pool)
    if pv:
        vaults, src = pv[:3], "pool account"
    else:
        tv, sv = p.get("token_vault"), p.get("sol_vault")
        vaults, src = ((tv, sv, "SOL") if tv and sv and tv != sv else None), "export"
    if vaults is None:
        return {"status": "novault", "vsrc": src}
    good = lambda x: (x.get("meta") or {}).get("err") is None and hx.vault_px(x, vaults) is not None
    first = h.tx_at(pool, desc=False)
    covers = []  # (lo, hi, res): every tx with lo < blockTime <= hi is in res

    def add(res, lte, asc):
        bts = [x["blockTime"] for x in res if x.get("blockTime") is not None]
        if len(res) < 5:
            lo, hi = float("-inf"), (float("inf") if asc else lte)
        elif asc:
            lo, hi = float("-inf"), max(bts) - 1
        else:
            lo, hi = min(bts), lte
        covers.append((lo, hi, res))
    add(first, None, True)
    opening = [x for x in first if good(x) and hx.vault_px(x, vaults)[1] > 0]
    if not opening:
        return {"status": "empty" if not first else "novault", "vsrc": src}
    px0, q0, k0 = hx.vault_px(opening[0], vaults)
    ref_q = max(q0, max(p.get("sol_at_decide") or 0, p.get("peak_sol") or 0) if vaults[2] == "SOL" else 0)
    ref_k = q0 * k0
    reads, t_dead_age = [[0, int(opening[0].get("blockTime") or t0), px0, round(q0, 6), True]], None

    def at(t):
        for lo, hi, res in covers:
            if lo < t <= hi:
                c = sorted((x for x in res if x.get("blockTime") is not None and x["blockTime"] <= t and good(x)),
                           key=lambda x: -x["blockTime"])
                if c:
                    return c[0]
        lte = t
        for page in range(1 + CURVE_PAGES):  # 12-16: the 5 newest txs can all be failed / vault-less (spam after
            res = h.tx_at(pool, lte=lte)    # a pull): page back instead of skipping the age
            add(res, lte, False)
            g = next((x for x in res if good(x)), None)
            if g is not None:
                return g
            bts = [x["blockTime"] for x in res if x.get("blockTime") is not None]
            say(f"    {pool[:10]} t {t} page {page}: {len(res)} txs, failed "
                f"{sum(1 for x in res if (x.get('meta') or {}).get('err') is not None)}, no vault balances "
                f"{sum(1 for x in res if (x.get('meta') or {}).get('err') is None and hx.vault_px(x, vaults) is None)}")
            if len(res) < 5 or not bts or min(bts) <= t0:
                return None
            lte = min(bts) - 1
        return None
    unread = []
    for age in ages_min:
        tx = at(t0 + age * 60)
        if tx is None:  # nothing readable even after paging: stop here (later ages = unread, no more credits)
            unread = [g for g in ages_min if g >= age]
            break
        px, qr, tk = hx.vault_px(tx, vaults)
        dead = px <= 0 or qr < hx.DEAD_FRAC * ref_q or qr * tk < hx.DEAD_K_FRAC * ref_k
        reads.append([age, int(tx.get("blockTime") or 0), 0.0 if dead else px, round(qr, 6), not dead])
        say(f"    {pool[:10]} age {age} min tx {tx.get('blockTime')} px {px:.6g} quote {qr:.6g} "
            f"(ref {ref_q:.6g}){'  DEAD' if dead else ''}")
        if dead:
            t_dead_age = age
            break
        ref_q, ref_k = max(ref_q, qr), max(ref_k, qr * tk)
    return {"status": "ok", "kind": vaults[2], "vsrc": src, "ref0": round(ref_q, 4), "reads": reads,
            "dead_age": t_dead_age, "unread": unread, "pages": CURVE_PAGES}


CURVE_PAGES = 4  # extra pages (5 txs, 10 credits each) when the newest txs at an age hold no readable reserves
SCORER_WATCH_S = 360  # the second-4 scorer watched every pool to minute 6 and stamped pulled_ts when the LP left


def curve_set(pools, d):
    """Pools to read: a fair sample of ALL pools (md5 order prefix) plus every pool survive-helius found alive at
    24 h (their price path is the payoff; there are too few in a random sample)."""
    import hashlib
    order = sorted(pools, key=lambda p: hashlib.md5(p["pool"].encode()).hexdigest())
    alive24 = {r["pool"] for r in read_jsonl(os.path.join(d, "surv_hel.jsonl")) if r.get("status") == "ok"
               and r.get("alive")}
    return order, alive24


def stage_survive_curve(a):
    """Read each sampled pool's reserves at 1 min .. 7 d after creation (curve_read) -> DIR/surv_curve.jsonl
    (resumes). --sample N pools in md5 order from ALL pools (default 2000), plus every 24 h survivor from
    surv_hel.jsonl (--no-survivors to skip). Most pools die within hours, so most stop after a few reads."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    hx = _hx()
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    order, alive24 = curve_set(pools, a.dir)
    path = os.path.join(a.dir, "surv_curve.jsonl")
    prev = {r["pool"] for r in read_jsonl(path) if r.get("status") in ("ok", "novault", "empty")}
    if a.redo_stale:  # 12-16: records read before paging existed whose later ages had no readable tx
        last = {r["pool"]: r for r in read_jsonl(path)}
        stale = {k for k, r in last.items() if curve_stale(r)}
        prev -= stale
        print(f"--redo-stale: {len(stale):,} records with unread ages (read again with paging; newest row wins)",
              flush=True)
    pick = order[:a.sample] + ([p for p in order[a.sample:] if p["pool"] in alive24] if not a.no_survivors else [])
    if a.debug:
        pre = [x for x in a.debug.split(",") if x]
        pick = [p for p in order if any(p["pool"].startswith(x) for x in pre)]
    todo = [p for p in pick if p["pool"] not in prev or a.debug]
    h, lock, t_start = hx.Hel(a.rps, a.max_credits), threading.Lock(), time.time()
    h.debug = bool(a.debug)
    print(f"all pools {len(pools):,}; random sample {min(a.sample, len(order)):,} + 24 h survivors outside it "
          f"{len(pick) - min(a.sample, len(order)):,} (surv_hel alive {len(alive24):,}); done "
          f"{len(pick) - len(todo):,}, to read {len(todo):,}; ~40-60 credits/pool (dead early = fewer)", flush=True)
    st = {"n": 0, "ok": 0, "dead": 0}

    def one(p):
        lines = []
        pa = (p.get("pulled_ts") or 0) - p["t0"]
        try:
            if p.get("pulled_ts") and pa <= SCORER_WATCH_S:
                # the scorer saw the LP pull inside its 6-minute watch: dead, no Helius call (12-16 Jerome: we
                # already have those stats)
                rec = {"status": "ok", "src": "scorer", "reads": [], "pull_s": round(max(pa, 0), 1),
                       "dead_age": next(g for g in CURVE_AGES_MIN if g * 60 >= pa)}
            else:
                ages = CURVE_AGES_MIN if p.get("status") != "done" else [g for g in CURVE_AGES_MIN if g >= 6]
                rec = curve_read(hx, h, p, ages_min=ages, log=lines.append if (a.debug or a.verbose) else None)
        except Exception as e:  # noqa: BLE001 (one bad pool must not stop the run; retried next run)
            rec = {"status": "error", "why": f"{type(e).__name__}: {e}"[:200]}
            lines.append(f"  ERROR {p['pool'][:10]} {rec['why']}")
        rec.update(pool=p["pool"], t0=int(p["t0"]))
        with lock:
            for ln in lines:
                print(ln, flush=True)
            if not a.debug:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
            st["n"] += 1
            st["ok"] += rec["status"] == "ok"
            st["dead"] += rec.get("dead_age") is not None
            if st["n"] % 200 == 0 or st["n"] == len(todo):
                if not a.debug:
                    os.fsync(fh.fileno())
                print(f"  {st['n']}/{len(todo)} {time.strftime('%H:%M:%S')}  read ok {st['ok']}  dead within 7 d "
                      f"{st['dead']}  credits {h.credits:,}", flush=True)
    with open(path if not a.debug else os.devnull, "a") as fh:
        with ThreadPoolExecutor(a.workers) as ex:
            list(ex.map(one, todo))
    print(f"survive-curve done: {st['ok']} read ok of {st['n']}; credits {h.credits:,} in "
          f"{time.time()-t_start:.0f} s. Next: python hmsurv.py curve-report --dir {a.dir}", flush=True)


def curve_stale(r):
    """A read-ok, never-dead record whose reads stop before 7 d (later ages had no readable tx; carried forward),
    or one that already lists unread ages. Scorer-pull records and dead ones are never stale."""
    if r.get("status") != "ok" or r.get("src") == "scorer" or r.get("dead_age") is not None:
        return False
    if "unread" in r:
        return bool(r["unread"])
    return not r.get("reads") or r["reads"][-1][0] < CURVE_AGES_MIN[-1]


def apply_unseen(recs, chain, shd):
    """12-16 Jerome didn't trust the curve: 66 of 71 'alive at 24 h' had no readable tx at the later ages. Unseen
    = dead from the first unread age after the last good read, unless confirmed alive: chain state alive now (vault
    still holds >= 1 SOL), or survive-helius read it alive at 24 h (then only ages after 24 h can die). Mutates
    recs (dead_age, unseen_dead). Returns the number of pools moved."""
    n = 0
    for r in recs:
        if not curve_stale(r):
            continue
        c, s_ = chain.get(r["pool"]), shd.get(r["pool"])
        if c and c.get("state") == "alive":
            continue
        last = r["reads"][-1][0] if r.get("reads") else 0
        floor = 1440 if (s_ and s_.get("status") == "ok" and s_.get("alive")) else 0
        cand = [g for g in (r.get("unread") or CURVE_AGES_MIN) if g > max(last, floor)]
        if cand:
            r["dead_age"], r["unseen_dead"] = cand[0], True
            n += 1
    return n


def _fmt_age(m):
    return f"{m} min" if m < 60 else (f"{m/60:g} h" if m < 1440 else f"{m/1440:g} d")


def stage_curve_report(a):
    """Offline report on surv_curve.jsonl. Survival S(age) from the random sample only (md5-order prefix of all
    pools, fully read); P(alive at 24 h | alive at age) = S(24 h) / S(age) (a pull is final, so alive at 24 h means
    alive at every earlier age). Payoff of 'buy every pool alive at age X': pools that die before the exit = -100%,
    survivors pay px_exit / px_X (quote terms, i.e. SOL for SOL pools), fee --fee on the round trip; the survivor
    side uses every read 24 h survivor (random sample + surv_hel stratum), weighted by the random sample's
    S(exit)/S(X). Also: when pulls happen (first dead read by age bucket) and the same table per time half."""
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    order, alive24 = curve_set(pools, a.dir)
    recs = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "surv_curve.jsonl"))
            if r.get("status") in ("ok", "novault", "empty")}
    rand = []
    for p in order:
        if p["pool"] not in recs:
            break
        rand.append(recs[p["pool"]])
    ok_r = [r for r in rand if r["status"] == "ok"]
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    shd = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "surv_hel.jsonl"))}
    n_stale = sum(1 for r in ok_r if curve_stale(r))
    if a.unseen == "dead":
        n_moved = apply_unseen(ok_r, chain, shd)
        print(f"unseen ages: {n_stale} random-sample pools have ages with no readable tx; {n_moved} of them are not "
              f"confirmed alive (chain alive now / survive-helius alive at 24 h) and count DEAD from the first unread "
              f"age (--unseen alive = old carry-forward)")
    else:
        print(f"unseen ages: {n_stale} random-sample pools have ages with no readable tx, carried forward as alive "
              f"(--unseen alive)")
    st = {}
    for r in rand:
        st[r["status"]] = st.get(r["status"], 0) + 1
    print(f"random sample (md5-order prefix of {len(order):,} pools, fully read): {len(rand):,}  {st}")
    if not ok_r:
        print("nothing read yet")
        return
    ages = [0] + list(CURVE_AGES_MIN)

    def alive_at(r, age):  # alive through `age`: no dead read at or before it
        return r.get("dead_age") is None or r["dead_age"] > age

    def px_at(r, age):  # price at the newest read at or before age (reads stop at the first dead one)
        if not alive_at(r, age):
            return 0.0
        xs = [x for x in r["reads"] if x[0] <= age]
        return xs[-1][2] if xs else None

    def table(rows, label):
        n = len(rows)
        S = {g: sum(alive_at(r, g) for r in rows) / n for g in ages}
        print(f"\n{label}: n {n}")
        print(f"  {'age':>7} {'alive':>7} {'share':>7} {'P(24h|X)':>9} {'P(7d|X)':>8}")
        for g in ages:
            if g > 1440 and g != 10080:
                continue
            s = S[g]
            print(f"  {_fmt_age(g):>7} {round(s*n):>7} {s*100:>6.2f}% {(S[1440]/s*100 if s else 0):>8.2f}% "
                  f"{(S[10080]/s*100 if s else 0):>7.2f}%")
        return S

    done = [p for p in pools if p.get("status") == "done"]
    if done:
        print(f"\nFIRST 6 MINUTES from the scorer's pull times (every pool it watched to minute 6: {len(done):,} of "
              f"{len(pools):,}; free; pulls it missed, e.g. drains by selling, are not in here)")
        for sec in (30, 60, 90, 120, 180, 240, 300, 360):
            k = sum(1 for p in done if p.get("pulled_ts") and p["pulled_ts"] - p["t0"] <= sec)
            print(f"  pulled by {sec:>3} s: {k:>7,}  {k/len(done)*100:5.1f}%")
        a180 = [p for p in done if not (p.get("pulled_ts") and p["pulled_ts"] - p["t0"] <= 180)]
        k = sum(1 for p in a180 if p.get("pulled_ts") and p["pulled_ts"] - p["t0"] <= 360)
        print(f"  of pools still in at 180 s ({len(a180):,}), pulled by 360 s: {k/max(len(a180),1)*100:.1f}% "
              f"(the 12-05 retail study's '12% pulled within 6 min' was pulls after a 180 s entry, a different count)")
    S = table(ok_r, "SURVIVAL (random sample, read ok)")
    sh = [r for r in shd.values() if r.get("status") == "ok"]
    if sh and chain:
        n_cs = len(survivors(pools, chain, 24))
        s24 = sum(bool(r.get("alive")) for r in sh) / len(sh) * n_cs / max(len(pools), 1)
        print(f"  cross-check: survive-helius ({len(sh):,} read of {n_cs:,} chain-stage survivors) puts alive at "
              f"24 h at {s24*100:.2f}% of all {len(pools):,} pools vs {S[1440]*100:.2f}% in this sample")
    buckets = [(0, 3), (3, 6), (6, 15), (15, 30), (30, 60), (60, 120), (120, 240), (240, 720), (720, 1440),
               (1440, 10080)]
    dead = [r["dead_age"] for r in ok_r if r.get("dead_age") is not None]
    print(f"\nWHEN PULLS HAPPEN (first dead read, an upper bound; {len(dead)} of {len(ok_r)} dead within 7 d)")
    for lo, hi in buckets:
        k = sum(lo < d_ <= hi for d_ in dead)
        print(f"  {_fmt_age(lo):>7} - {_fmt_age(hi):<7} {k:>6}  {k/max(len(dead),1)*100:5.1f}% of pulls  "
              f"cum {sum(d_ <= hi for d_ in dead)/len(ok_r)*100:5.1f}% of pools")
    t_mid = q([r["t0"] for r in ok_r], 0.5)
    for half, rows in (("first half", [r for r in ok_r if r["t0"] < t_mid]),
                       ("second half", [r for r in ok_r if r["t0"] >= t_mid])):
        if rows:
            table(rows, f"SURVIVAL {half} (by creation time)")

    def read_at(r, age):  # newest read at or before age (alive reads only; None if dead by then)
        if not alive_at(r, age):
            return None
        xs = [x for x in r["reads"] if x[0] <= age]
        return xs[-1] if xs else None

    # WHO IS ALIVE AT 24 H in the random sample: liquidity left, trading, and how the other checks saw them
    a24 = [r for r in ok_r if alive_at(r, 1440)]
    if a24:
        qs = [(read_at(r, 1440) or [0, 0, 0, 0])[3] for r in a24 if r.get("kind") == "SOL"]
        quiet = sum(1 for r in a24 if (read_at(r, 360) or [0, -1])[1] == (read_at(r, 1440) or [0, -2])[1])
        quiet7 = sum(1 for r in a24 if alive_at(r, 10080) and
                     (read_at(r, 1440) or [0, -1])[1] == (read_at(r, 10080) or [0, -2])[1])
        cs = {}
        for r in a24:
            c = chain.get(r["pool"])
            k = ("chain: " + (c["state"] if c else "no record") +
                 (" (counted as a 24 h survivor)" if c and c.get("pool") and survivors([{"pool": r["pool"],
                  "t0": r["t0"]}], chain, 24) else ""))
            s_ = shd.get(r["pool"])
            k += "; survive-helius: " + ("not checked" if not s_ else ("alive" if s_.get("alive") else s_["status"]
                                         if s_["status"] != "ok" else "dead"))
            cs[k] = cs.get(k, 0) + 1
        print(f"\nWHO IS ALIVE AT 24 H (random sample: {len(a24)} pools)")
        if qs:
            print(f"  quote left at 24 h (SOL pools, n {len(qs)}): median {q(qs, .5):.3g} SOL, p25 {q(qs, .25):.3g}, "
                  f"p75 {q(qs, .75):.3g}; under 1 SOL {sum(x < 1 for x in qs)}, under 5 SOL {sum(x < 5 for x in qs)}")
        stale = sum(1 for r in a24 if (read_at(r, 1440) or [1440])[0] < 1440)
        print(f"  newest read before 24 h (no readable tx found at the later ages, so 'alive' = not seen dead): "
              f"{stale} of {len(a24)}")
        print(f"  counted dead from an unread age (--unseen dead): {sum(1 for r in ok_r if r.get('unseen_dead'))} "
              f"random-sample pools")
        print(f"  no trade between 6 h and 24 h (same last tx): {quiet} of {len(a24)}; no trade 24 h -> 7 d: {quiet7} "
              f"of {sum(alive_at(r, 10080) for r in a24)} alive at 7 d")
        for k, v in sorted(cs.items(), key=lambda kv: -kv[1]):
            print(f"  {v:>5}  {k}")

    # BUY EVERY POOL ALIVE AT X, random sample only (no reweighting, pulls after entry incl. after 24 h = -100%)
    sizes = [float(x) for x in a.sizes.split(",") if x]
    mins = [float(x) for x in a.min_sol.split(",") if x]
    entries = [60, 120, 180, 240, 360, 480, 720, 1080, 1440]

    def basket(rows, g, ex, mn):
        out = []
        for r in rows:
            e = read_at(r, g)
            if e is None or (mn and (r.get("kind") != "SOL" or e[3] < mn)):
                continue
            if not e[2]:
                continue
            x = read_at(r, ex)
            if x is None:  # pulled between entry and exit
                out.append((0.0, [-1.0] * len(sizes), False))
                continue
            mult = x[2] / e[2]
            sized = []
            for S in sizes:
                if r.get("kind") != "SOL" or not e[3] or not x[3]:
                    sized.append(None)
                    continue
                t_e, t_x = e[3] / e[2], x[3] / x[2]
                n_tok = t_e * S / (e[3] + S) * (1 - a.fee / 2)
                got = x[3] * n_tok / (t_x + n_tok) * (1 - a.fee / 2)
                sized.append(got / S - 1)
            out.append((mult, sized, x[1] == e[1]))
        return out

    def line(lbl, res):
        if not res:
            return
        ms = sorted(m for m, _, _ in res)
        net = [m * (1 - a.fee) - 1 for m in ms]
        ex3 = net[:-3] if len(net) > 3 else net
        pulled = sum(1 for m in ms if m == 0)
        sz = []
        for j in range(len(sizes)):
            v = [s[j] for _, s, _ in res if s[j] is not None]
            sz.append(f"{sum(v)/len(v)*100:+7.1f}%" if v else "      -")
        print(f"  {lbl:>7} {len(res):>5} {pulled/len(res)*100:6.1f}% {sum(1 for _, _, qt in res if qt)/len(res)*100:6.1f}% "
              f"{q(ms, .5):7.2f} {sum(m > 1 + a.fee for m in ms)/len(ms)*100:6.1f}% {sum(net)/len(net)*100:+8.1f}% "
              f"{sum(ex3)/len(ex3)*100:+8.1f}% {max(ms):8.2f}  " + " ".join(sz))

    hdr = (f"  {'entry':>7} {'n':>5} {'pulled':>7} {'no trd':>7} {'med x':>7} {'win':>7} {'mean':>9} {'ex-top3':>9} "
           f"{'best x':>8}  " + " ".join(f"{('@' + format(S, 'g') + ' SOL'):>8}" for S in sizes))
    print(f"\nBUY EVERY POOL ALIVE AT AGE X, RANDOM SAMPLE ONLY (no reweighting; pulled before the exit, also after "
          f"24 h, = -100%; fee {a.fee*100:g}% round trip; 'no trd' = no trade between entry and exit, i.e. the price "
          f"never moved; '@ S SOL' = mean return buying S SOL into the pool's real reserves and selling into the exit "
          f"reserves, SOL pools only)")
    for mn in mins:
        for ex, exl in ((1440, "24 h"), (4320, "3 d"), (10080, "7 d")):
            print(f"\n  exit at {exl}, entry quote >= {mn:g} SOL" if mn else f"\n  exit at {exl}, any liquidity")
            print(hdr)
            for g in entries:
                if g <= ex:
                    line(_fmt_age(g), basket(ok_r, g, ex, mn))
    for half, rows in (("first half", [r for r in ok_r if r["t0"] < t_mid]),
                       ("second half", [r for r in ok_r if r["t0"] >= t_mid])):
        for mn in mins:
            print(f"\n  {half}: exit at 7 d, " + (f"entry quote >= {mn:g} SOL" if mn else "any liquidity"))
            print(hdr)
            for g in entries:
                line(_fmt_age(g), basket(rows, g, 10080, mn))
    if not a.weighted:
        print("\n  Untouched pools: our own buy is outside money an operator can react to (CLAUDE.md), so these are "
              "hypotheses only. --weighted adds the old reweighted table (survivor stratum, see HISTORY 12-16).")
        return
    surv = [r for r in recs.values() if r["status"] == "ok" and alive_at(r, 1440)]
    print(f"\nBUY EVERY POOL ALIVE AT AGE X (24 h survivors read: {len(surv)}; random-sample S used as weights; "
          f"fee {a.fee*100:g}% round trip; quote terms)")
    for ex, exl in ((1440, "exit at 24 h"), (4320, "exit at 3 d"), (10080, "exit at 7 d")):
        print(f"\n  {exl}")
        print(f"  {'entry':>7} {'P(alive 24h)':>13} {'surv med x':>11} {'surv mean x':>12} {'basket mean':>12} "
              f"{'n surv':>7}")
        for g in ages:
            if g == 0 or g > 1440 or not S[g]:
                continue
            ms = []
            for r in surv:
                pe, px = px_at(r, g), px_at(r, ex)
                if pe and px is not None:
                    ms.append(px / pe)
            if not ms:
                continue
            pr = S[1440] / S[g]
            mean_x = sum(ms) / len(ms)
            basket = (pr * mean_x) * (1 - a.fee) - 1
            print(f"  {_fmt_age(g):>7} {pr*100:>12.2f}% {q(ms, 0.5):>11.2f} {mean_x:>12.2f} {basket*100:>11.1f}% "
                  f"{len(ms):>7}")
    print("\n  'surv x' = exit price / entry price of the 24 h survivors (0 if pulled between 24 h and the exit); "
          "basket = P(alive 24 h | alive X) x surv mean x after fee - 1. Untouched pools, no impact: hypotheses only.")


HEL_PER_POOL = 240  # observed 12-16 (hel.log: ~238 credits per pool on the daily path)


def stage_outcome_helius(a):
    """Same daily path as `outcome` from Helius (main key HELIUS_API_KEY, getTransactionsForAddress 10 credits/call,
    --max-credits hard stop) -> DIR/outcomes_hel.jsonl; resumes on it. Pools GeckoTerminal already fetched ok keep
    their GT candles (--redo-gt refetches them); the report prefers Helius where both exist."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    hx = _hx()
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    print(f"reserve check (surv_hel.jsonl) moved {apply_surv(chain, a.dir)} pools to dead", flush=True)
    only, line = verified(a.dir, a.all_survivors)
    print(line, flush=True)
    want = survivors(pools, chain, a.min_age_h, only)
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
          f"workers {a.workers}, credit cap {a.max_credits:,}; est ~{len(todo) * HEL_PER_POOL:,} credits at "
          f"~{HEL_PER_POOL}/pool", flush=True)
    if len(todo) * HEL_PER_POOL > a.max_credits and not (a.debug or a.probe):
        print(f"  WARNING: estimate is over the cap: the run stops at {a.max_credits:,} credits (rerun resumes)",
              flush=True)
    sol = hx.sol_usd_daily()
    print(f"SOL/USD days {len(sol)}", flush=True)
    h, now, lock, t0 = hx.Hel(a.rps, a.max_credits), time.time(), threading.Lock(), time.time()
    h.debug = bool(a.debug)
    stats = {"n": 0, "ok": 0}
    with open(path if not a.debug else os.devnull, "a") as fh:
        def one(p):
            lines = []
            try:
                rec = hel_daily(hx, h, p, now, sol, log=lines.append if a.debug else None)
            except Exception as e:  # noqa: BLE001 (one bad pool must not stop the run; retried next run)
                rec = {"status": "error", "c": [], "why": f"{type(e).__name__}: {e}"[:300]}
                print(f"  ERROR {p['pool'][:10]} {rec['why']}", file=sys.stderr, flush=True)
            rec.update(pool=p["pool"], t=int(now), src="helius")
            with lock:
                for ln in lines:  # one pool's trace printed together (workers interleaved it before)
                    print(ln, flush=True)
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
                stats["n"] += 1
                stats["ok"] += rec["status"] == "ok"
                n = stats["n"]
                if a.debug or a.probe:
                    cs = rec["c"]
                    print(f"  {p['pool'][:10]} {rec['status']} {len(cs)} closes, opening quote {rec.get('q0')}, "
                          f"vaults {rec.get('vsrc')}, dead {rec.get('t_dead')}: "
                          f"{[round(x[4] / cs[0][4], 3) if cs and cs[0][4] else 0 for x in cs][:20]}", flush=True)
                if n % 50 == 0 or n == len(todo):
                    if not a.debug:  # debug writes to /dev/null: fsync there raises EINVAL (12-16)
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
    hel_recs = [r for r in read_jsonl(os.path.join(a.dir, "outcomes_hel.jsonl")) if r.get("status") == "ok" and r.get("c")]
    hel = {r["pool"]: r["c"] for r in hel_recs}
    n_surv = apply_surv(chain, a.dir)
    only, vline = verified(a.dir, a.all_survivors)
    n_unver = 0
    if only is not None:  # 12-16: the survival line read 1 day 11.61% (6,288) = 219 read alive + ~6,070 pools the
        for p in pools:   # reserve check never read; those keep only their chain (last-signature) date otherwise
            cr = chain.get(p["pool"])
            if cr is None or p["pool"] in only:
                continue
            cut = p["t0"] + DAY - 1
            if cr["state"] == "alive" or (cr.get("death_ts") and cr["death_ts"] > cut):
                cr.update(state=cr["state"] if cr["state"] != "alive" else "unverified", death_ts=cut,
                          death_src="unverified")
                n_unver += 1
    n_hdead = 0
    for r in hel_recs:  # Helius dates a pull from the vaults; the chain stage's death_ts is the last signature
        td, cr = r.get("t_dead"), chain.get(r["pool"])
        if td and cr and (cr["state"] == "alive" or not cr.get("death_ts") or td < cr["death_ts"]):
            cr.update(state=cr["state"] if cr["state"] != "alive" else "drained", death_ts=td, death_src="helius")
            n_hdead += 1
    src_line = (f"daily closes: Helius {len(hel)} pools, GeckoTerminal {len(set(outc) - set(hel))} (of {n_gt} GT); "
                f"death time moved earlier by Helius on {n_hdead} pools, by the 24 h reserve check on {n_surv}, "
                f"and {n_unver} chain survivors the reserve check never read alive count dead before 24 h")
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

    if a.dump:
        pre = [x for x in a.dump.split(",") if x]
        hrec = {r["pool"]: r for r in hel_recs}
        shd = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "surv_hel.jsonl"))}
        by_mint = {}
        for p in pools:
            by_mint.setdefault(p.get("token_mint"), []).append(p["pool"])
        for p in pools:
            if not any(p["pool"].startswith(x) for x in pre):
                continue
            cr, c = chain[p["pool"]], outc.get(p["pool"]) or []
            pr(f"\nDUMP {p['pool']}  mint {p.get('token_mint')}  created "
               f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(p['t0']))} UTC  sol_at_decide {p.get('sol_at_decide')}")
            pr(f"  closes from {'Helius' if p['pool'] in hel else 'GeckoTerminal'}; chain {cr.get('state')} death "
               f"{cr.get('death_ts')} ({cr.get('death_src', 'chain')}); survive-helius {shd.get(p['pool'])}")
            if p["pool"] in hrec:
                pr("  helius record: " + json.dumps({k: v for k, v in hrec[p["pool"]].items() if k != "c"}))
            sib = [x for x in by_mint.get(p.get("token_mint"), []) if x != p["pool"]]
            pr(f"  other pools with this mint: {len(sib)} {sib[:5]}")
            d1 = (int(p["t0"]) // DAY + 1) * DAY
            e = next((x[4] for x in c if x[0] == d1), None)
            pr(f"  {'day':>10} {'close':>12} {'x day-1':>9} {'volume':>12}   (pool: https://solscan.io/account/{p['pool']})")
            for x in c:
                pr(f"  {time.strftime('%Y-%m-%d', time.gmtime(x[0])):>10} {x[4]:12.4g} "
                   f"{(x[4] / e if e else float('nan')):9.2f} {x[5] if len(x) > 5 else '':>12}")
        return

    # survival curve
    pr("")
    pr("SURVIVAL (share of pools with liquidity still in at each age; dead = withdrawn / drained / closed; ages "
       "under 1 day use the chain stage's last-signature death dates, an upper bound: curve-report has the "
       "measured early curve)")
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
    s1 = survivors(pools, chain, 24, only)
    pr(vline)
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
        for p in survivors(pools, chain, ent_d * 24, only):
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
        pr("  top runners: " + "; ".join(f"{p['pool'][:8]} {r[2]:.0f}x ({'hel' if p['pool'] in hel else 'gt'}, mint "
                                         f"{(p.get('token_mint') or '?')[:6]})" for p, r in top))
        mints = {}
        for p_, _ in rows:
            mints[p_.get("token_mint")] = mints.get(p_.get("token_mint"), 0) + 1
        dup = sum(v - 1 for k, v in mints.items() if k and v > 1)
        if dup:
            pr(f"  WARNING: {dup} rows share a token mint with another row (one coin counted more than once)")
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



# ---------------------------------------------------------------- LP burn (12-16, Jerome: BROK's LP is 100% burned)

def burn_frac(lp_supply, mint_supply):
    """Pump AMM keeps its own lp_supply in the pool account; a withdrawal burns LP through the program and lowers
    both, an SPL burn by a holder lowers only the mint's supply. So burned share = 1 - mint supply / pool lp_supply
    (None when the pool is fully withdrawn or unreadable)."""
    if not lp_supply or mint_supply is None:
        return None
    return max(0.0, min(1.0, 1.0 - mint_supply / lp_supply))


def lp_read(rpc, batch):
    """[(pool, lp_mint_from_export)] -> {pool: rec}: pool account (lp_mint, lp_supply) + LP mint supply, 2 calls."""
    accs = (rpc("getMultipleAccounts", [[p for p, _ in batch], {"encoding": "base64"}]) or {}).get("value", [])
    out, mints = {}, []
    for (pool, m0), v in zip(batch, accs):
        pp = parse_pool(base64.b64decode(v["data"][0])) if v and v.get("owner") == PUMPSWAP else None
        if pp is None:
            out[pool] = {"pool": pool, "state": "closed"}
            continue
        out[pool] = {"pool": pool, "lp_mint": pp["lp_mint"], "lp_supply": pp["lp_supply"]}
        mints.append(pp["lp_mint"])
    if mints:
        mv = (rpc("getMultipleAccounts", [mints, {"encoding": "jsonParsed"}]) or {}).get("value", [])
        sup = {}
        for m, v in zip(mints, mv):
            info = (((v or {}).get("data") or {}).get("parsed") or {}).get("info", {}) if v else {}
            if info.get("supply") is not None:
                sup[m] = int(info["supply"])
        for r in out.values():
            if r.get("lp_mint"):
                r["mint_supply"] = sup.get(r["lp_mint"])
                r["burned"] = burn_frac(r["lp_supply"], r["mint_supply"])
    return out


def stage_lpburn(a):
    """LP burned share of every pool (2 calls per 100 pools: pool accounts + LP mints) -> DIR/lpburn.jsonl (append,
    resumes). --check POOL[,POOL] prints those pools only (e.g. BROK's pool, known 100% burned) and writes nothing."""
    key = os.environ.get("HELIUS_KEY") or os.environ.get("HELIUS_API_KEY")
    if not key:
        raise SystemExit("set HELIUS_API_KEY (main key)")
    rpc = Rpc(key, a.rps, a.max_calls, 0)
    if a.check:
        for pool, r in lp_read(rpc, [(x, None) for x in a.check.split(",") if x]).items():
            print(json.dumps(r), flush=True)
        return
    pools = read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))
    path = os.path.join(a.dir, "lpburn.jsonl")
    done = {r["pool"] for r in read_jsonl(path)}
    todo = [p for p in pools if p["pool"] not in done]
    print(f"pools {len(pools)}, done {len(done)}, to read {len(todo)} (~{2 * ((len(todo) + 99) // 100)} calls)",
          flush=True)
    with open(path, "a") as fh:
        for i in range(0, len(todo), 100):
            got = lp_read(rpc, [(p["pool"], p.get("lp_mint")) for p in todo[i:i + 100]])
            for r in got.values():
                fh.write(json.dumps(r, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            if (i // 100) % 20 == 0:
                print(f"  {min(i + 100, len(todo))}/{len(todo)}  calls {rpc.n}", flush=True)
    print("lpburn done", flush=True)


def stage_lp_report(a):
    """Burned / locked LP vs the rest: survival and runs. Groups: burned >= 95%, burned 50-95%, locked (chain stage
    lp_prog >= 50%: LP held by a program account, alive pools only), rest. Survival = chain state now and the 24 h
    reserve check (surv_hel read ok); pulls = scorer pulled_ts inside its 6-minute watch; runs = survivor closes."""
    pools = {p["pool"]: p for p in read_jsonl(os.path.join(a.dir, "pools.jsonl.gz"))}
    chain = {r["pool"]: r for r in read_jsonl(os.path.join(a.dir, "chain.jsonl"))}
    lb = {}
    for r in read_jsonl(os.path.join(a.dir, "lpburn.jsonl")):
        lb[r["pool"]] = r
    shd = {}
    for r in read_jsonl(os.path.join(a.dir, "surv_hel.jsonl")):
        shd[r["pool"]] = r
    oc = {}
    for f in sorted(os.listdir(a.dir)):
        if f.startswith("outcomes") and f.endswith(".jsonl"):
            for r in read_jsonl(os.path.join(a.dir, f)):
                if r.get("c"):
                    oc[r["pool"]] = r
    bs = [r["burned"] for r in lb.values() if r.get("burned") is not None]
    print(f"LP read for {len(lb):,} of {len(pools):,} pools; burned share known for {len(bs):,} "
          f"(closed {sum(1 for r in lb.values() if r.get('state') == 'closed'):,}, fully withdrawn "
          f"{sum(1 for r in lb.values() if r.get('lp_supply') == 0):,})")
    if bs:
        cuts = (0.0, 0.001, 0.05, 0.5, 0.95, 0.999, 1.01)
        print("burned share distribution: " + ", ".join(
            f"[{lo:g},{hi:g}) {sum(1 for x in bs if lo <= x < hi):,}" for lo, hi in zip(cuts, cuts[1:])))

    def group(p):
        b = (lb.get(p) or {}).get("burned")
        if b is not None and b >= 0.95:
            return "burned >= 95%"
        if b is not None and b >= 0.5:
            return "burned 50-95%"
        if (chain.get(p) or {}).get("lp_prog", 0) >= 0.5:
            return "locked (program holds)"
        return "rest"
    groups = defaultdict(list)
    for p in pools:
        if p in lb:
            groups[group(p)].append(p)
    print(f"\n{'group':24s} {'pools':>7s} {'pulled<=6m':>10s} {'chain alive':>11s} {'24h read':>9s} "
          f"{'alive 24h':>9s} {'w/ closes':>9s} {'med x':>6s} {'>=10x':>6s}")
    for g in ("burned >= 95%", "burned 50-95%", "locked (program holds)", "rest"):
        ps = groups.get(g, [])
        k = len(ps)
        pul = sum(1 for p in ps if pools[p].get("pulled_ts") and pools[p]["pulled_ts"] - pools[p]["t0"] <= 360)
        ca = sum(1 for p in ps if (chain.get(p) or {}).get("state") == "alive")
        rd = [p for p in ps if (shd.get(p) or {}).get("status") == "ok"]
        al = sum(1 for p in rd if shd[p].get("alive"))
        xs = []
        for p in ps:
            r = oc.get(p)
            if not r:
                continue
            c = [x for x in r["c"] if x[0] >= pools[p]["t0"] + DAY]
            if len(c) >= 2 and float(c[0][4]) > 0:
                xs.append(max(float(x[4]) for x in c) / float(c[0][4]))
        f = lambda n, d: f"{100.0 * n / d:.1f}%" if d else "-"
        print(f"{g:24s} {k:7,d} {f(pul, k):>10s} {f(ca, k):>11s} {len(rd):9,d} {f(al, len(rd)):>9s} "
              f"{len(xs):9d} {(q(xs, .5) if xs else float('nan')):6.2f} {sum(1 for x in xs if x >= 10):6d}")
    top = sorted(groups.get("burned >= 95%", []), key=lambda p: -(pools[p].get("sol_at_decide") or 0))[:a.top]
    if top:
        print(f"\nburned >= 95% pools (top {a.top} by SOL at second 4): pool, SOL@4s, chain state, 24 h read, best x")
        for p in top:
            r, s_ = chain.get(p) or {}, shd.get(p) or {}
            print(f"  {p}  {pools[p].get('sol_at_decide') or 0:7.1f}  {r.get('state', '-'):9s} "
                  f"{('alive' if s_.get('alive') else 'dead') if s_.get('status') == 'ok' else '-':6s}")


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
    o.add_argument("--all-survivors", action="store_true")
    oh = sp.add_parser("outcome-helius")
    oh.add_argument("--dir", default="/tmp/hm")
    oh.add_argument("--min-age-h", type=float, default=24)
    oh.add_argument("--rps", type=float, default=8)
    oh.add_argument("--workers", type=int, default=8)
    oh.add_argument("--max-credits", type=int, default=100000)
    oh.add_argument("--all-survivors", action="store_true",
                    help="old set: every chain-stage survivor, incl. pools survive-helius never read alive")
    oh.add_argument("--redo-gt", action="store_true", help="refetch pools GT already has (default: keep GT)")
    oh.add_argument("--probe", type=int, default=0, help="first N pools only, closes printed")
    oh.add_argument("--debug", default="", help="comma-separated pool prefixes: verbose, nothing written")
    sv = sp.add_parser("survive-helius")
    sv.add_argument("--dir", default="/tmp/hm")
    sv.add_argument("--min-age-h", type=float, default=24)
    sv.add_argument("--rps", type=float, default=8)
    sv.add_argument("--workers", type=int, default=8)
    sv.add_argument("--max-credits", type=int, default=600000)
    sv.add_argument("--sample", type=int, default=0, help="first N pools in hash order (fair sample); 0 = all")
    sv.add_argument("--verbose", action="store_true", help="one line per pool")
    sv.add_argument("--debug", default="", help="comma-separated pool prefixes: verbose, nothing written")
    cv = sp.add_parser("survive-curve")
    cv.add_argument("--dir", default="/tmp/hm")
    cv.add_argument("--sample", type=int, default=2000, help="random pools (md5 order of ALL pools)")
    cv.add_argument("--no-survivors", action="store_true", help="skip the surv_hel 24 h survivor stratum")
    cv.add_argument("--rps", type=float, default=8)
    cv.add_argument("--workers", type=int, default=8)
    cv.add_argument("--max-credits", type=int, default=300000)
    cv.add_argument("--verbose", action="store_true")
    cv.add_argument("--redo-stale", action="store_true",
                    help="read again (with paging) records whose later ages had no readable tx")
    cv.add_argument("--debug", default="", help="comma-separated pool prefixes: verbose, nothing written")
    cr = sp.add_parser("curve-report")
    cr.add_argument("--dir", default="/tmp/hm")
    cr.add_argument("--fee", type=float, default=0.02)
    cr.add_argument("--sizes", default="0.1,0.5,2", help="SOL per buy for the impact columns")
    cr.add_argument("--min-sol", default="0,5,20", help="entry quote reserve floors (SOL) for the buy tables")
    cr.add_argument("--weighted", action="store_true", help="also print the old survivor-stratum reweighted table")
    cr.add_argument("--unseen", choices=("dead", "alive"), default="dead",
                    help="ages with no readable tx: dead unless confirmed alive (default) or carried forward")
    sc = sp.add_parser("survive-check")
    sc.add_argument("--dir", default="/tmp/hm")
    sc.add_argument("--gt-vol", type=float, default=1000)
    r = sp.add_parser("report")
    r.add_argument("--dir", default="/tmp/hm")
    r.add_argument("--fee", type=float, default=0.02)
    r.add_argument("--all-survivors", action="store_true")
    r.add_argument("--dump", default="", help="comma-separated pool prefixes: closes, source, mint siblings; "
                   "nothing else printed")
    lb = sp.add_parser("lpburn")
    lb.add_argument("--dir", default="/tmp/hm")
    lb.add_argument("--rps", type=float, default=8)
    lb.add_argument("--max-calls", type=int, default=3000)
    lb.add_argument("--check", default="", help="comma-separated pool addresses: print only, nothing written")
    lr = sp.add_parser("lp-report")
    lr.add_argument("--dir", default="/tmp/hm")
    lr.add_argument("--top", type=int, default=20)
    a = ap.parse_args(argv)
    {"lpburn": stage_lpburn, "lp-report": stage_lp_report, "export": stage_export, "chain": stage_chain, "outcome": stage_outcome,
     "outcome-helius": stage_outcome_helius, "survive-helius": stage_survive_helius,
     "survive-check": stage_survive_check, "survive-curve": stage_survive_curve,
     "curve-report": stage_curve_report,
     "report": stage_report}[a.cmd](a)


if __name__ == "__main__":
    main()
