"""Solana-wide wash-bot clock scan (research, read only; MZFq). Step 1 of the thread
"Find predictable wash bots across Solana" (12-07, Jerome).

Question: the only positive hand-made pumpswap signal was the 4-leg 'clock buys' rule (4 evenly spaced up legs,
predicted leg = median of the last 4 up legs >= 5%, enter front of N+1, hold 3). Where else on Solana (graduated
pumpswap, Raydium v4/CPMM/CLMM, Meteora DAMM/DLMM, Orca, ...) do wash bots run that rhythm, and does buying ahead
of their next leg pay at real cost?

How: fetch W windows of CONSECUTIVE blocks (getBlock, 1 Helius credit per block, main key from HELIUS_API_KEY)
spread over the last --hours, so every pool's swap path inside a window is complete. No pool list is needed:
every tx's token-balance changes are grouped by the owner of the changed accounts; a group of exactly two
accounts that move in opposite directions, one of them SOL/USDC/USDT, is one swap through a pool whose vaults
are those two accounts. Every other change to a known vault (LP add/remove, multi-pool groups) also updates its
reserves, so pulls show. Venue = the DEX program(s) in the txs that touch the pool (intersection).

Rule (same as tradingbot.wash_rhythm 'clock buys'): legs = slots where the pool price moved (net direction),
4 latest legs evenly spaced (gaps differ by <= 1, gap g), all up; decision slot N = last leg + g - 1 when no new
leg has come by then; predicted leg = median |move| of the last 4 up legs.
Trade: buy f of the quote reserve at the end-of-N reserves (front of N+1), sell at the end of N+h on the real
reserves then. Constant-product pools (PumpSwap, Raydium v4/CPMM, DAMM v1/v2, Orca v2) are priced exactly from
vault reserves with constant-product maths, fee per side = max(venue table, LP fee measured from that pool's own
swaps). Concentrated venues (CLMM, Whirlpool, DLMM, unknown) have no reserve price: legs come from swap direction
and execution prices, and P&L is an APPROXIMATION (exec-price path, impact from vault size = lower bound); they
are listed separately and marked '~'. Quote reserve under 5% of its value at N during the hold = -100% (pull).
Fixed cost --fixed-sol per trade (0.0025 = direct send, no Jito).

    read -s HELIUS_API_KEY && export HELIUS_API_KEY
    python3 -u washscan.py --windows 10 --window-slots 300 --hours 24 --max-credits 3300 --out ws.jsonl > ws.log 2>&1 &
    tail -n 3 ws.log
    python3 washscan.py --report ws.jsonl > ws.out

Report: (A) universe by venue x pool size (pools, swaps, payers per pool, top-payer share), (B) where the clock
fires (fires/day by venue x size x predicted-leg band), (C) trades at holds 2/3/4 and sizes 0.2/0.5/1/2% of the
quote reserve: n, pools, mean/median net, win %, mean net $ per trade, rule $/day and oracle $/day (winners only),
by time half (windows in time order), next leg up %. $/day = fires per sampled slot x slots per day.

Data checks (12-07, after the first full report showed RayV4 means of +180..+2,830%): (B2) counts 4%+ fires
dropped because the reserves we'd trade on were stale (the next recorded vault change starts from balances we never
saw), a non-swap vault change moved the price > 1% in the hold, or the pool's swaps don't fit constant-product
maths on its vault balances (--min-fit); trades only in pools >= --min-pool-usd; legs need a swap whose direction
matches the move; concentrated-venue prices are slot VWAPs with outliers (> 30% off the recent median) skipped.
(C) adds 'clip100' (mean with returns clipped to +-100%) and '>100%'. --dump VENUE prints the top/dropped/random
trades with every vault change from the first leg to the exit; --sigs adds Solscan links (1 credit per block).
"""
import argparse
import bisect
import gzip
import json
import os
import random
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

HELIUS = "https://mainnet.helius-rpc.com/?api-key="
SOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
QUOTE = {SOL: "SOL", USDC: "USDC", USDT: "USDT"}
VOTE = "Vote111111111111111111111111111111111111111"
DEX = {"675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8": "RayV4",
       "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C": "RayCPMM",
       "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK": "RayCLMM",
       "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj": "LaunchLab",
       "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc": "Whirlpool",
       "9W959DqEETiGZocYWCQPaJ6sBmUzgfxXfqGeTEdp3aQP": "OrcaV2",
       "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo": "DLMM",
       "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB": "DAMMv1",
       "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG": "DAMMv2",
       "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN": "MeteoraDBC",
       "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA": "PumpSwap",
       "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P": "PumpCurve",
       "SoLFiHG9TfgtdUXUjWAxi3LtvYuFyDLVhBWxdMZxyCe": "SolFi",
       "2wT8Yq49kHgDzXuPxZSaeLaH1qbmGXtEyPy64bL7aD3c": "Lifinity2",
       "PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY": "Phoenix",
       "opnb2LAfJYbRMAHHvqjCwQxanZn7ReEHp1k81EohpZb": "OpenBook2",
       "obriQD1zbpyLz95G5n7nJe6a4DPjpFwa5XYPoNm113y": "Obric2",
       "SSwpkEEcbUqx4vtoEByFjSkhKdCT862DNVb52nZg1UZ": "Saber"}
CP = {"PumpSwap", "PumpSwap-grad", "RayV4", "RayCPMM", "DAMMv1", "DAMMv2", "OrcaV2"}
FEE_SIDE = {"PumpSwap": 0.005, "PumpSwap-grad": 0.005, "RayV4": 0.0025, "RayCPMM": 0.0025, "DAMMv1": 0.0025,
            "DAMMv2": 0.0025, "OrcaV2": 0.003, "RayCLMM": 0.0025, "Whirlpool": 0.003, "DLMM": 0.003,
            "LaunchLab": 0.0025, "MeteoraDBC": 0.01}
FEE_DEFAULT = 0.003
SIZE_BANDS = ((0, 10e3, "<$10k"), (10e3, 50e3, "$10-50k"), (50e3, 200e3, "$50-200k"), (200e3, 1e6, "$200k-1M"),
              (1e6, 1e15, "$1M+"))
