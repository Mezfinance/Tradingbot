"""brokliq.py (12-15, Jerome): BROK liquidity history from launch to now, per pool, pullable vs locked.

Jerome assumed hand-made pools are almost always scams; BROK's main pool is a hand-made Pumpswap BROK/wBTC pool
that RugCheck shows 100% LP-locked. This reconstructs, from chain data only:
  * every BROK pool (DexScreener token-pairs + the RugCheck market list), its vaults and quote asset;
  * main Pumpswap pool: EVERY LP event (create / deposit / withdraw / burn / LP transfer e.g. into a locker),
    read from the LP mint's and LP token accounts' transactions (swaps never touch the LP mint), who did it,
    base/quote added or removed, LP supply, and the LP share each holder had after it;
  * hourly reserves of every pool (last tx of each hour, vault balances from the tx's postTokenBalances);
  * pullable vs locked: an LP holder whose owner is a plain wallet (system-owned) can pull; a holder whose owner
    is a program account (locker) or burned LP cannot. Concentrated pools (Meteora DLMM, Orca, Raydium CLMM)
    hold wallet-owned positions: counted as pullable (no lock read for those);
  * optional (--scan-max) liquidity add/remove events in the other pools from their tx logs.
USD: BTC / SOL hourly closes from Binance's public market-data API; BROK price from the main pool's reserves.

Steps (resumable, every page / tx saved to DIR as it lands, .tmp + os.replace):
  python3 brokliq.py run [--dir ~/brokliq] [--max-calls 40000] [--scan-max 20000]
  python3 brokliq.py report [--dir ~/brokliq]          (offline; reads the saved data)
Key: HELIUS_KEY / HELIUS_MAIN_KEY env, else the api-key in sandwich.RPC (box executor url = main key), else HELIUS_API_KEY.
Stdlib only. Read-only: no transactions are sent.
"""
import json, os, sys, time, urllib.parse, urllib.request
from collections import defaultdict

MINT = "2eqFvLZTCUNxNPSKVdcpjFPuudvP44fHSQVJHyVgETCH"
MAIN_POOL = "2hAZAsB63kGThF2BvhoMxoSUGWk8mvkdWudVXGNLLKQ4"
PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
RUGCHECK_MARKETS = ["2hAZAsB63kGThF2BvhoMxoSUGWk8mvkdWudVXGNLLKQ4", "APARbQkbrwWGKiihLvJeepgWddVAe9ZFjCt1deXwpZsE",
                    "6FS54LYhjAVmmAfJBLALxvZHhxNUpZe7uWsMczsd9Vec", "jBwbsxZ6CbMG585A57fCr1mNkFmWbhJcz9YvtKiq3Lq",
                    "8sBmRZdNf52ckKrMybKudi9AXa459HzcNSdsb7JhE1co", "8ppcZgZyf17v4iEnem3qRGRBjX6ifi7qezajDwvqg1oG"]
SYSTEM = "11111111111111111111111111111111"
STABLES = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
WSOL = "So11111111111111111111111111111111111111112"
LIQ_WORDS = ("addliquidity", "removeliquidity", "increaseliquidity", "decreaseliquidity", "openposition",
             "closeposition", "initializeposition", "deposit", "withdraw", "addliquiditybyrange",
             "removeliquiditybyrange", "removeallliquidity", "initializelbpair", "initializepool", "createpool")

CALLS = {"n": 0, "max": 40000}


# ---------- io ----------

def atomic_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def http_json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json",
                                                          "User-Agent": "brokliq/1"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def helius_key():
    for k in ("HELIUS_KEY", "HELIUS_MAIN_KEY"):
        if os.environ.get(k):
            return os.environ[k], k
    try:                                  # box executor url = the main key (same as brokbuy.py)
        import sandwich as S
        q = urllib.parse.parse_qs(urllib.parse.urlparse(str(getattr(S, "RPC", "") or "")).query)
        if q.get("api-key"):
            return q["api-key"][0], "sandwich.RPC"
    except Exception:
        pass
    if os.environ.get("HELIUS_API_KEY"):
        return os.environ["HELIUS_API_KEY"], "HELIUS_API_KEY"
    sys.exit("ABORT: no Helius key (set HELIUS_KEY, or run on the box with PYTHONPATH=/root/ls)")


