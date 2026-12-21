#!/usr/bin/env python3
"""What the 'no bag' ride fires would have made if our buy had landed (12-20, Jerome: 'what those no bag curves would
have done with our strat if we'd landed them').

Read-only, box. Reads grad-ride.jsonl (garm_trade ride rows) since --hours ago. For every ride fire (no-bag AND
landed, the landed ones are the model check) it reads from chain:
  1. the pool: from the sniper's own rows (garm_shred_mig / garm_ride carry it), else derived from the mint (pump_amm
     canonical pool PDA, the one migrate_v2 creates; needs solders, on the box in ~/sv); then the pool's FIRST txs
     (asc from its creation) -> the migrate_v2 tx = migration blockTime / slot, opening reserves. (12-20 fix: the first
     copy paged the busy curve from the fire time and never reached the migration in 6 pages on 19 of 23 fires.)
  2. the pool's successful txs from the migration to +--to s (100 per page, stops past it) -> reserves after each tx;
  3. the pool account once -> boost (virtual quote, bytes 245..261).
Then prices our bag on that path exactly as research/gradfilter (vault + boost, pool fee --fee-bps, bag = tokens the
last S SOL of a standard curve buys, S = the trade row's rem_sol = what the completing buy cost at our WS push) and
walks the live exit: hold --hold s after the migration, SL --sl % only from --sl-delay s, trail --trail % once above
cost; fills AT the tripping read; minus --fixed SOL (tips + fees). Times are pool blockTimes (1 s), counted from the
migration tx, like the study (live starts the hold when it SEES the migration, ~0.4-1 s later).
Also prints +hold and +60 s marks with no exits, and for landed trades model net vs the real true_net_sol.

Credits: ~2-6 getTransactionsForAddress calls per curve (10 each) + 1 getMultipleAccounts. Results checkpointed in
gradlanded-cache.jsonl (per curve); a rerun skips curves already read (--refresh re-reads).
RPC from env RPC (set -a; . ~/.shredenv; set +a).

usage: gradlanded.py [grad-ride.jsonl] [--hours 12] [--hold 30] [--sl 15] [--sl-delay 2] [--trail 10]
                     [--fixed 0.004] [--fee-bps 125] [--to 65] [--max-pages 6] [--cap 4.0] [--refresh]
Fires whose remainder at the push was above --cap (12-20 shred-mode 6002 fires on a predicted buy: the curve was never
inside our window) are listed apart and left out of the sums (Jerome).
"""
import base64
import json
import os
import statistics
import sys
import time
import urllib.request

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
MIGRATE_V2 = bytes.fromhex("bbcb121fceedfe29")
I_MINT, I_CURVE, I_POOL = 2, 4, 10
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
VT0, VQ0, RT0 = 1_073_000_000.0, 30.0, 793_100_000.0
VT_END = VT0 - RT0
K = VT0 * VQ0
VQ_END = K / VT_END                     # ~115.0 virtual SOL at completion
REAL_END = VQ_END - VQ0                 # ~85.0 real SOL
CREDITS = [0]