LEG_BANDS = ((0.02, 0.03, "2-3%"), (0.03, 0.04, "3-4%"), (0.04, 0.05, "4-5%"), (0.05, 9.0, "5%+"))
HOLDS = (2, 3, 4)
FRACS = (0.002, 0.005, 0.01, 0.02)
PULL_FLOOR = 0.05
EPS = 1e-7


# ---------------------------------------------------------------- fetch

class Rpc:
    def __init__(self, url, max_credits):
        self.url, self.max_credits, self.credits, self.lock = url, max_credits, 0, threading.Lock()

    def call(self, method, params, tries=6):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        for i in range(tries):
            with self.lock:
                if self.credits >= self.max_credits:
                    raise SystemExit("credit cap reached (%d)" % self.max_credits)
                self.credits += 1
            req = urllib.request.Request(self.url, data=body, headers={
                "Content-Type": "application/json", "Accept-Encoding": "gzip", "User-Agent": "washscan-research"})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    raw = r.read()
                    if r.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                return json.loads(raw)
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (i + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                time.sleep(2 * (i + 1))
        raise RuntimeError("%s failed after %d tries" % (method, tries))


SKIP_CODES = {-32007, -32009, -32004}


def fetch_block(rpc, slot):
    out = rpc.call("getBlock", [slot, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                       "transactionDetails": "full", "rewards": False, "commitment": "finalized"}])
    if "error" in out:
        return None, out["error"]
    return out.get("result"), None


def _keys(tx):
    keys = list(tx["transaction"]["message"]["accountKeys"])
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return keys + list(la.get("writable") or []) + list(la.get("readonly") or [])


def block_groups(block):
    """Compact per-tx owner groups: [tx_index, payer, [dex...], [[owner, [[acct, mint, dec, pre, post], ...]], ...]]
    for successful non-vote txs that change >= 2 non-payer token accounts of one owner incl. a SOL/USDC/USDT one."""
    out = []
    for ti, tx in enumerate(block.get("transactions", [])):
        meta = tx.get("meta")
        if not meta or meta.get("err") is not None:
            continue
        try:
            keys = _keys(tx)
            msg = tx["transaction"]["message"]
            progs = {keys[ix["programIdIndex"]] for ix in msg.get("instructions", [])}
            for grp in (meta.get("innerInstructions") or []):
                for ix in grp.get("instructions", []):
                    progs.add(keys[ix["programIdIndex"]])
        except (KeyError, IndexError, TypeError):
            continue
        if VOTE in progs:
            continue
        payer = keys[0]
        pre = {b["accountIndex"]: b for b in (meta.get("preTokenBalances") or [])}
        post = {b["accountIndex"]: b for b in (meta.get("postTokenBalances") or [])}
        by_owner = defaultdict(list)
        for ix in set(pre) | set(post):
            a, b = pre.get(ix), post.get(ix)
            ref = b or a
            owner = ref.get("owner", "")
            if not owner or owner == payer:
                continue
            pa = int(a["uiTokenAmount"]["amount"]) if a else 0
            pb = int(b["uiTokenAmount"]["amount"]) if b else 0
            if pa == pb:
                continue
            by_owner[owner].append([keys[ix] if ix < len(keys) else str(ix), ref["mint"],
                                    int(ref["uiTokenAmount"]["decimals"]), pa, pb])
        groups = [[o, accts] for o, accts in by_owner.items()
                  if 2 <= len(accts) <= 6 and any(x[1] in QUOTE for x in accts)]
        if groups:
            out.append([ti, payer, sorted(DEX[p] for p in progs if p in DEX), groups])
    return out


_W = {}


def _chunks(xs, n):
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def _worker_init(url, max_credits, threads):
    _W["rpc"] = Rpc(url, max_credits)
    _W["threads"] = threads


def _worker_one(job):
    """(kind, payload, credits used): kind ok (payload = one JSON line) / skip / err / cap."""
    w, ws, slot = job
    rpc = _W["rpc"]
    before = rpc.credits
    try:
        block, err = fetch_block(rpc, slot)
    except SystemExit:
        return ("cap", "", rpc.credits - before)
    except Exception as e:  # noqa: BLE001
        block, err = None, {"code": "exc", "message": repr(e)[:200]}
    used = rpc.credits - before
    if not block:
        if err and err.get("code") in SKIP_CODES:
            return ("skip", "", used)
        return ("err", "%d %s" % (slot, json.dumps(err)[:300]), used)
    rec = {"slot": slot, "t": block.get("blockTime"), "win": w, "wstart": ws,
           "ntx": len(block.get("transactions", [])), "g": block_groups(block)}
    return ("ok", json.dumps(rec, separators=(",", ":")), used)


def _worker_chunk(jobs):
    with ThreadPoolExecutor(_W["threads"]) as ex:
        return list(ex.map(_worker_one, jobs))


