"""Measure landed atomic arbitrage on Solana from a sample of recent blocks (research, read only).

Stdlib only, python3.9+ (macOS python3 is fine). Main Helius key only (never the backup), read from the
HELIUS_API_KEY env variable so it never shows on a command line. getBlock costs 1 Helius credit per block.

    read -s HELIUS_API_KEY && export HELIUS_API_KEY
    python3 research/solarb/scan_blocks.py --blocks 400 --hours 24 --out solarb.jsonl > solarb.log 2>&1 &
    tail -n 5 solarb.log                                  # progress
    python3 research/solarb/scan_blocks.py --summarize solarb.jsonl > solarb.out   # report (also printed at the end)

What counts as an atomic arb (successful tx only):
  * the fee payer's net balance changed in at most ONE asset (native SOL + wSOL are one asset "SOL"); every
    other token the payer owns ends where it started, so the trade closed a cycle inside the tx;
  * at least 4 token accounts NOT owned by the payer changed (>= 2 swap legs through pools), in >= 2 mints.
  net = the payer's change in that asset after the tx fee and any Jito tip (what the bot kept).
  gross = net + fee + Jito tip.  Profit paid to a different wallet than the fee payer is missed (undercount),
  and a user's own cyclic Jupiter route also counts (small).
Failed txs whose first program is a program seen running successful arbs are counted as failed arb attempts.
Vote txs are skipped. Per-arb lines (with signatures for spot checks) and per-block counters go to --out;
--resume skips blocks already in it.
"""
import argparse
import gzip
import json
import os
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict

HELIUS = "https://mainnet.helius-rpc.com/?api-key="
SOL = "So11111111111111111111111111111111111111112"
MINTS = {SOL: "SOL", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
         "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
         "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn": "JitoSOL", "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So": "mSOL",
         "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1": "bSOL", "jupSoLaHXQiZZTSfEWMTRRgpnyFm8f6sZdosWBjx93v": "jupSOL",
         "5oVNBeEEQvYi1cX3ir8Dx5n1P7pdxydbGF2X4TxVusJm": "INF", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN": "JUP",
         "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263": "BONK", "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm": "WIF",
         "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs": "ETH", "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij": "cbBTC",
         "jtojtomepa8beP8AuQc6eXt5FriJwfFMwQx2v2f9mCL": "JTO", "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R": "RAY",
         "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3": "PYTH"}
STABLE = {"USDC", "USDT"}
JITO_TIP = {"96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
            "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
            "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
            "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"}
VOTE = "Vote111111111111111111111111111111111111111"
INFRA = {"ComputeBudget111111111111111111111111111111", "11111111111111111111111111111111",
         "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
         "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL", "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
         "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo", VOTE}
DEX = {"675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8": "Raydium AMM v4",
       "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK": "Raydium CLMM",
       "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C": "Raydium CPMM",
       "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc": "Orca Whirlpool",
       "9W959DqEETiGZocYWCQPaJ6sBmUzgfxXfqGeTEdp3aQP": "Orca v2",
       "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo": "Meteora DLMM",
       "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB": "Meteora DAMM v1",
       "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG": "Meteora DAMM v2",
       "PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY": "Phoenix",
       "opnb2LAfJYbRMAHHvqjCwQxanZn7ReEHp1k81EohpZb": "OpenBook v2",
       "srmqPvymJeFKQ4zGQed1GFppgkRHL9kaELCbyksJtPX": "OpenBook v1",
       "2wT8Yq49kHgDzXuPxZSaeLaH1qbmGXtEyPy64bL7aD3c": "Lifinity v2",
       "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA": "PumpSwap",
       "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P": "pump.fun curve",
       "SoLFiHG9TfgtdUXUjWAxi3LtvYuFyDLVhBWxdMZxyCe": "SolFi",
       "obriQD1zbpyLz95G5n7nJe6a4DPjpFwa5XYPoNm113y": "Obric v2",
       "SSwpkEEcbUqx4vtoEByFjSkhKdCT862DNVb52nZg1UZ": "Saber",
       "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4": "Jupiter v6 (aggregator)"}


# ---------------------------------------------------------------- RPC