def b58decode(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def rpc(method, params, credits=10):
    url = os.environ.get("RPC")
    if not url:
        raise SystemExit("RPC not set: run  set -a; . ~/.shredenv; set +a  first")
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json"})
    for i in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.loads(r.read())
            CREDITS[0] += credits
            if out.get("error"):
                print("  WARN %s: %s" % (method, str(out["error"])[:160]), file=sys.stderr)
                time.sleep(1 + i)
                continue
            return out.get("result")
        except Exception as exc:  # noqa: BLE001
            print("  WARN %s attempt %d: %s" % (method, i + 1, type(exc).__name__), file=sys.stderr)
            time.sleep(1 + i)
    return None


def gtfa(address, opts):
    o = {"transactionDetails": "full", "limit": 100, "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}
    o.update(opts)
    return rpc("getTransactionsForAddress", [address, o]) or {}


def keys_of(tx):
    msg = (tx.get("transaction") or {}).get("message") or {}
    return [a.get("pubkey") if isinstance(a, dict) else a for a in msg.get("accountKeys") or []]


def tok_amount(b):
    u = b.get("uiTokenAmount") or {}
    try:
        return int(u.get("amount") or 0) / 10 ** int(u.get("decimals") or 0)
    except (TypeError, ValueError):
        return float(u.get("uiAmount") or 0.0)


def pool_state(tx, pool, mint):
    bal = {}
    for b in (tx.get("meta") or {}).get("postTokenBalances") or []:
        k = (b.get("owner"), b.get("mint"))
        bal[k] = bal.get(k, 0.0) + tok_amount(b)
    b, q = bal.get((pool, mint)), bal.get((pool, WSOL))
    return (q, b) if b and q else None


def find_migrate(tx):
    msg = (tx.get("transaction") or {}).get("message") or {}
    ixs = list(msg.get("instructions") or [])
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        ixs += inner.get("instructions") or []
    for ix in ixs:
        if ix.get("programId") != PUMP or "data" not in ix:
            continue
        try:
            if b58decode(ix["data"])[:8] == MIGRATE_V2:
                return list(ix.get("accounts") or [])
        except ValueError:
            continue
    return None


def derive_pool(mint):
    """pump_amm canonical pool of a pump mint (= grad_crank.derive): ["pool", u16 0, pool_authority, mint, WSOL]."""
    try:
        from solders.pubkey import Pubkey
    except ImportError:
        return None
    k = Pubkey.from_string
    auth, _ = Pubkey.find_program_address([b"pool-authority", bytes(k(mint))], k(PUMP))
    pool, _ = Pubkey.find_program_address([b"pool", bytes(2), bytes(auth), bytes(k(mint)), bytes(k(WSOL))], k(PUMP_AMM))
    return str(pool)


def migration_from_pool(pool, mint):
    """The pool's first successful txs (asc from creation): the migrate_v2 that created it -> dict or (None, why)."""
    res = gtfa(pool, {"sortOrder": "asc", "limit": 20, "filters": {"status": "succeeded"}})
    data = res.get("data") or []
    if not data:
        return None, "pool %s has no txs (not migrated / wrong pool)" % pool[:8]
    first = None
    for tx in data:
        st = pool_state(tx, pool, mint)
        if not st:
            continue
        acc = find_migrate(tx)
        rec = {"pool": pool, "mint": mint, "mig_bt": tx.get("blockTime"), "mig_slot": tx.get("slot"),
               "mig_sig": ((tx.get("transaction") or {}).get("signatures") or [None])[0],
               "seed_sol": st[0], "seed_tok": st[1], "mig_src": "pool first txs"}
        if acc and len(acc) > I_POOL and acc[I_POOL] == pool:
            return rec, None
        if first is None:
            first = dict(rec, mig_src="pool first tx with reserves (no migrate_v2 ix seen)")
    return (first, None) if first else (None, "no pool tx with both reserves in its first %d" % len(data))


def migration(curve, t_from, max_pages):
    """First successful migrate_v2 of this curve at/after t_from: dict or None (+ reason)."""
    tok = None
    for _ in range(max_pages):
        o = {"sortOrder": "asc", "limit": 50, "filters": {"blockTime": {"gte": int(t_from)}, "status": "succeeded"}}
        if tok:
            o["paginationToken"] = tok
        res = gtfa(curve, o)
        for tx in res.get("data") or []:
            acc = find_migrate(tx)
            if not acc or len(acc) <= I_POOL or acc[I_CURVE] != curve:
                continue
            mint, pool = acc[I_MINT], acc[I_POOL]
            st = pool_state(tx, pool, mint)
            if not st:
                continue
            return {"pool": pool, "mint": mint, "mig_bt": tx.get("blockTime"), "mig_slot": tx.get("slot"),
                    "mig_sig": ((tx.get("transaction") or {}).get("signatures") or [None])[0],
                    "seed_sol": st[0], "seed_tok": st[1]}, None
        tok = res.get("paginationToken")
        if not tok:
            return None, "no migrate_v2 on the curve after the fire"
    return None, "no migrate_v2 within %d pages" % max_pages


def pool_reads(pool, mint, mig_bt, to_s, max_pages):
    rows, tok = [], None
    for _ in range(max_pages):
        o = {"sortOrder": "asc", "filters": {"blockTime": {"gte": int(mig_bt)}, "status": "succeeded"}}
        if tok:
            o["paginationToken"] = tok
        res = gtfa(pool, o)
        data = res.get("data") or []
        for tx in data:
            st = pool_state(tx, pool, mint)
            if st:
                rows.append([tx.get("blockTime"), tx.get("slot"), round(st[0], 6), round(st[1], 3)])
        tok = res.get("paginationToken")
        if not tok or not data or (data[-1].get("blockTime") or 0) > mig_bt + to_s:
            return rows, bool(data) and (data[-1].get("blockTime") or 0) > mig_bt + to_s
    return rows, False


def boost_of(pool):
    res = rpc("getMultipleAccounts", [[pool], {"encoding": "base64", "commitment": "confirmed"}], 1)
    v = ((res or {}).get("value") or [None])[0]
    raw = base64.b64decode(v["data"][0]) if v and v.get("data") else None
    return int.from_bytes(raw[245:261], "little", signed=True) / 1e9 if raw and len(raw) >= 261 else None


def curve_tokens(S, fee_bps=125.0):
    net = S / (1 + fee_bps / 1e4)
    vq_before = VQ_END - net
    return None if vq_before <= VQ0 else K / vq_before - VT_END


def ride_path(p, S, fee_bps):
    tok = curve_tokens(S)
    if not tok:
        return None
    seq = [(p["mig_bt"], p["seed_sol"], p["seed_tok"])] + [(r[0], r[2], r[3]) for r in p["reads"]]
    seq.sort(key=lambda x: x[0])
    boost = p.get("boost")
    if boost is None or boost < 0 or boost > 60:
        boost = max(0.0, REAL_END - p["seed_sol"])
    fee = fee_bps / 1e4
    return [(t - p["mig_bt"], min(q, (1 - fee) * (q + boost) * tok / (b + tok))) for t, q, b in seq]


def exit_rule(path, S, fixed, hold, sl, trail, sl_delay):
    """= research/gradfilter exit_rule (tp off)."""
    peak, last = None, None
    for t, v in path:
        if t > hold:
            break
        last = v
        if sl and t >= sl_delay and v <= S * (1 - sl / 100.0):
            return v - S - fixed, "sl"
        if trail and peak is not None and peak > S and v <= peak * (1 - trail / 100.0):
            return v - S - fixed, "trail"
        peak = v if peak is None else max(peak, v)
    return (last - S - fixed, "hold") if last is not None else (None, None)


def mark(path, t_mark):
    c = [v for t, v in path if t <= t_mark]
    return c[-1] if c else None


def err_code(err):
    if not err:
        return None
    try:
        ie = err.get("InstructionError")
        if ie and isinstance(ie[1], dict) and "Custom" in ie[1]:
            return ie[1]["Custom"]
        return json.dumps(ie[1] if ie else err)[:30]
    except Exception:  # noqa: BLE001
        return str(err)[:30]


def main(a):
    path = next((x for x in a if not x.startswith("--") and x.endswith(".jsonl")), "grad-ride.jsonl")

    def opt(k, d):
        return type(d)(a[a.index(k) + 1]) if k in a else d
    hours, hold, sl, sl_delay = opt("--hours", 12.0), opt("--hold", 30.0), opt("--sl", 15.0), opt("--sl-delay", 2.0)
    trail, fixed, fee_bps = opt("--trail", 10.0), opt("--fixed", 0.004), opt("--fee-bps", 125.0)
    to_s, max_pages, cap = opt("--to", 65.0), opt("--max-pages", 6), opt("--cap", 4.0)
    cache_path = os.path.join(os.path.dirname(os.path.abspath(path)), "gradlanded-cache.jsonl")
    cache = {}
    if os.path.exists(cache_path) and "--refresh" not in a:
        for line in open(cache_path):
            try:
                r = json.loads(line)
                if r.get("mig_bt"):          # failed reads are retried (the first copy cached 'no migrate_v2' rows)
                    cache[r["curve"]] = r
            except Exception:  # noqa: BLE001
                continue
    t_min = time.time() - hours * 3600
    trades, pools = [], {}
    for line in open(path):
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if r.get("kind") in ("garm_shred_mig", "garm_ride", "garm_ride_after") and r.get("curve") and r.get("pool"):
            pools.setdefault(r["curve"], (r["pool"], r.get("mint"), r["kind"]))
        if r.get("kind") != "garm_trade" or not r.get("ride"):
            continue
        t = r.get("t_wall") or r.get("ts") or r.get("t") or 0   # grad_arm rows carry wall time in "t"
        if t and t >= t_min and r.get("curve") and r.get("rem_sol") is not None:
            r["_t"] = t
            trades.append(r)
    print("== ride fires in the last %.0f h: %d   rule: hold %gs, SL %g%% from +%gs, trail %g%%, fixed %.4f SOL, "
          "pool fee %g bps (times = pool blockTime from the migration tx)" % (hours, len(trades), hold, sl, sl_delay,
                                                                              trail, fixed, fee_bps))
    groups = {"NO BAG (if we had landed)": [], "LANDED (model vs real)": []}
    outside = []
    src_n = {}
    for r in trades:
        curve, S = r["curve"], float(r["rem_sol"])
        landed_bag = bool(r.get("tokens"))
        if S > cap and not landed_bag:
            outside.append(r)
            continue
        p = cache.get(curve)
        if p is None:
            pool, mint, src = pools.get(curve, (None, r.get("mint"), None))
            mint = mint or r.get("mint")
            if not pool and mint:
                pool, src = derive_pool(mint), "derived from mint"
            if pool and mint:
                mig, why = migration_from_pool(pool, mint)
            else:
                mig, why = None, "no pool (no box row, no mint or no solders)"
            if not mig:     # last resort: page the curve itself (the first copy's way)
                mig2, why2 = migration(curve, r["_t"] - 15, max_pages)
                if mig2:
                    mig, why, src = mig2, None, "curve history"
                else:
                    why = "%s; curve: %s" % (why, why2)
            p = {"curve": curve, "why": why, "pool_src": src}
            if mig:
                p.update(mig)
                p["reads"], p["covered"] = pool_reads(mig["pool"], mig["mint"], mig["mig_bt"], to_s, max_pages)
                p["boost"] = boost_of(mig["pool"])
            tmp = cache_path + ".tmp"
            with open(tmp, "w") as fh:
                for x in list(cache.values()) + [p]:
                    fh.write(json.dumps(x) + "\n")
            os.replace(tmp, cache_path)
            cache[curve] = p
        src_n[p.get("pool_src") or "?"] = src_n.get(p.get("pool_src") or "?", 0) + 1
        tag = "LANDED (model vs real)" if landed_bag else "NO BAG (if we had landed)"
        row = {"r": r, "p": p, "S": S}
        if p.get("mig_bt"):
            pth = ride_path(p, S, fee_bps)
            if pth:
                row["net"], row["exit"] = exit_rule(pth, S, fixed, hold, sl, trail, sl_delay)
                vh, v60 = mark(pth, hold), mark(pth, 60)
                row["hold_pct"] = (vh - S - fixed) / S * 100 if vh is not None else None
                row["m60_pct"] = (v60 - S - fixed) / S * 100 if v60 is not None and p.get("covered") else None
                row["peak_pct"] = max(v for t, v in pth if t <= hold) / S * 100 - 100
                row["low_pct"] = min(v for t, v in pth if t <= hold) / S * 100 - 100
                row["open_pct"] = pth[0][1] / S * 100 - 100
        groups[tag].append(row)
    for tag, rows in groups.items():
        print("\n== %s: %d" % (tag, len(rows)))
        print("   time UTC        mint     rem SOL  err    lag  open%%  peak%%   low%%  exit   net SOL   net%%  "
              "+%ds%%  +60s%%%s" % (hold, "   REAL net" if tag.startswith("LANDED") else ""))
        nets = []
        for x in rows:
            r, p, S = x["r"], x["p"], x["S"]
            lag = (p["mig_slot"] - (r.get("slot") or 0)) if p.get("mig_slot") and r.get("slot") else None
            err = err_code(r.get("landed_err")) if r.get("landed_slot") else ("never" if not r.get("tokens") else "")
            head = "   %s %-8s %7.3f  %-6s %4s" % (time.strftime("%m-%d %H:%M:%S", time.gmtime(r["_t"])),
                                                 (r.get("mint") or "")[:8], S, str(err or ""), lag if lag is not None else "-")
            if x.get("net") is None:
                print(head + "  no path: %s" % (p.get("why") or "pool reads empty"))
                continue
            nets.append(x["net"])
            f = lambda v: ("%6.1f" % v) if v is not None else "     -"  # noqa: E731
            line = head + " %s %s %s  %-5s %8.4f %6.1f %s %s" % (
                f(x["open_pct"]), f(x["peak_pct"]), f(x["low_pct"]), x["exit"], x["net"], x["net"] / S * 100,
                f(x["hold_pct"]), f(x["m60_pct"]))
            if tag.startswith("LANDED"):
                rn = r.get("true_net_sol")
                line += "  %8s  %s" % (("%.4f" % rn) if rn is not None else "-", r.get("exit") or "")
            print(line)
        if nets:
            print("   SUM %.4f SOL over %d  mean %.4f  median %.4f  wins %d" % (
                sum(nets), len(nets), statistics.mean(nets), statistics.median(nets), sum(1 for n in nets if n > 0)))
        if tag.startswith("LANDED"):
            pair = [(x["net"], x["r"]["true_net_sol"]) for x in rows
                    if x.get("net") is not None and x["r"].get("true_net_sol") is not None]
            if pair:
                print("   model %.4f vs REAL %.4f SOL on the same %d trades (gap = model error incl. our late "
                      "migration sight)" % (sum(m for m, _ in pair), sum(t for _, t in pair), len(pair)))
    if outside:
        print("\n== NOT IN WINDOW (remainder at the push above the --cap %g SOL: shred-mode fires on a predicted buy, "
              "left out of the sums): %d" % (cap, len(outside)))
        for r in outside:
            print("   %s %-8s %7.3f  trigger %s  err %s" % (time.strftime("%m-%d %H:%M:%S", time.gmtime(r["_t"])),
                  (r.get("mint") or "")[:8], float(r["rem_sol"]), r.get("trigger"),
                  err_code(r.get("landed_err")) if r.get("landed_slot") else "never"))
    print("\npool source: %s" % ", ".join("%s %d" % kv for kv in sorted(src_n.items())))
    print("credits ~%d this run (cache %s)" % (CREDITS[0], cache_path))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