def fetch(a):
    key = os.environ.get(a.key_env)
    if not key:
        print("set %s (Helius key) in the environment" % a.key_env, file=sys.stderr)
        return 2
    rpc = Rpc(HELIUS + key, a.max_credits)
    tip = rpc.call("getSlot", [{"commitment": "finalized"}])["result"]
    old = tip - 200000
    t_tip = rpc.call("getBlockTime", [tip]).get("result")
    t_old = rpc.call("getBlockTime", [old]).get("result")
    slot_s = (t_tip - t_old) / 200000 if t_tip and t_old else 0.4
    span = int(a.hours * 3600 / slot_s)
    rnd = random.Random(a.seed)
    step = span // max(1, a.windows)
    starts = sorted(tip - 200 - a.window_slots - i * step - rnd.randrange(max(1, step - a.window_slots))
                    for i in range(a.windows))
    print("tip %d, %.3f s/slot, %d windows x %d slots over %.1f h, credit cap %d" % (
        tip, slot_s, a.windows, a.window_slots, a.hours, a.max_credits), flush=True)
    done = set()
    if a.resume and os.path.exists(a.out):
        with open(a.out) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                done.add(r["slot"])
                if r.get("win") is not None:
                    starts[r["win"]] = r["wstart"]  # keep the original windows on resume
    jobs = [(w, ws, ws + k) for w, ws in enumerate(starts) for k in range(a.window_slots) if ws + k not in done]
    print("resume: %d blocks already in %s, %d to fetch" % (len(done), a.out, len(jobs)) if a.resume else
          "%d blocks to fetch" % len(jobs), flush=True)
    t0 = time.time()
    stats = Counter()
    credits = rpc.credits
    # getBlock parsing is CPU-bound (one full block is several MB of JSON), so blocks are fetched and reduced in
    # worker PROCESSES (--procs), each with --threads threads; only the compact records come back.
    import multiprocessing as mp
    ctx = mp.get_context("fork")
    per = max(1, (a.max_credits - credits) // max(1, a.procs))
    with open(a.out, "a") as fo, ctx.Pool(a.procs, initializer=_worker_init,
                                          initargs=(HELIUS + key, per, a.threads)) as pool:
        for res in pool.imap_unordered(_worker_chunk, _chunks(jobs, 20)):
            for kind, payload, used in res:
                credits += used
                if kind == "ok":
                    fo.write(payload + "\n")
                    stats["ok"] += 1
                    if stats["ok"] % 200 == 0:
                        fo.flush()
                        print("blocks %d (skip %d err %d) credits %d %.0fs" % (
                            stats["ok"], stats["skip"], stats["err"], credits, time.time() - t0), flush=True)
                else:
                    stats[kind] += 1
                    if kind == "err" and stats["err"] <= 5:
                        print("getBlock error: %s" % payload, flush=True)
                    if kind == "cap":
                        break
            if stats["err"] > a.max_errors or stats["cap"]:
                pool.terminate()
                break
    if stats["err"] > a.max_errors:
        print("stopped early: %d RPC errors" % stats["err"], flush=True)
    if stats["cap"]:
        print("stopped: credit cap reached", flush=True)
    print("done: blocks %d skip %d err %d credits used %d" % (stats["ok"], stats["skip"], stats["err"], credits),
          flush=True)
    return 0


# ---------------------------------------------------------------- build pools

def _band(x, bands):
    for lo, hi, lab in bands:
        if lo <= x < hi:
            return lab
    return None


class Pool:
    __slots__ = ("vq", "vb", "qmint", "bmint", "qdec", "venues", "swaps", "bal", "payers", "fees", "win", "last",
                 "swtx", "sfees")

    def __init__(self, vq, vb, qmint, bmint, qdec, win):
        self.vq, self.vb, self.qmint, self.bmint, self.qdec, self.win = vq, vb, qmint, bmint, qdec, win
        self.venues = None
        self.swaps = []          # (slot, txi, dir +1 buy / -1 sell, q_in_abs, b_abs, qpre, bpre, qpost, bpost, payer)
        self.bal = []            # (slot, txi, q, b, gap) after every change to either vault; gap = the tx's pre
        #                          balance of a vault differed from the last post we saw (an unrecorded change)
        self.payers = Counter()
        self.fees = []           # implied LP fee of buy-direction swaps
        self.sfees = []          # implied LP fee of sell-direction swaps
        self.last = {}           # vault -> last seen post balance
        self.swtx = set()        # (slot, txi) of the pool's swaps


def load(path):
    """Block records in slot order, parsed one at a time (a full scan file can be several hundred MB)."""
    idx = []
    with open(path, "rb") as f:
        off = 0
        for line in f:
            head = line[:40]
            k = head.find(b'"slot":')
            if k >= 0:
                try:
                    idx.append((int(head[k + 7:].split(b",")[0]), off))
                except ValueError:
                    pass
            off += len(line)
    idx.sort()

    def gen():
        with open(path, "rb") as f:
            for _s, o in idx:
                f.seek(o)
                try:
                    yield json.loads(f.readline())
                except ValueError:
                    continue
    return gen()


def build(recs):
    """Pools keyed by (window, quote vault, base vault)."""
    pools = {}
    vault_of = {}             # (win, acct) -> pool key
    win_slots = defaultdict(set)
    win_t = defaultdict(list)
    for r in recs:
        w = r["win"]
        win_slots[w].add(r["slot"])
        if r.get("t"):
            win_t[w].append(r["t"])
        for txi, payer, dexes, groups in r["g"]:
            # first: swaps define pools
            for _owner, accts in groups:
                if len(accts) != 2:
                    continue
                (a1, m1, d1, p1, q1), (a2, m2, d2, p2, q2) = accts
                if (q1 - p1) * (q2 - p2) >= 0 or m1 == m2:
                    continue
                if m1 in QUOTE and m2 in QUOTE:
                    qi = 0 if m1 == SOL or (m1 == USDC and m2 == USDT) else 1
                elif m1 in QUOTE:
                    qi = 0
                elif m2 in QUOTE:
                    qi = 1
                else:
                    continue
                (vq, mq, dq, qpre, qpost), (vb, mb, _db, bpre, bpost) = (accts[qi], accts[1 - qi])
                k = (w, vq, vb)
                pl = pools.get(k)
                if pl is None:
                    pl = pools[k] = Pool(vq, vb, mq, mb, dq, w)
                    pl.bal.append((r["slot"] - 1, -1, qpre, bpre, False))    # state before the first seen swap
                    pl.last = {vq: qpre, vb: bpre}
                    vault_of[(w, vq)] = k
                    vault_of[(w, vb)] = k
                dset = set(dexes)
                pl.venues = dset if pl.venues is None else (pl.venues & dset or pl.venues)
                d = 1 if qpost > qpre else -1
                pl.swaps.append((r["slot"], txi, d, abs(qpost - qpre), abs(bpost - bpre), qpre, bpre, qpost, bpost,
                                 payer))
                pl.payers[payer] += 1
                pl.swtx.add((r["slot"], txi))
                if d > 0 and bpost > 0 and qpre > 0 and bpre > 0:
                    dy, dx = qpost - qpre, bpre - bpost
                    if dx > 0 and dy > 0:
                        f = 1.0 - dx * qpre / ((bpre - dx) * dy)   # LP fee kept in the vault (CP pools only)
                        if f > -0.01:
                            pl.fees.append(f)
                elif d < 0 and qpre > 0 and bpre > 0:
                    dq_, db_ = qpre - qpost, bpost - bpre
                    if dq_ > 0 and db_ > 0 and qpre > dq_:
                        pl.sfees.append(1.0 - dq_ * bpre / (db_ * (qpre - dq_)))
            # every change to a known vault updates reserves (LP moves, multi-pool groups)
            for _owner, accts in groups:
                for acct, _m, _d, pa, pb in accts:
                    k = vault_of.get((w, acct))
                    if k is None:
                        continue
                    pl = pools[k]
                    gap = pl.last.get(acct) is not None and pl.last[acct] != pa
                    pl.last[acct] = pb
                    lq = pl.bal[-1][2] if pl.bal else None
                    lb = pl.bal[-1][3] if pl.bal else None
                    if acct == pl.vq:
                        lq = pb
                    else:
                        lb = pb
                    if pl.bal and pl.bal[-1][0] == r["slot"] and pl.bal[-1][1] == txi:
                        pl.bal[-1] = (r["slot"], txi, lq, lb, pl.bal[-1][4] or gap)
                    else:
                        pl.bal.append((r["slot"], txi, lq, lb, gap))
    return pools, win_slots, win_t


FEE_OK = 0.03     # implied LP fee above this = not one clean swap (buy + sell netted in one tx, multi-hop)


def pool_fee(pl):
    """Median implied LP fee of the pool's clean buys (0..3%), None if fewer than 3. A wash tx that buys and
    sells the same pool nets both legs into one vault change and implies a huge fee; those are left out."""
    ok = [f for f in pl.fees if 0.0 <= f <= FEE_OK]
    return statistics.median(ok) if len(ok) >= 3 else None


def netted_share(pl):
    """Share of the pool's buy-direction vault changes that can't be one clean swap (implied fee > 3%)."""
    return sum(f > FEE_OK for f in pl.fees) / len(pl.fees) if pl.fees else None


def venue_of(pl):
    v = sorted(pl.venues or [])
    v = [x for x in v if x not in ("PumpCurve",)] or v
    if len(v) == 1:
        name = v[0]
    elif "PumpSwap" in v:
        name = "PumpSwap"
    elif v:
        name = "multi:" + "+".join(v[:3])
    else:
        name = "unknown"
    if name == "PumpSwap" and pl.bmint.endswith("pump"):
        name = "PumpSwap-grad"
    return name


# ---------------------------------------------------------------- series + rule

class Series:
    """Per-slot end state for one pool: slots, quote reserve, base reserve, price proxy, legs.

    Data checks (12-07, after the first full report showed RayV4 means of +180..+2,830%):
    - gap: a tx's pre balance of a vault differs from the last post balance we saw, i.e. a change we never
      recorded (an owner group over 6 accounts, or a tx without a quote-mint group). The state before it was stale.
    - nsjump: a vault change by a tx that is not a swap of this pool and moves the vault ratio by > 1% (in a real
      constant-product pool an LP add/remove keeps the price; RayV4 pnl/OpenBook moves and fee claims do not).
    Legs need a swap in the slot whose net direction matches the move, and no gap/nsjump in the slot. trade()
    drops entries/exits on stale states and holds that span an nsjump (reason counted in the report)."""

    def __init__(self, pl, cp):
        last = {}
        first_gap, any_gap, nsj = {}, set(), set()
        prev = None
        for s, t, q, b, gap in pl.bal:
            if q is None or b is None:
                continue
            if s not in first_gap:
                first_gap[s] = gap
            if gap:
                any_gap.add(s)
            if cp and prev and t >= 0 and (s, t) not in pl.swtx and prev[1] > 0 and b > 0 and prev[0] > 0:
                r0, r1 = prev[0] / prev[1], q / b
                if abs(r1 / r0 - 1) > 0.01:
                    nsj.add(s)
            prev = (q, b)
            last[s] = (q, b)
        self.first_gap, self.any_gap, self.nsj = first_gap, any_gap, nsj
        self.bs = sorted(last)
        net = {}
        for sw in pl.swaps:
            net[sw[0]] = net.get(sw[0], 0) + (sw[3] if sw[2] > 0 else -sw[3])
        self.dirs = net
        if cp:
            self.s = sorted(last)
            self.q = [last[s][0] for s in self.s]
            self.b = [last[s][1] for s in self.s]
            self.p = [q / b if b > 0 else None for q, b in zip(self.q, self.b)]
        else:
            vq, vb = defaultdict(int), defaultdict(int)
            for sw in pl.swaps:
                if sw[4] > 0:
                    vq[sw[0]] += sw[3]
                    vb[sw[0]] += sw[4]
            px, acc = {}, []
            for s in sorted(vq):
                x = vq[s] / vb[s]             # slot VWAP of the pool's swaps (exec prices; netted txs distort it)
                if len(acc) >= 3:
                    m = statistics.median(acc[-5:])
                    if not (m / 1.3 <= x <= m * 1.3):
                        continue              # outlier exec price (dust swap, netted buy+sell): skip the slot
                acc.append(x)
                px[s] = x
            self.s = sorted(set(px) & set(last)) or sorted(px)
            self.q = [last.get(s, (None, None))[0] for s in self.s]
            self.b = [last.get(s, (None, None))[1] for s in self.s]
            self.p = [px[s] for s in self.s]
        self.cp = cp
        self.legs = []
        for i in range(1, len(self.s)):
            if not self.p[i] or not self.p[i - 1]:
                continue
            si = self.s[i]
            if cp and (si in any_gap or si in nsj):
                continue
            nt = net.get(si, 0)
            if nt == 0:
                continue
            sign = 1 if nt > 0 else -1
            rel = self.p[i] / self.p[i - 1] - 1.0
            if cp:
                if abs(rel) < EPS or (rel > 0) != (sign > 0):
                    continue
            else:
                q0 = self.q[i - 1] or 0
                rel = 2 * abs(nt) / q0 if q0 > 0 else abs(rel)     # lower bound on the move
            self.legs.append((si, sign, abs(rel)))
        self.ls = [x[0] for x in self.legs]

    def at(self, slot):
        i = bisect.bisect_right(self.s, slot) - 1
        return i

    def stale(self, slot):
        """True if the pool's last recorded state at `slot` was not its real state (the next recorded change
        starts from other balances, so something in between was never seen)."""
        j = bisect.bisect_right(self.bs, slot)
        return j < len(self.bs) and self.first_gap.get(self.bs[j], False)


def clock_fires(ser):
    """[(N, g, predicted leg)] for the 4-leg 'clock buys' rule (wash_rhythm.pool_fires + predicted_impact)."""
    out = []
    L, ls = ser.legs, ser.ls
    for j in range(3, len(L)):
        sl = ls[j - 3:j + 1]
        gaps = [b - a for a, b in zip(sl, sl[1:])]
        if not (min(gaps) >= 1 and max(gaps) - min(gaps) <= 1):
            continue
        if not all(L[x][1] > 0 for x in range(j - 3, j + 1)):
            continue
        g = int(statistics.median(gaps))
        n = ls[j] + g - 1
        if j + 1 < len(ls) and ls[j + 1] <= n:
            continue
        pred = statistics.median([L[x][2] for x in range(j - 3, j + 1)])
        out.append((n, g, pred))
    return out


def trade(ser, n, h, frac, fee, fixed_q, wend):
    """(net return, net quote units raw, next leg sign) of buying frac of the quote reserve at the end of N and
    selling at the end of N+h on the real reserves; None if untradable (no state at N, exit past the window);
    ("x", reason) if the data can't price it: stale entry/exit state, or a non-swap price jump in the hold."""
    if n + h > wend:
        return None
    i = ser.at(n)
    if i < 0 or not ser.q[i] or not ser.b[i] or not ser.p[i]:
        return None
    q0, b0 = ser.q[i], ser.b[i]
    x = ser.at(n + h)
    qx, bx = ser.q[x], ser.b[x]
    dq = frac * q0
    if ser.cp and ser.stale(n):          # concentrated venues price from exec prices; reserves only size impact
        return ("x", "stale entry")
    if ser.cp and ser.stale(n + h):
        return ("x", "stale exit")
    if any(n < s <= n + h for s in ser.nsj):
        return ("x", "non-swap jump")
    # pull: quote reserve under PULL_FLOOR of its value at N anywhere in the hold
    for k in range(i + 1, x + 1):
        if ser.q[k] is not None and ser.q[k] < PULL_FLOOR * q0:
            return (-1.0 - fixed_q / dq, -dq - fixed_q, -1)
    if ser.cp:
        if not qx or not bx:
            return None
        tok = b0 * dq * (1 - fee) / (q0 + dq * (1 - fee))
        back = qx * tok * (1 - fee) / (bx + tok * (1 - fee))
    else:
        px0, pxx = ser.p[i], ser.p[x]
        if not px0 or not pxx:
            return None
        imp = 2 * frac                     # vault-based impact both ways, a lower bound for concentrated pools
        back = dq * (pxx / px0) * (1 - fee) ** 2 * (1 - imp)
    net = back - dq - fixed_q
    nxt = 0
    j = bisect.bisect_right(ser.ls, n)
    if j < len(ser.legs) and ser.legs[j][0] <= n + h:
        nxt = ser.legs[j][1]
    return (net / dq, net, nxt)


def exec_vs_vault(pl):
    """Median of (swap execution price) / (vault price before the swap) over the pool's swaps. ~1 for a real
    constant-product pool (fee + impact move it a few %); far from 1 = the two accounts are not that pool's
    reserves (e.g. a shared program account paired with a token account, or a fixed-price sale)."""
    xs = [(sw[3] / sw[4]) / (sw[5] / sw[6]) for sw in pl.swaps if sw[4] > 0 and sw[5] > 0 and sw[6] > 0]
    return statistics.median(xs) if xs else None


def cp_consistency(pl):
    """Share of the pool's swaps whose vault changes fit constant-product maths on the vault balances (implied LP
    fee -0.5..3%, buys and sells). Low = vault balances aren't the AMM reserves (e.g. RayV4 pnl / OpenBook
    amounts) or most txs are netted; None if fewer than 5 swaps priced."""
    xs = pl.fees + pl.sfees
    if len(xs) < 5:
        return None
    return sum(-0.005 <= f <= FEE_OK for f in xs) / len(xs)


# ---------------------------------------------------------------- report

def report(path, sol_usd, fixed_sol, out=sys.stdout, min_pool_usd=1000.0, min_fit=0.5, dump=None, dump_n=12,
           dump_hold=3, dump_frac=0.005, sig_rpc=None, sig_max=300):
    p = lambda *x: print(*x, file=out)
    pools, win_slots, win_t = build(load(path))
    if not win_slots:
        p("no blocks in", path)
        return
    nblocks = sum(len(v) for v in win_slots.values())
    slots = [s for v in win_slots.values() for s in v]
    ts = [t for v in win_t.values() for t in v]
    # slot time from the sample itself (slot span vs time span across windows)
    slot_s = (max(ts) - min(ts)) / max(1, max(slots) - min(slots)) if len(ts) > 1 else 0.4
    slots_day = 86400 / slot_s
    sampled = sum(max(s) - min(s) + 1 for s in win_slots.values())
    scale = slots_day / max(1, sampled)
    wins = sorted(win_slots, key=lambda w: min(win_slots[w]))
    half_of = {w: (0 if i < len(wins) / 2 else 1) for i, w in enumerate(wins)}
    wend = {w: max(s) for w, s in win_slots.items()}
    p("=== Solana wash-bot clock scan: %d blocks in %d windows, %s .. %s UTC, %.3f s/slot, SOL $%.0f, fixed %.4f SOL"
      "/trade, x%.0f to a day ===" % (nblocks, len(wins), time.strftime("%m-%d %H:%M", time.gmtime(min(ts))),
                                      time.strftime("%m-%d %H:%M", time.gmtime(max(ts))), slot_s, sol_usd,
                                      fixed_sol, scale))

    def usd_q(pl, raw):
        v = raw / 10 ** pl.qdec
        return v * sol_usd if pl.qmint == SOL else v

    # ---- (A) universe
    uni = defaultdict(lambda: [0, 0, [], [], [], [], [], 0, 0])
    info = {}
    for k, pl in pools.items():
        if len(pl.swaps) < 2:
            continue
        ven = venue_of(pl)
        qres = next((b[2] for b in reversed(pl.bal) if b[2]), 0)
        size = 2 * usd_q(pl, qres)
        band = _band(size, SIZE_BANDS)
        info[k] = (ven, band, size)
        u = uni[(ven, band)]
        u[0] += 1
        u[1] += len(pl.swaps)
        u[2].append(len(pl.payers))
        u[3].append(pl.payers.most_common(1)[0][1] / len(pl.swaps))
        pf, ns = pool_fee(pl), netted_share(pl)
        if pf is not None:
            u[4].append(pf)
        if ns is not None:
            u[5].append(ns)
        ft = cp_consistency(pl)
        if ft is not None:
            u[6].append(ft)
        u[7] += sum(1 for x in pl.bal if x[4])
        u[8] += len(pl.bal)
    p("\n(A) universe: pools with >= 2 swaps in a window, by venue x pool size (2 x quote reserve)")
    p("%-26s %-10s %6s %8s %8s %9s %9s %8s %7s %7s" % ("venue", "size", "pools", "swaps", "payers/p", "top-payer",
                                                       "LP fee", "netted", "CP fit", "gaps"))
    tot_v = Counter()
    for (ven, band), u in uni.items():
        tot_v[ven] += u[1]
    for ven, _n in tot_v.most_common(25):
        for _lo, _hi, lab in SIZE_BANDS:
            u = uni.get((ven, lab))
            if not u:
                continue
            p("%-26s %-10s %6d %8d %8.1f %8.0f%% %8s %8s %7s %6.1f%%" % (
                ven, lab, u[0], u[1], statistics.median(u[2]), 100 * statistics.median(u[3]),
                ("%.2f%%" % (100 * statistics.median(u[4]))) if u[4] else "-",
                ("%.0f%%" % (100 * statistics.mean(u[5]))) if u[5] else "-",
                ("%.0f%%" % (100 * statistics.median(u[6]))) if u[6] else "-", 100 * u[7] / max(1, u[8])))

    # ---- (B)+(C) clock fires and trades
    rows = []      # dict per fire
    excl = defaultdict(Counter)    # venue -> reason -> fires (4%+ predicted leg), pool-level and trade-level
    qshare = Counter((k[0], k[1]) for k in pools)    # (window, quote vault) -> base vaults paired with it
    for k, pl in pools.items():
        if k not in info or len(pl.swaps) < 5:
            continue
        ven, band, size = info[k]
        cp = ven in CP
        ser = Series(pl, cp)
        if len(ser.legs) < 4:
            continue
        vlab = ven + ("" if cp else "~")
        fit = cp_consistency(pl) if cp else None
        why = None
        if size < min_pool_usd:
            why = "pool < $%.0f" % min_pool_usd
        elif qshare[(k[0], k[1])] > 1:
            why = "shared quote acct"
        elif cp and fit is not None and fit < min_fit:
            why = "vaults not CP (fit < %.0f%%)" % (100 * min_fit)
        elif cp and (fit is None or not 0.5 <= (exec_vs_vault(pl) or 0) <= 2.0):
            why = "exec != vault px"
        pf = pool_fee(pl) if cp else None
        fee = max(FEE_SIDE.get(ven, FEE_DEFAULT), pf or 0.0)
        fixed_q = fixed_sol * 10 ** pl.qdec if pl.qmint == SOL else fixed_sol * sol_usd * 10 ** pl.qdec
        for n, g, pred in clock_fires(ser):
            lb = _band(pred, LEG_BANDS)
            if lb is None:
                continue
            big = lb in ("4-5%", "5%+")
            if why:
                if big:
                    excl[vlab][why] += 1
                continue
            row = {"ven": vlab, "band": band, "leg": lb, "g": g, "pool": k, "n": n, "pred": pred,
                   "half": half_of[pl.win], "res": {}, "x": {}, "fit": fit}
            for h in HOLDS:
                for fr in FRACS:
                    t = trade(ser, n, h, fr, fee, fixed_q, wend[pl.win])
                    if t is None:
                        continue
                    if t[0] == "x":
                        row["x"][(h, fr)] = t[1]
                    else:
                        row["res"][(h, fr)] = (t[0], usd_q(pl, t[1]), t[2])
            if big:
                xr = row["x"].get((3, 0.005))
                excl[vlab][xr or "kept"] += 1
            if dump and vlab == dump:
                row["pl"], row["ser"] = pl, ser
            rows.append(row)
    p("\n(B) clock fires per day (4 evenly spaced up legs, by predicted leg), venue x pool size; '~' = concentrated "
      "venue, approximate")
    cnt = defaultdict(Counter)
    for r in rows:
        cnt[(r["ven"], r["band"])][r["leg"]] += 1
    p("%-28s %-10s %8s %8s %8s %8s %7s" % ("venue", "size", "2-3%", "3-4%", "4-5%", "5%+", "pools"))
    order = sorted(cnt, key=lambda k: -sum(cnt[k].values()))
    for k in order[:40]:
        pls = len({r["pool"] for r in rows if (r["ven"], r["band"]) == k})
        p("%-28s %-10s %8.0f %8.0f %8.0f %8.0f %7d" % (k[0], k[1], *[cnt[k][lab] * scale for *_x, lab in LEG_BANDS],
                                                       pls))

    def block(sel, title):
        if not sel:
            return
        p("\n" + title)
        p("  %-5s %-5s %5s %5s %8s %8s %8s %5s %6s %9s %9s %9s %7s %13s" % (
            "hold", "size", "n", "pools", "mean", "clip100", "median", ">100%", "win", "$/trade", "rule$/d",
            "oracle$/d", "nxtUp", "half A / B mean"))
        for h in HOLDS:
            for fr in FRACS:
                xs = [r["res"][(h, fr)] for r in sel if (h, fr) in r["res"]]
                if not xs:
                    continue
                rets = [x[0] for x in xs]
                usd = [x[1] for x in xs]
                nx = [x[2] for x in xs]
                ha = [r["res"][(h, fr)][0] for r in sel if (h, fr) in r["res"] and r["half"] == 0]
                hb = [r["res"][(h, fr)][0] for r in sel if (h, fr) in r["res"] and r["half"] == 1]
                clip = [max(-1.0, min(1.0, x)) for x in rets]
                p("  %-5d %-5s %5d %5d %+7.2f%% %+7.2f%% %+7.2f%% %5d %5.0f%% %9.2f %9.0f %9.0f %6.0f%% %+6.2f / %+6.2f" % (
                    h, "%.1f%%" % (100 * fr), len(xs), len({r["pool"] for r in sel if (h, fr) in r["res"]}),
                    100 * statistics.mean(rets), 100 * statistics.mean(clip), 100 * statistics.median(rets),
                    sum(x > 1.0 for x in rets),
                    100 * sum(x > 0 for x in rets) / len(rets), statistics.mean(usd), sum(usd) * scale,
                    sum(max(0, u) for u in usd) * scale, 100 * sum(v > 0 for v in nx) / len(nx),
                    100 * statistics.mean(ha) if ha else float("nan"),
                    100 * statistics.mean(hb) if hb else float("nan")))

    p("\n(B2) data checks on 4%%+ fires (hold 3, 0.5%%): kept vs dropped. 'stale entry/exit' = the pool's next "
      "recorded vault change starts from balances we never saw (an unrecorded tx in between, so the reserves we "
      "would trade on were wrong); 'non-swap jump' = a non-swap vault change moved the vault ratio > 1%% in the "
      "hold; 'vaults not CP' = under %.0f%% of the pool's swaps fit constant-product maths on the vault balances "
      "(the vaults hold more than the AMM reserves, e.g. RayV4 pnl/OpenBook amounts); 'shared quote acct' = the "
      "quote account is paired with more than one token account in the window, so it is not one pool's vault (12-08: "
      "every top RayV4 trade was one SOL account, EvZUi5z..., paired with many tokens at fixed exec prices); "
      "'exec != vault px' = a CP pool whose swaps' median exec price is not within 0.5-2x the vault price, or too "
      "few swaps to check" % (100 * min_fit))
    reasons = sorted({r for c in excl.values() for r in c}, key=lambda r: (r != "kept", r))
    p("%-28s %s" % ("venue", " ".join("%14s" % r[:14] for r in reasons)))
    for ven, c in sorted(excl.items(), key=lambda kv: -sum(kv[1].values()))[:15]:
        p("%-28s %s" % (ven, " ".join("%14d" % c.get(r, 0) for r in reasons)))

    p("\n(C) trades: entry front of N+1 at the end-of-N reserves, exit end of N+h on real reserves, net of fee per "
      "side, impact and %.4f SOL fixed; $/d = per sampled slot x slots/day" % fixed_sol)
    for lab in ("5%+", "4-5%", "3-4%"):
        block([r for r in rows if r["leg"] == lab], "== ALL venues, predicted leg %s ==" % lab)
    vens = Counter(r["ven"] for r in rows if r["leg"] in ("5%+", "4-5%"))
    for ven, n in vens.most_common(8):
        if n < 5:
            continue
        block([r for r in rows if r["ven"] == ven and r["leg"] in ("5%+", "4-5%")], "== %s, predicted leg 4%%+ ==" % ven)
        for _lo, _hi, lab in SIZE_BANDS:
            sel = [r for r in rows if r["ven"] == ven and r["leg"] in ("5%+", "4-5%") and r["band"] == lab]
            if len(sel) >= 10:
                block(sel, "   %s %s, 4%%+" % (ven, lab))
    p("\ncaveats: one-off sample of %d windows; pools that only appear inside a window have no history before it; "
      "concentrated venues ('~') use execution prices and a lower-bound impact; LP fee is measured only where the "
      "fee stays in the vault (protocol/creator fees paid out are not seen, so the venue table is the floor); 'netted' = "
      "share of buy-direction vault changes implying > 3%% fee, i.e. a buy and a sell of the same pool in one tx "
      "(a wash pattern) or a multi-hop through it; those are left out of the LP fee. 'clip100' = mean with each "
      "return clipped to -100..+100%%; '>100%%' = trades above +100%% (check them with --dump)."
      % len(wins))
    if dump:
        dump_trades([r for r in rows if r["ven"] == dump and r["leg"] in ("4-5%", "5%+")], dump, dump_n, dump_hold,
                    dump_frac, usd_q, p, sig_rpc, sig_max)


def _sigs(rpc, slot, cache):
    if slot not in cache:
        try:
            out = rpc.call("getBlock", [slot, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                               "transactionDetails": "signatures", "rewards": False,
                                               "commitment": "finalized"}])
            cache[slot] = (out.get("result") or {}).get("signatures") or []
        except (RuntimeError, SystemExit, urllib.error.HTTPError) as e:  # noqa: PERF203
            cache[slot] = []
            print("sig fetch %d failed: %s" % (slot, e), file=sys.stderr)
    return cache[slot]