class Rpc:
    def __init__(self, key, ddir):
        self.url = "https://mainnet.helius-rpc.com/?api-key=" + key
        self.ddir = ddir
        CALLS["n"] = read_json(os.path.join(ddir, "calls.json"), {"n": 0})["n"]

    def __call__(self, method, params):
        if CALLS["n"] >= CALLS["max"]:
            raise SystemExit("STOP: --max-calls %d reached (rerun with a higher cap to resume)" % CALLS["max"])
        wait = 1.0
        for attempt in range(8):
            try:
                r = http_json(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                CALLS["n"] += 1
                if CALLS["n"] % 50 == 0:
                    atomic_json(os.path.join(self.ddir, "calls.json"), {"n": CALLS["n"]})
                if "error" in r:
                    if r["error"].get("code") in (-32429, 429, -32005) or "rate" in str(r["error"]).lower():
                        raise IOError(str(r["error"]))
                    raise RuntimeError("%s: %s" % (method, r["error"]))
                return r.get("result")
            except (IOError, OSError) as e:
                print("  rpc retry %s (%s)" % (method, str(e)[:80]), flush=True)
                time.sleep(wait)
                wait = min(wait * 2, 30)
        raise RuntimeError("rpc failed: %s" % method)


# ---------- pools ----------

def b58(b):
    n = int.from_bytes(b, "big")
    alpha = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    out = ""
    while n > 0:
        n, r = divmod(n, 58)
        out = alpha[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def parse_pumpswap(raw):
    k = lambda o: b58(raw[o:o + 32])
    return {"base_mint": k(43), "quote_mint": k(75), "lp_mint": k(107), "base_vault": k(139),
            "quote_vault": k(171), "lp_supply": int.from_bytes(raw[203:211], "little"), "creator": k(11)}


def find_pools(rpc, ddir):
    path = os.path.join(ddir, "pools.json")
    pools = read_json(path)
    if pools:
        return pools
    ds = []
    try:
        ds = http_json("https://api.dexscreener.com/token-pairs/v1/solana/" + MINT)
    except Exception as e:
        print("dexscreener failed (%s); using the RugCheck market list only" % e, flush=True)
    meta = {p["pairAddress"]: p for p in ds or []}
    addrs = list(dict.fromkeys(RUGCHECK_MARKETS + list(meta)))
    pools = []
    for a in addrs:
        acc = rpc("getAccountInfo", [a, {"encoding": "base64"}])
        if not acc or not acc.get("value"):
            print("pool %s: no account (closed?)" % a, flush=True)
            continue
        v = acc["value"]
        raw = __import__("base64").b64decode(v["data"][0])
        m = meta.get(a, {})
        p = {"addr": a, "program": v["owner"], "dex": m.get("dexId", "?"), "labels": m.get("labels", []),
             "ds_liq_usd": (m.get("liquidity") or {}).get("usd"), "created_ms": m.get("pairCreatedAt")}
        if v["owner"] == PUMPSWAP and len(raw) >= 243:
            p.update(parse_pumpswap(raw))
            p["dex"] = "pumpswap"
            if p["base_mint"] != MINT:
                p["base_mint"], p["quote_mint"] = p["quote_mint"], p["base_mint"]
                p["base_vault"], p["quote_vault"] = p["quote_vault"], p["base_vault"]
        else:
            other = (m.get("quoteToken") or {}).get("address") if (m.get("baseToken") or {}).get("address") == MINT \
                else (m.get("baseToken") or {}).get("address")
            vaults = {}
            r = rpc("getTokenAccountsByOwner", [a, {"programId": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"},
                                                {"encoding": "jsonParsed"}])
            r2 = rpc("getTokenAccountsByOwner", [a, {"programId": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"},
                                                 {"encoding": "jsonParsed"}])
            for t in (r or {}).get("value", []) + (r2 or {}).get("value", []):
                info = t["account"]["data"]["parsed"]["info"]
                vaults.setdefault(info["mint"], []).append((float(info["tokenAmount"]["uiAmount"] or 0), t["pubkey"]))
            if MINT in vaults:
                p["base_mint"], p["base_vault"] = MINT, max(vaults[MINT])[1]
            if not other:
                other = max((m2 for m2 in vaults if m2 != MINT), key=lambda m2: max(vaults[m2])[0], default=None)
            if other and other in vaults:
                p["quote_mint"], p["quote_vault"] = other, max(vaults[other])[1]
            if not p.get("base_vault") or not p.get("quote_vault"):
                p["note"] = "vaults not owned by the pool address (authority PDA); reserves not tracked"
        sym = (m.get("quoteToken") or {}).get("symbol") if (m.get("baseToken") or {}).get("address") == MINT \
            else (m.get("baseToken") or {}).get("symbol")
        p["quote_symbol"] = sym or "?"
        pools.append(p)
        print("pool %s %-10s quote %-6s ds_liq $%s %s" % (a, p["dex"], p["quote_symbol"], p["ds_liq_usd"],
                                                         p.get("note", "")), flush=True)
    atomic_json(path, pools)
    return pools


# ---------- signatures ----------

def page_sigs(rpc, ddir, addr, max_pages=100000):
    """All signatures of addr, newest first, appended page by page to sigs_<addr>.jsonl (resumable)."""
    spath = os.path.join(ddir, "sigs_%s.jsonl" % addr)
    stpath = os.path.join(ddir, "sigs_%s.state" % addr)
    st = read_json(stpath, {"before": None, "done": False, "n": 0})
    pages = 0
    while not st["done"] and pages < max_pages:
        opt = {"limit": 1000}
        if st["before"]:
            opt["before"] = st["before"]
        res = rpc("getSignaturesForAddress", [addr, opt]) or []
        with open(spath, "a") as fh:
            for s in res:
                fh.write(json.dumps({"sig": s["signature"], "t": s.get("blockTime"), "slot": s.get("slot"),
                                     "err": s.get("err") is not None}) + "\n")
        st["n"] += len(res)
        if res:
            st["before"] = res[-1]["signature"]
        if len(res) < 1000:
            st["done"] = True
        atomic_json(stpath, st)
        pages += 1
        if pages % 20 == 0:
            print("  %s: %d sigs so far (oldest %s)" % (addr[:8], st["n"], fmt_t(res[-1].get("blockTime")) if res
                                                        else "-"), flush=True)
    return load_sigs(ddir, addr), st["done"]


def load_sigs(ddir, addr):
    out, seen = [], set()
    try:
        with open(os.path.join(ddir, "sigs_%s.jsonl" % addr)) as fh:
            for line in fh:
                try:
                    s = json.loads(line)
                except ValueError:
                    continue                     # torn last line after a crash
                if s["sig"] not in seen:
                    seen.add(s["sig"])
                    out.append(s)
    except OSError:
        pass
    return out


def get_tx(rpc, ddir, sig):
    path = os.path.join(ddir, "tx", sig + ".json")
    tx = read_json(path)
    if tx is not None:
        return tx
    tx = rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
    if tx is None:
        return None
    atomic_json(path, tx)
    return tx


# ---------- tx parsing ----------

def keys_of(tx):
    return [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]


def balances(tx, which):
    """{account pubkey: (mint, owner, ui amount)} from pre/postTokenBalances."""
    ks = keys_of(tx)
    out = {}
    for b in (tx.get("meta") or {}).get(which) or []:
        amt = b["uiTokenAmount"].get("uiAmount")
        out[ks[b["accountIndex"]]] = (b["mint"], b.get("owner"), float(amt or 0))
    return out


def signer(tx):
    k = tx["transaction"]["message"]["accountKeys"][0]
    return k["pubkey"] if isinstance(k, dict) else k


def programs(tx):
    m = tx["transaction"]["message"]
    ps = [i.get("programId") for i in m.get("instructions", [])]
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        ps += [i.get("programId") for i in inner.get("instructions", [])]
    return sorted(set(p for p in ps if p))


def instr_names(tx):
    out = []
    for line in (tx.get("meta") or {}).get("logMessages") or []:
        if "Instruction: " in line:
            out.append(line.split("Instruction: ", 1)[1].strip())
    return out


def vault_amounts(tx, p):
    post = balances(tx, "postTokenBalances")
    b = post.get(p.get("base_vault"))
    q = post.get(p.get("quote_vault"))
    return (b[2] if b else None), (q[2] if q else None)


def lp_event(tx, p):
    """One LP event of the main pool: per-owner LP deltas, supply change, vault deltas, kind."""
    pre, post = balances(tx, "preTokenBalances"), balances(tx, "postTokenBalances")
    lp = p["lp_mint"]
    d_owner = defaultdict(float)
    accts = set(a for a, v in list(pre.items()) + list(post.items()) if v[0] == lp)
    for a in accts:
        o = (post.get(a) or pre.get(a))[1]
        d_owner[o] += (post.get(a, (lp, o, 0.0))[2]) - (pre.get(a, (lp, o, 0.0))[2])
    d_supply = sum(d_owner.values())
    db = (post.get(p["base_vault"], (0, 0, 0))[2] - pre.get(p["base_vault"], (0, 0, 0))[2]) \
        if p["base_vault"] in post or p["base_vault"] in pre else 0.0
    dq = (post.get(p["quote_vault"], (0, 0, 0))[2] - pre.get(p["quote_vault"], (0, 0, 0))[2]) \
        if p["quote_vault"] in post or p["quote_vault"] in pre else 0.0
    names = [n.lower() for n in instr_names(tx)]
    if any("create_pool" in n or "createpool" in n for n in names):
        kind = "create"
    elif d_supply > 1e-9 and db > 0:
        kind = "deposit"
    elif d_supply < -1e-9 and db < 0:
        kind = "withdraw"
    elif d_supply < -1e-9:
        kind = "burn"
    elif any(abs(v) > 1e-9 for v in d_owner.values()):
        kind = "lp_transfer"
    else:
        kind = "other"
    return {"t": tx.get("blockTime"), "sig": tx["transaction"]["signatures"][0], "kind": kind, "signer": signer(tx),
            "d_owner": {o: v for o, v in d_owner.items() if abs(v) > 1e-12}, "d_supply": d_supply,
            "d_base": db, "d_quote": dq, "programs": programs(tx), "names": instr_names(tx)[:6],
            "lp_accounts": sorted(accts)}


# ---------- prices ----------

def kl_symbol(p):
    q, s = p.get("quote_mint"), (p.get("quote_symbol") or "").upper()
    if q in STABLES or s in ("USDC", "USDT"):
        return None
    if q == WSOL or s in ("SOL", "WSOL"):
        return "SOLUSDT"
    if "BTC" in s:
        return "BTCUSDT"
    return "?"


def hourly_px(ddir, sym, t0, t1):
    path = os.path.join(ddir, "px_%s.json" % sym)
    px = {int(k): v for k, v in (read_json(path, {}) or {}).items()}
    start = (t0 // 3600) * 3600
    have = set(px)
    need = [h for h in range(start, t1 + 3600, 3600) if h not in have]
    if need:
        s = need[0]
        while s <= t1:
            url = ("https://data-api.binance.vision/api/v3/klines?symbol=%s&interval=1h&startTime=%d&limit=1000"
                   % (sym, s * 1000))
            rows = http_json(url)
            if not rows:
                break
            for r in rows:
                px[int(r[0]) // 1000] = float(r[4])
            s = int(rows[-1][0]) // 1000 + 3600
            atomic_json(path, {str(k): v for k, v in px.items()})
            if len(rows) < 1000:
                break
    return px


def px_at(px, t):
    if not px:
        return None
    h = (t // 3600) * 3600
    for d in range(0, 48):
        for hh in (h - d * 3600, h + d * 3600):
            if hh in px:
                return px[hh]
    return None


# ---------- run ----------

def fmt_t(t):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t)) if t else "-"


def hourly_pick(sigs):
    """Last successful tx in each UTC hour, plus the very first tx (launch)."""
    ok = [s for s in sigs if not s["err"] and s["t"]]
    by_h = {}
    for s in ok:                                  # sigs are newest first: the first seen per hour is its last tx
        by_h.setdefault(s["t"] // 3600, s)
    out = list(by_h.values())
    if ok:
        out.append(ok[-1])
    return sorted({s["sig"]: s for s in out}.values(), key=lambda s: (s["t"], s["slot"] or 0))


def run(args):
    ddir = os.path.expanduser(args.get("--dir", "~/brokliq"))
    os.makedirs(os.path.join(ddir, "tx"), exist_ok=True)
    CALLS["max"] = int(args.get("--max-calls", "40000"))
    scan_max = int(args.get("--scan-max", "20000"))
    key, src = helius_key()
    print("brokliq: key from %s, dir %s, call cap %d (used so far %d)" % (
        src, ddir, CALLS["max"], read_json(os.path.join(ddir, "calls.json"), {"n": 0})["n"]), flush=True)
    rpc = Rpc(key, ddir)
    try:
        pools = find_pools(rpc, ddir)
        main = next((p for p in pools if p["addr"] == MAIN_POOL), None)
        # 1) main pool LP history: LP mint sigs, then every LP token account seen (iterate until no new account)
        if main and main.get("lp_mint"):
            print("main pool LP mint %s: paging LP signatures" % main["lp_mint"], flush=True)
            done_accts = set(read_json(os.path.join(ddir, "lp_accts_done.json"), []))
            todo = [main["lp_mint"]]
            while todo:
                a = todo.pop()
                sigs, _ = page_sigs(rpc, ddir, a)
                for s in sigs:
                    if s["err"]:
                        continue
                    tx = get_tx(rpc, ddir, s["sig"])
                    if not tx:
                        continue
                    for acct, v in list(balances(tx, "postTokenBalances").items()) + \
                            list(balances(tx, "preTokenBalances").items()):
                        if v[0] == main["lp_mint"] and acct not in done_accts and acct not in todo:
                            todo.append(acct)
                done_accts.add(a)
                atomic_json(os.path.join(ddir, "lp_accts_done.json"), sorted(done_accts))
            print("  LP accounts covered: %d" % len(done_accts), flush=True)
            # LP holders now (for the locked / wallet split)
            hold = rpc("getTokenLargestAccounts", [main["lp_mint"]]) or {}
            owners = {}
            for h in hold.get("value", []):
                info = rpc("getAccountInfo", [h["address"], {"encoding": "jsonParsed"}])
                o = (((info or {}).get("value") or {}).get("data") or {}).get("parsed", {}).get("info", {}).get("owner")
                if o:
                    oi = rpc("getAccountInfo", [o, {"encoding": "base64"}])
                    ov = (oi or {}).get("value")
                    owners[o] = {"lp_account": h["address"], "lp": float(h.get("uiAmount") or 0),
                                 "owner_program": ov["owner"] if ov else SYSTEM,
                                 "executable": bool(ov and ov.get("executable")),
                                 "data_len": len(__import__("base64").b64decode(ov["data"][0])) if ov else 0}
            sup = rpc("getTokenSupply", [main["lp_mint"]])
            atomic_json(os.path.join(ddir, "lp_holders_now.json"),
                        {"owners": owners, "supply": float(sup["value"]["uiAmount"] or 0) if sup else None,
                         "t": int(time.time())})
        # 2) hourly reserves of every pool (+ optional full scan of the smaller pools for liquidity events)
        for p in pools:
            if not p.get("base_vault") or not p.get("quote_vault"):
                continue
            print("pool %s (%s): paging signatures" % (p["addr"], p["dex"]), flush=True)
            sigs, complete = page_sigs(rpc, ddir, p["addr"])
            pick = hourly_pick(sigs)
            full = p["addr"] != MAIN_POOL and len(sigs) <= scan_max
            want = [s for s in sigs if not s["err"]] if full else pick
            print("  %d sigs (complete %s), fetching %d txs (%s)" % (
                len(sigs), complete, len(want), "full scan" if full else "hourly"), flush=True)
            for i, s in enumerate(want):
                get_tx(rpc, ddir, s["sig"])
                if i and i % 500 == 0:
                    print("    %d/%d  calls %d" % (i, len(want), CALLS["n"]), flush=True)
            p["full_scan"] = full
            p["sigs_complete"] = complete
            atomic_json(os.path.join(ddir, "pools.json"), pools)
    finally:
        atomic_json(os.path.join(ddir, "calls.json"), {"n": CALLS["n"]})
    print("fetch done, %d calls used. Report:" % CALLS["n"], flush=True)
    report({"--dir": ddir})


# ---------- report ----------

def report(args):
    ddir = os.path.expanduser(args.get("--dir", "~/brokliq"))
    pools = read_json(os.path.join(ddir, "pools.json")) or sys.exit("no pools.json: run first")
    main = next((p for p in pools if p["addr"] == MAIN_POOL), None)
    out = []
    pr = lambda s="": (out.append(s), print(s, flush=True))

    # hourly reserves
    series = {}
    tmin, tmax = None, None
    for p in pools:
        if not p.get("base_vault"):
            continue
        rows = []
        for s in hourly_pick(load_sigs(ddir, p["addr"])):
            tx = read_json(os.path.join(ddir, "tx", s["sig"] + ".json"))
            if not tx:
                continue
            b, q = vault_amounts(tx, p)
            if b is None and q is None:
                continue
            rows.append((s["t"], b or 0.0, q or 0.0))
        series[p["addr"]] = rows
        if rows:
            tmin = min(tmin or rows[0][0], rows[0][0])
            tmax = max(tmax or rows[-1][0], rows[-1][0])
    pxs = {}
    for p in pools:
        sym = kl_symbol(p)
        if sym and sym != "?" and sym not in pxs and tmin:
            try:
                pxs[sym] = hourly_px(ddir, sym, tmin, tmax)
            except Exception as e:
                print("price fetch %s failed: %s" % (sym, e), flush=True)
                pxs[sym] = {}

    def qusd(p, t):
        sym = kl_symbol(p)
        return 1.0 if sym is None else px_at(pxs.get(sym, {}), t) if sym != "?" else None

    # BROK USD price per hour from the main pool (constant product: price = quote / base)
    brok_px = {}
    if main and series.get(MAIN_POOL):
        for t, b, q in series[MAIN_POOL]:
            u = qusd(main, t)
            if b > 0 and u:
                brok_px[(t // 3600) * 3600] = q / b * u

    # main pool LP replay -> pullable share over time
    events, share_pull = [], []
    holders = read_json(os.path.join(ddir, "lp_holders_now.json"), {}) or {}
    locked_owner = {o for o, v in (holders.get("owners") or {}).items() if v["owner_program"] != SYSTEM}
    if main and main.get("lp_mint"):
        seen = {}
        for f in os.listdir(ddir):
            if f.startswith("sigs_") and f.endswith(".jsonl"):
                a = f[5:-6]
                if a == main["addr"] or a in [p["addr"] for p in pools]:
                    continue
                for s in load_sigs(ddir, a):
                    if not s["err"]:
                        seen[s["sig"]] = s
        for s in sorted(seen.values(), key=lambda s: (s["t"] or 0, s["slot"] or 0)):
            tx = read_json(os.path.join(ddir, "tx", s["sig"] + ".json"))
            if not tx:
                continue
            ev = lp_event(tx, main)
            if ev["kind"] != "other":
                events.append(ev)
        bal = defaultdict(float)
        supply = 0.0
        pr("=== MAIN POOL %s (Pumpswap BROK/%s), LP mint %s ===" % (main["addr"], main.get("quote_symbol"),
                                                                    main["lp_mint"]))
        pr("pool account creator field: %s" % main.get("creator"))
        pr("LP holders now: %s (supply %s)" % (
            ", ".join("%s.. %.4g LP (%s)" % (o[:6], v["lp"], "wallet" if v["owner_program"] == SYSTEM
                                             else "program-owned by %s" % v["owner_program"])
                      for o, v in (holders.get("owners") or {}).items()) or "?", holders.get("supply")))
        pr("")
        pr("%-16s %-11s %-8s %14s %12s %10s %10s %8s  %s" % ("UTC", "event", "signer", "BROK", "quote", "USD",
                                                              "LP supply", "pull %", "LP moves / programs"))
        for ev in events:
            for o, v in ev["d_owner"].items():
                bal[o] += v
            supply += ev["d_supply"]
            pull = sum(v for o, v in bal.items() if v > 0 and o not in locked_owner)
            sh = pull / supply if supply > 1e-12 else 0.0
            share_pull.append((ev["t"], sh))
            u = qusd(main, ev["t"]) or 0
            usd = abs(ev["d_quote"]) * u * 2 if ev["kind"] in ("create", "deposit", "withdraw") else 0
            moves = " ".join("%s..%+.4g" % (o[:6], v) for o, v in ev["d_owner"].items())
            progs = ",".join(p[:6] for p in ev["programs"] if p not in (PUMPSWAP,) and not p.startswith("Token")
                             and not p.startswith("ATokenGP") and p != SYSTEM and not p.startswith("ComputeBudget"))
            pr("%-16s %-11s %-8s %+14.0f %+12.6g %10.0f %10.4g %7.1f%%  %s %s" % (
                fmt_t(ev["t"]), ev["kind"], ev["signer"][:6], ev["d_base"], ev["d_quote"], usd, supply, sh * 100,
                moves, ("[" + progs + "]") if progs else ""))
        atomic_json(os.path.join(ddir, "lp_events.json"), events)
        pr("")
        pr("locked/program owners (from today's holder read): %s" % (", ".join(sorted(locked_owner)) or "none"))
        pr("")

    def pull_share_at(t):
        sh = None
        for tt, s in share_pull:
            if tt <= t:
                sh = s
        return sh if sh is not None else 1.0

    # other pools' liquidity events (full scans)
    for p in pools:
        if p["addr"] == MAIN_POOL or not p.get("full_scan"):
            continue
        evs = []
        for s in reversed(load_sigs(ddir, p["addr"])):
            if s["err"]:
                continue
            tx = read_json(os.path.join(ddir, "tx", s["sig"] + ".json"))
            if not tx:
                continue
            names = [n.lower().replace("_", "") for n in instr_names(tx)]
            if not any(any(w == n or n.startswith(w) for w in LIQ_WORDS) for n in names) or \
                    any(n.startswith("swap") for n in names):
                continue
            pre, post = balances(tx, "preTokenBalances"), balances(tx, "postTokenBalances")
            db = post.get(p["base_vault"], (0, 0, 0))[2] - pre.get(p["base_vault"], (0, 0, 0))[2]
            dq = post.get(p["quote_vault"], (0, 0, 0))[2] - pre.get(p["quote_vault"], (0, 0, 0))[2]
            if abs(db) < 1e-9 and abs(dq) < 1e-9:
                continue
            bp = px_at(brok_px, s["t"]) or 0
            usd = db * bp + dq * (qusd(p, s["t"]) or 0)
            evs.append((s["t"], signer(tx), ",".join(instr_names(tx)[:3]), db, dq, usd))
        if evs:
            pr("=== liquidity events, %s %s (BROK/%s) ===" % (p["dex"], p["addr"], p.get("quote_symbol")))
            for t, sg, nm, db, dq, usd in evs:
                pr("%-16s %-8s %+14.0f BROK %+12.6g %-5s %+10.0f USD  %s" % (
                    fmt_t(t), sg[:6], db, dq, p.get("quote_symbol", "?")[:5], usd, nm))
            by_w = defaultdict(float)
            for t, sg, nm, db, dq, usd in evs:
                by_w[sg] += usd
            pr("  net USD added by wallet: " + ", ".join("%s.. %+.0f" % (w[:6], v) for w, v in
                                                          sorted(by_w.items(), key=lambda x: x[1])))
            pr("")

    # daily table: liquidity and pullable
    if tmin:
        pr("=== LIQUIDITY OVER TIME (end of each 6 h, USD both sides; main pool pullable = unlocked LP share; "
           "other pools counted fully pullable) ===")
        pr("%-16s %10s %8s %10s %10s %10s %10s %7s %12s" % ("UTC", "main $", "pull %", "main pull$", "others $",
                                                            "total $", "pull $", "pull %", "BROK px"))
        csv = ["t,main_usd,main_pull_share,others_usd,total_usd,pull_usd,brok_px"]
        last = {}
        idx = {a: 0 for a in series}
        for h in range((tmin // 3600) * 3600, tmax + 3600, 3600):
            for a, rows in series.items():
                while idx[a] < len(rows) and rows[idx[a]][0] < h + 3600:
                    last[a] = rows[idx[a]]
                    idx[a] += 1
            bp = px_at(brok_px, h) or 0
            vals = {}
            for p in pools:
                r = last.get(p["addr"])
                if not r:
                    continue
                u = qusd(p, h) or 0
                vals[p["addr"]] = r[1] * bp + r[2] * u
            mu = vals.get(MAIN_POOL, 0.0)
            ou = sum(v for a, v in vals.items() if a != MAIN_POOL)
            sh = pull_share_at(h + 3599)
            pull = mu * sh + ou
            tot = mu + ou
            csv.append("%d,%.2f,%.4f,%.2f,%.2f,%.2f,%.8g" % (h, mu, sh, ou, tot, pull, bp))
            if (h // 3600) % 6 == 5 or h + 3600 > tmax:
                pr("%-16s %10.0f %7.1f%% %10.0f %10.0f %10.0f %10.0f %6.1f%% %12.6g" % (
                    fmt_t(h + 3600), mu, sh * 100, mu * sh, ou, tot, pull, (pull / tot * 100) if tot else 0, bp))
        with open(os.path.join(ddir, "liq_hourly.csv.tmp"), "w") as fh:
            fh.write("\n".join(csv) + "\n")
        os.replace(os.path.join(ddir, "liq_hourly.csv.tmp"), os.path.join(ddir, "liq_hourly.csv"))
        pr("")
        pr("pools: " + "; ".join("%s %s sigs %d%s%s" % (p["dex"], p["addr"][:8], len(load_sigs(ddir, p["addr"])),
                                                        "" if p.get("sigs_complete", True) else " (INCOMPLETE)",
                                                        (" " + p["note"]) if p.get("note") else "") for p in pools))
    with open(os.path.join(ddir, "report.txt.tmp"), "w") as fh:
        fh.write("\n".join(out) + "\n")
    os.replace(os.path.join(ddir, "report.txt.tmp"), os.path.join(ddir, "report.txt"))


def main(argv):
    if not argv or argv[0] not in ("run", "report"):
        sys.exit(__doc__)
    args, it = {}, iter(argv[1:])
    for a in it:
        args[a] = next(it)
    (run if argv[0] == "run" else report)(args)


if __name__ == "__main__":
    main(sys.argv[1:])