class Rpc:
    def __init__(self, url, max_credits):
        self.url, self.max_credits, self.credits = url, max_credits, 0

    def call(self, method, params, tries=6):
        if self.credits >= self.max_credits:
            raise SystemExit("credit cap reached (%d)" % self.max_credits)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        for i in range(tries):
            self.credits += 1
            req = urllib.request.Request(self.url, data=body, headers={
                "Content-Type": "application/json", "Accept-Encoding": "gzip", "User-Agent": "solarb-research"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    raw = r.read()
                    if r.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                out = json.loads(raw)
                return out
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (i + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(2 * (i + 1))
        raise RuntimeError("%s failed after %d tries" % (method, tries))


SKIP_CODES = {-32007, -32009, -32004}  # slot skipped / missing in long-term storage / block not available


def fetch_block(rpc, slot):
    """(block, None) on success, (None, error dict) on an RPC error. maxSupportedTransactionVersion must be
    >= 1: with 0 every block holding a v1 tx comes back as an error (same rule as the repo's other Helius calls)."""
    out = rpc.call("getBlock", [slot, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                       "transactionDetails": "full", "rewards": False,
                                       "commitment": "finalized"}])
    if "error" in out:
        return None, out["error"]
    return out.get("result"), None


# ---------------------------------------------------------------- classification

def _keys(tx):
    keys = list(tx["transaction"]["message"]["accountKeys"])
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return keys + list(la.get("writable") or []) + list(la.get("readonly") or [])


def _programs(tx, keys):
    msg = tx["transaction"]["message"]
    top = [keys[ix["programIdIndex"]] for ix in msg.get("instructions", [])]
    inner = []
    for grp in (tx["meta"].get("innerInstructions") or []):
        for ix in grp.get("instructions", []):
            inner.append(keys[ix["programIdIndex"]])
    return top, inner


def _first_program(top):
    for p in top:
        if p not in INFRA:
            return p
    return top[0] if top else ""


def _token_deltas(meta):
    """{account_index: (owner, mint, decimals, delta_raw)} for token accounts whose balance changed."""
    pre = {b["accountIndex"]: b for b in (meta.get("preTokenBalances") or [])}
    post = {b["accountIndex"]: b for b in (meta.get("postTokenBalances") or [])}
    out = {}
    for ix in set(pre) | set(post):
        a, b = pre.get(ix), post.get(ix)
        ref = b or a
        amt_a = int(a["uiTokenAmount"]["amount"]) if a else 0
        amt_b = int(b["uiTokenAmount"]["amount"]) if b else 0
        if amt_a != amt_b:
            out[ix] = (ref.get("owner", ""), ref["mint"], int(ref["uiTokenAmount"]["decimals"]), amt_b - amt_a)
    return out


def classify(tx):
    """Returns ('vote'|'fail'|'other'|'arb', info dict)."""
    meta = tx.get("meta")
    if not meta:
        return "other", {}
    keys = _keys(tx)
    top, inner = _programs(tx, keys)
    if VOTE in top:
        return "vote", {}
    first = _first_program(top)
    if meta.get("err") is not None:
        return "fail", {"prog": first, "payer": keys[0]}
    payer = keys[0]
    fee = int(meta.get("fee", 0))
    pre_l, post_l = meta["preBalances"], meta["postBalances"]
    tip = 0
    for i, k in enumerate(keys[:len(pre_l)]):
        if k in JITO_TIP:
            tip += max(0, post_l[i] - pre_l[i])
    tdel = _token_deltas(meta)
    payer_assets = defaultdict(int)   # mint -> raw delta (SOL in lamports, wSOL folded in)
    decs = {SOL: 9}
    payer_assets[SOL] += post_l[0] - pre_l[0]
    other_accts, other_mints = 0, set()
    for ix, (owner, mint, dec, d) in tdel.items():
        if owner == payer:
            payer_assets[mint] += d
            decs[mint] = dec
        else:
            other_accts += 1
            other_mints.add(mint)
    nonzero = {m: d for m, d in payer_assets.items() if d != 0}
    if other_accts < 4 or len(other_mints) < 2:
        return "other", {}
    non_sol = [m for m in nonzero if m != SOL]
    if len(non_sol) > 1:
        return "other", {}
    if len(non_sol) == 1:
        asset = non_sol[0]
        # SOL may only have moved by fee + tip (+ small rent) when profit is taken in another token
        sol_move = nonzero.get(SOL, 0)
        if sol_move < -(fee + tip + 3_000_000) or sol_move > 0:
            return "other", {}
        net_raw = nonzero[asset]
    else:
        asset, net_raw, sol_move = SOL, nonzero.get(SOL, 0), 0
    progs = set(top) | set(inner)
    return "arb", {
        "prog": first, "payer": payer, "asset": MINTS.get(asset, asset), "net_raw": net_raw,
        "dec": decs.get(asset, 0), "fee": fee, "tip": tip, "sol_extra": sol_move,
        "legs": other_accts // 2, "mints": sorted(MINTS.get(m, m[:6]) for m in other_mints),
        "dex": sorted(DEX[p] for p in progs if p in DEX),
        "unk": sorted(p for p in progs if p not in DEX and p not in INFRA and p != first),
        "sig": tx["transaction"]["signatures"][0]}


def scan_block(block, slot):
    counts = Counter()
    fail_by_prog, fail_payers = Counter(), Counter()
    arbs = []
    for tx in block.get("transactions", []):
        try:
            kind, info = classify(tx)
        except (KeyError, IndexError, TypeError, ValueError) as e:
            kind, info = "parse_err", {}
            if counts["parse_err"] == 0:
                print("parse error %r on tx version %s; message keys %s" % (
                    e, tx.get("version"), sorted((tx.get("transaction") or {}).get("message", {}).keys())),
                    file=sys.stderr, flush=True)
        counts[kind] += 1
        if kind == "fail":
            fail_by_prog[info["prog"]] += 1
            fail_payers[info["payer"]] += 1
        elif kind == "arb":
            info["slot"] = slot
            info["t"] = block.get("blockTime")
            arbs.append(info)
    rec = {"type": "block", "slot": slot, "t": block.get("blockTime"), "n": dict(counts),
           "fail_prog": dict(fail_by_prog), "fail_payer": {k: v for k, v in fail_payers.items() if v >= 2}}
    return rec, arbs


# ---------------------------------------------------------------- report

def _q(xs, p):
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]


def usd(a, sol_usd):
    """Net USD after fee + tip. Profit in a stable also pays its SOL costs (sol_extra <= 0)."""
    v = a["net_raw"] / 10 ** a["dec"]
    if a["asset"] == "SOL":
        return v * sol_usd
    if a["asset"] in STABLE:
        return v + a.get("sol_extra", 0) / 1e9 * sol_usd
    return None  # other asset: no price here


def is_strict(a):
    """A closed cycle that starts and ends in SOL/USDC/USDT through >= 2 pool legs: the cycle asset's own pool
    vaults must have moved too. Drops game / token-2022 / keeper txs that only pass the loose rule."""
    return a["asset"] in ("SOL", "USDC", "USDT") and a["asset"] in a["mints"] and a["legs"] >= 2


def summarize(path, sol_usd, out=sys.stdout, strict=True):
    blocks, arbs = [], []
    with open(path) as f:
        for line in f:
            r = json.loads(line)
            (blocks if r.get("type") == "block" else arbs).append(r)
    if not blocks:
        print("no blocks in", path, file=out)
        return
    p = lambda *a: print(*a, file=out)
    tot = Counter()
    for b in blocks:
        tot.update(b["n"])
    ts = [b["t"] for b in blocks if b.get("t")]
    slots = [b["slot"] for b in blocks]
    span_s = (max(ts) - min(ts)) if len(ts) > 1 else 0
    slot_s = span_s / max(1, max(slots) - min(slots)) if span_s else 0.4
    blocks_day = 86400 / slot_s if slot_s else 216000
    nb = len(blocks)
    p("=== Solana atomic arb scan: %d blocks, slots %d..%d, %s .. %s UTC (%.1f h), %.3f s/slot, SOL $%.2f ===" % (
        nb, min(slots), max(slots), time.strftime("%m-%d %H:%M", time.gmtime(min(ts))) if ts else "?",
        time.strftime("%m-%d %H:%M", time.gmtime(max(ts))) if ts else "?", span_s / 3600, slot_s, sol_usd))
    nonvote = tot["fail"] + tot["other"] + tot["arb"]
    p("non-vote txs %d (%.0f/block): successful arbs %d (%.2f%%), failed txs %d (%.1f%% of non-vote)" % (
        nonvote, nonvote / nb, tot["arb"], 100 * tot["arb"] / max(1, nonvote), tot["fail"],
        100 * tot["fail"] / max(1, nonvote)))
    fail_all = Counter()
    for b in blocks:
        fail_all.update(b.get("fail_prog", {}))
    p("top programs by FAILED txs (spam / lost races), share of all failed:")
    for k, v in fail_all.most_common(10):
        p("  %-44s %7d  %5.1f%%  %s" % (k, v, 100 * v / max(1, tot["fail"]), DEX.get(k, "")))
    if strict and arbs:
        kept = [a for a in arbs if is_strict(a)]
        dropped = Counter(a["prog"] for a in arbs if not is_strict(a))
        p("STRICT filter (cycle starts+ends in SOL/USDC/USDT, that asset's pools moved, >= 2 legs): kept %d of %d "
          "loose matches; top dropped first-programs: %s" % (
              len(kept), len(arbs), ", ".join("%s..%s %d" % (k[:4], k[-3:], v) for k, v in dropped.most_common(6))))
        arbs = kept
    if not arbs:
        return
    for a in arbs:
        a["usd"] = usd(a, sol_usd)
        a["fee_usd"] = a["fee"] / 1e9 * sol_usd
        a["tip_usd"] = a["tip"] / 1e9 * sol_usd
        a["gross_usd"] = None if a["usd"] is None else a["usd"] + a["fee_usd"] + a["tip_usd"]
    priced = [a for a in arbs if a["usd"] is not None]
    per_block = len(arbs) / nb
    nets = [a["usd"] for a in priced]
    gross = [a["gross_usd"] for a in priced]
    p("\n-- frequency")
    p("arbs/block %.2f  ->  ~%.0f arbs/day (at %.0f blocks/day)" % (per_block, per_block * blocks_day, blocks_day))
    p("\n-- profit per arb (USD, priced arbs n=%d; %d in other tokens unpriced)" % (len(priced), len(arbs) - len(priced)))
    for name, xs in (("net (kept)", nets), ("gross", gross), ("tx fee", [a["fee_usd"] for a in priced]),
                     ("jito tip", [a["tip_usd"] for a in priced])):
        p("%-11s mean %8.3f  p10 %8.4f  p25 %8.4f  med %8.4f  p75 %8.4f  p90 %8.3f  p99 %9.2f  max %10.2f  sum %10.2f" % (
            name, statistics.mean(xs), _q(xs, .1), _q(xs, .25), _q(xs, .5), _q(xs, .75), _q(xs, .9), _q(xs, .99),
            max(xs), sum(xs)))
    tipped = [a for a in priced if a["tip"] > 0]
    sg = sum(gross)
    p("arbs paying a Jito tip: %.0f%%; tips+fees = %.0f%% of gross; net<0 in %.0f%% of arbs" % (
        100 * len(tipped) / len(priced), 100 * (sg - sum(nets)) / sg if sg else 0,
        100 * sum(1 for x in nets if x < 0) / len(nets)))
    scale = blocks_day / nb
    p("extrapolated per day: net $%.0f, gross $%.0f, tips $%.0f, fees $%.0f" % (
        sum(nets) * scale, sg * scale, sum(a["tip_usd"] for a in priced) * scale,
        sum(a["fee_usd"] for a in priced) * scale))
    p("\n-- net profit size buckets (share of count / of total net $)")
    edges = [-1e18, 0, 0.01, 0.1, 1, 10, 100, 1000, 1e18]
    labels = ["<0", "0-1c", "1-10c", "$0.1-1", "$1-10", "$10-100", "$100-1k", ">$1k"]
    sn = sum(x for x in nets if x > 0) or 1
    for lo, hi, lab in zip(edges, edges[1:], labels):
        xs = [x for x in nets if lo <= x < hi]
        p("  %-8s %6d  %5.1f%%   $%10.2f  %5.1f%%" % (lab, len(xs), 100 * len(xs) / len(nets), sum(xs),
                                                     100 * sum(xs) / sn))
    p("\n-- profit asset")
    for k, v in Counter(a["asset"] for a in arbs).most_common(8):
        p("  %-12s %6d" % (k[:12], v))
    p("\n-- who captures it: top fee payers by net $ (share of total net)")
    by_payer = defaultdict(lambda: [0, 0.0, 0.0])
    by_prog = defaultdict(lambda: [0, 0.0, set()])
    for a in priced:
        r = by_payer[a["payer"]]; r[0] += 1; r[1] += a["usd"]; r[2] += a["tip_usd"]
        q = by_prog[a["prog"]]; q[0] += 1; q[1] += a["usd"]; q[2].add(a["payer"])
    tn = sum(nets) or 1
    rows = sorted(by_payer.items(), key=lambda kv: -kv[1][1])
    for k, (n, s, t) in rows[:15]:
        p("  %-44s arbs %5d  net $%9.2f  %5.1f%%  tips $%8.2f" % (k, n, s, 100 * s / tn, t))
    shares = [r[1][1] / tn for r in rows]
    p("  distinct payers %d; top1 %.0f%%, top5 %.0f%%, top10 %.0f%%, top20 %.0f%% of net" % (
        len(rows), 100 * sum(shares[:1]), 100 * sum(shares[:5]), 100 * sum(shares[:10]), 100 * sum(shares[:20])))
    p("\n-- bot programs (first program called) by net $")
    fail_prog = Counter()
    for b in blocks:
        fail_prog.update(b.get("fail_prog", {}))
    for k, (n, s, payers) in sorted(by_prog.items(), key=lambda kv: -kv[1][1])[:12]:
        p("  %-44s arbs %5d  net $%9.2f  payers %4d  failed txs %6d  (fail/success %.1f)" % (
            k, n, s, len(payers), fail_prog.get(k, 0), fail_prog.get(k, 0) / n))
    arb_progs = set(by_prog) - set(DEX)
    fa = sum(fail_prog.get(k, 0) for k in arb_progs)
    p("failed txs from arb bot programs (excl. DEX/aggregator ids): %d = %.1f per successful arb; %.0f%% of all failed txs" % (
        fa, fa / len(arbs), 100 * fa / max(1, tot["fail"])))
    p("\n-- venues touched by arbs (an arb can touch several)")
    dc = Counter(d for a in arbs for d in a["dex"])
    for k, v in dc.most_common(20):
        p("  %-26s %6d  %5.1f%%" % (k, v, 100 * v / len(arbs)))
    p("  arbs touching no listed venue: %d" % sum(1 for a in arbs if not a["dex"]))
    uc = Counter(u for a in arbs for u in a["unk"])
    p("  top unlisted programs inside arbs (prop AMMs etc., look up on solscan):")
    for k, v in uc.most_common(12):
        p("    %-44s %6d" % (k, v))
    p("\n-- legs (pools) per arb")
    for k, v in sorted(Counter(min(a["legs"], 6) for a in arbs).items()):
        p("  %s%-3d %6d" % (">=" if k == 6 else "  ", k, v))
    p("\n-- mints in the cycle (top 15 sets) with mean net $")
    ms = defaultdict(list)
    for a in priced:
        ms[" ".join(a["mints"][:5])].append(a["usd"])
    for k, xs in sorted(ms.items(), key=lambda kv: -len(kv[1]))[:15]:
        p("  %-50s n %5d  mean $%7.3f  sum $%8.2f" % (k[:50], len(xs), statistics.mean(xs), sum(xs)))
    p("\n-- WHERE IT STILL SHOWS UP: per cycle (mint set) and per venue combo, by net $")
    p("   few bots + positive median = under-covered; many bots or 1 bot >80% = contested")
    for label, keyf in (("mint set", lambda a: " ".join(a["mints"][:5])),
                        ("venue combo", lambda a: "+".join(sorted(set(a["dex"]))) or "(unlisted venues only)")):
        groups = defaultdict(list)
        for a in priced:
            groups[keyf(a)].append(a)
        p("  by %s:" % label)
        p("    %-46s %5s %9s %8s %8s %5s %6s" % ("", "n", "sum$", "med$", "p90$", "bots", "top%"))
        for k, xs in sorted(groups.items(), key=lambda kv: -sum(a["usd"] for a in kv[1]))[:20]:
            nets = [a["usd"] for a in xs]
            payer_sum = defaultdict(float)
            for a in xs:
                payer_sum[a["payer"]] += a["usd"]
            pos = sum(v for v in payer_sum.values() if v > 0) or 1
            top = max(payer_sum.values()) / pos if payer_sum else 0
            p("    %-46s %5d %9.2f %8.4f %8.3f %5d %5.0f%%" % (
                k[:46], len(xs), sum(nets), _q(nets, .5), _q(nets, .9), len(payer_sum), 100 * max(0, top)))
    p("\n-- top 10 arbs (spot-check on solscan)")
    for a in sorted(priced, key=lambda a: -a["usd"])[:10]:
        p("  $%9.2f  %-6s legs %d  %s  %s" % (a["usd"], a["asset"][:6], a["legs"], ",".join(a["dex"])[:40], a["sig"]))


def sol_price():
    try:
        with urllib.request.urlopen(urllib.request.Request(
                "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
                headers={"User-Agent": "solarb-research"}), timeout=15) as r:
            return float(json.loads(r.read())["solana"]["usd"])
    except Exception as e:  # noqa
        print("SOL price fetch failed (%s); pass --sol-usd" % e, file=sys.stderr)
        return 0.0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--blocks", type=int, default=400, help="blocks to sample (1 credit each)")
    ap.add_argument("--hours", type=float, default=24, help="spread the sample over the last N hours")
    ap.add_argument("--out", default="solarb.jsonl")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--max-credits", type=int, default=3000)
    ap.add_argument("--sol-usd", type=float, default=0, help="SOL price (default: CoinGecko now)")
    ap.add_argument("--summarize", metavar="JSONL", help="only print the report for an existing file")
    ap.add_argument("--loose", action="store_true", help="report every loose match (no strict cycle filter)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--max-errors", type=int, default=5, help="stop after this many non-skip RPC errors in a row")
    a = ap.parse_args(argv)
    sol_usd = a.sol_usd or sol_price()
    if a.summarize:
        summarize(a.summarize, sol_usd, strict=not a.loose)
        return 0
    key = os.environ.get("HELIUS_API_KEY")
    if not key:
        print("set HELIUS_API_KEY (main key): read -s HELIUS_API_KEY && export HELIUS_API_KEY", file=sys.stderr)
        return 2
    rpc = Rpc(HELIUS + key, a.max_credits)
    tip = rpc.call("getSlot", [{"commitment": "finalized"}])["result"]
    span = int(a.hours * 3600 / 0.4)
    rnd = random.Random(a.seed)
    step = max(1, span // max(1, a.blocks))
    targets = [tip - 50 - i * step - rnd.randrange(step) for i in range(a.blocks)]
    done = set()
    if a.resume and os.path.exists(a.out):
        with open(a.out) as f:
            for line in f:
                r = json.loads(line)
                if r.get("type") == "block":
                    done.add(r.get("target", r["slot"]))
    narb, errs_in_row = 0, 0
    t0 = time.time()
    with open(a.out, "a") as f:
        for i, target in enumerate(targets):
            if target in done:
                continue
            block, slot, err = None, target, None
            for off in range(4):  # skipped slots: try the next few
                block, err = fetch_block(rpc, target + off)
                if block:
                    slot = target + off
                    break
                if err and err.get("code") not in SKIP_CODES:
                    break  # a real error: don't burn credits on the next slots
            if not block:
                if err and err.get("code") not in SKIP_CODES:
                    errs_in_row += 1
                    print("getBlock %d error: %s" % (target, json.dumps(err)[:300]), flush=True)
                    if errs_in_row >= a.max_errors:
                        print("stopping: %d RPC errors in a row (credits used %d)" % (errs_in_row, rpc.credits),
                              flush=True)
                        return 1
                continue
            errs_in_row = 0
            rec, arbs = scan_block(block, slot)
            rec["target"] = target
            for x in arbs:
                f.write(json.dumps(x) + "\n")
            f.write(json.dumps(rec) + "\n")
            f.flush()
            narb += len(arbs)
            if i % 10 == 0:
                print("block %d/%d slot %d txs %d arbs %d (total %d) credits %d %.0fs" % (
                    i + 1, len(targets), slot, sum(rec["n"].values()), len(arbs), narb, rpc.credits,
                    time.time() - t0), flush=True)
    print("done: credits used %d" % rpc.credits, flush=True)
    summarize(a.out, sol_usd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