def dump_trades(sel, ven, n_top, hold, frac, usd_q, p, rpc=None, sig_max=300):
    """Print the top n_top trades by return (kept), the top dropped by the data checks, and n_top//2 random kept
    ones, each with the pool, the 4 legs, and every recorded vault change from the first leg to the exit: slot,
    tx index (and signature with --sigs), kind (BUY/SELL swap with amounts, exec price, implied fee; other = not a
    swap of this pool; GAP = pre balances differ from what we last saw), reserves and vault price."""
    key = (hold, frac)
    kept = sorted([r for r in sel if key in r["res"]], key=lambda r: -r["res"][key][0])
    dropped = [r for r in sel if key in r["x"]]
    rnd = random.Random(7).sample(kept, min(len(kept), n_top // 2))
    cache = {}
    p("\n(D) dump: %s 4%%+ trades at hold %d, size %.1f%%: %d kept, %d dropped by the data checks" % (
        ven, hold, 100 * frac, len(kept), len(dropped)))
    for title, lst in (("top kept", kept[:n_top]), ("dropped", dropped[:n_top // 2]), ("random kept", rnd)):
        p("\n--- %s ---" % title)
        for r in lst:
            pl, ser = r["pl"], r["ser"]
            n, g = r["n"], r["g"]
            res = r["res"].get(key)
            legs = [lg for lg in ser.legs if lg[0] <= n][-4:]
            first = legs[0][0] if legs else n - 4 * g
            p("\npool quote vault %s  base vault %s  base mint %s  (%s, quote %s)  window %d" % (
                pl.vq, pl.vb, pl.bmint, r["band"], QUOTE.get(pl.qmint, pl.qmint), pl.win))
            p("  N %d g %d predicted leg %.1f%%  legs %s  CP fit %s  -> %s" % (
                n, g, 100 * r["pred"], ", ".join("%d %+.1f%%" % (lg[0], 100 * lg[1] * lg[2]) for lg in legs),
                "-" if r["fit"] is None else "%.0f%%" % (100 * r["fit"]),
                ("ret %+.2f%% ($%.2f)" % (100 * res[0], res[1])) if res else "dropped: " + r["x"][key]))
            sw = {(x[0], x[1]): x for x in pl.swaps}
            marks = [(n, "---- end of N %d: entry (front of N+1) on the state above ----" % n),
                     (n + hold, "---- end of N+%d %d: exit on the state above ----" % (hold, n + hold))]
            for b in pl.bal:
                if not (first - 1 <= b[0] <= n + hold + 1) or b[2] is None or b[3] is None:
                    continue
                while marks and b[0] > marks[0][0]:
                    p("    " + marks.pop(0)[1])
                x = sw.get((b[0], b[1]))
                if x:
                    exe = x[3] / x[4] if x[4] else 0
                    kind = "%s q %.6g b(raw) %.6g exec %.4g" % ("BUY " if x[2] > 0 else "SELL", x[3] / 10 ** pl.qdec,
                                                          x[4], exe)
                else:
                    kind = "other"
                sig = ""
                if rpc is not None and b[1] >= 0 and (b[0] in cache or len(cache) < sig_max):
                    ss = _sigs(rpc, b[0], cache)
                    sig = " https://solscan.io/tx/" + (ss[b[1]] if b[1] < len(ss) else "?")
                p("    %d #%-4d %-4s %-52s q %.6g b(raw) %.6g vault px %.4g%s" % (
                    b[0], b[1], "GAP" if b[4] else "", kind, b[2] / 10 ** pl.qdec, b[3], b[2] / b[3] if b[3] else 0,
                    sig))
            for _s, m in marks:
                p("    " + m)


def sol_price():
    try:
        with urllib.request.urlopen(urllib.request.Request(
                "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
                headers={"User-Agent": "washscan-research"}), timeout=15) as r:
            return float(json.loads(r.read())["solana"]["usd"])
    except Exception as e:  # noqa: BLE001
        print("SOL price fetch failed (%s); pass --sol-usd" % e, file=sys.stderr)
        return 0.0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--windows", type=int, default=10)
    ap.add_argument("--window-slots", type=int, default=300)
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--threads", type=int, default=2, help="threads per worker process")
    ap.add_argument("--procs", type=int, default=max(1, (os.cpu_count() or 1)), help="worker processes")
    ap.add_argument("--out", default="ws.jsonl")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--max-credits", type=int, default=3300)
    ap.add_argument("--max-errors", type=int, default=20)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--key-env", default="HELIUS_API_KEY", help="env var holding the Helius key (never on the CLI)")
    ap.add_argument("--report", metavar="JSONL")
    ap.add_argument("--sol-usd", type=float, default=0, help="SOL price (default: CoinGecko now)")
    ap.add_argument("--fixed-sol", type=float, default=0.0025)
    ap.add_argument("--min-pool-usd", type=float, default=1000.0, help="trades only in pools >= this (2 x quote)")
    ap.add_argument("--min-fit", type=float, default=0.5, help="CP pools: min share of swaps fitting CP maths")
    ap.add_argument("--dump", metavar="VENUE", help="print trades of this venue label (e.g. RayV4, DLMM~)")
    ap.add_argument("--dump-n", type=int, default=12)
    ap.add_argument("--dump-hold", type=int, default=3)
    ap.add_argument("--dump-frac", type=float, default=0.005)
    ap.add_argument("--sigs", action="store_true", help="look up tx signatures for the dump (1 credit per block)")
    ap.add_argument("--sig-max", type=int, default=300, help="max blocks fetched for --sigs")
    a = ap.parse_args(argv)
    if a.report:
        sol_usd = a.sol_usd or sol_price()
        if not sol_usd:
            return 2
        rpc = None
        if a.sigs:
            key = os.environ.get(a.key_env)
            if not key:
                print("--sigs needs %s in env" % a.key_env, file=sys.stderr)
                return 2
            rpc = Rpc(HELIUS + key, a.sig_max + 50)
        report(a.report, sol_usd, a.fixed_sol, min_pool_usd=a.min_pool_usd, min_fit=a.min_fit, dump=a.dump,
               dump_n=a.dump_n, dump_hold=a.dump_hold, dump_frac=a.dump_frac, sig_rpc=rpc, sig_max=a.sig_max)
        if rpc is not None:
            print("sig credits used %d" % rpc.credits, file=sys.stderr)
        return 0
    return fetch(a)


if __name__ == "__main__":
    sys.exit(main())
