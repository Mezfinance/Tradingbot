#!/usr/bin/env python3
"""Bundle tester (crew) post mortem (Jerome 12-21: 'I think we fired on a number of attempted migrations that
failed'; 2 lost, 1 won since shred fire). Read-only. RPC from env (RPC / HELIUS_MAIN_KEY), never printed.

For every crew decision row since --since (default: the newest start with SHRED FIRE, else 6 h):
  skip reasons, fired count.
For every fired tester trade (garm_trade crew, or an armed garm_crew row):
  * the shred migration we fired on (slot, payer) vs the pool's REAL migration = the pool's oldest successful tx
    (paged back from our landed buy, so the pages are short)
  * verdict: FIRED ON A FAILED ATTEMPT when the real migration slot is after the slot we fired on
  * every successful pool tx between the real migration and our buy (slot, block idx, payer, pool SOL change)
  * our landing slot, error, tokens vs expected at the seed price (fill ratio), min_out guard, exit, net SOL
Usage: gradcrewpm.py [grad-ride.jsonl] [--since UNIX_T] [--hours H] [--pages 20]"""
import json, os, sys, time, urllib.request

WSOL = "So11111111111111111111111111111111111111112"
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"


def rpc_url():
    url = os.environ.get("RPC") or os.environ.get("HELIUS_RPC") or ""
    if not url and os.environ.get("HELIUS_MAIN_KEY"):
        url = "https://mainnet.helius-rpc.com/?api-key=" + os.environ["HELIUS_MAIN_KEY"]
    if not url:
        sys.exit("no RPC in env: run set -a; . ~/.shredenv; set +a first")
    return url


def rpc(url, m, p):
    for i in range(4):
        try:
            r = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                       {"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(r, timeout=30).read()).get("result")
        except Exception as e:     # noqa: BLE001
            if i == 3:
                print("  (rpc %s failed: %s)" % (m, type(e).__name__))
                return None
            time.sleep(1 + i)


def gtx(url, sig):
    return rpc(url, "getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                             "commitment": "confirmed"}])


def keys_of(tx):
    msg, meta = tx["transaction"]["message"], tx.get("meta") or {}
    la = meta.get("loadedAddresses") or {}
    return [k if isinstance(k, str) else k.get("pubkey") for k in msg["accountKeys"]] + \
        la.get("writable", []) + la.get("readonly", [])


def pool_wsol(tx, pool):
    """WSOL held by token accounts owned by the pool, pre and post (vault quote)."""
    meta = tx.get("meta") or {}
    def s(lst):
        return sum(int(b["uiTokenAmount"]["amount"]) for b in lst or []
                   if b.get("mint") == WSOL and b.get("owner") == pool)
    return s(meta.get("preTokenBalances")), s(meta.get("postTokenBalances"))


def is_migrate(tx):
    ks = keys_of(tx)
    return PUMP in ks and any("Migrate" in l for l in (tx.get("meta") or {}).get("logMessages") or [])


def pool_sigs_before(url, pool, before, pages):
    out, cur = [], before
    for _ in range(pages):
        opt = {"limit": 1000, "commitment": "confirmed"}
        if cur:
            opt["before"] = cur
        page = rpc(url, "getSignaturesForAddress", [pool, opt]) or []
        out += page
        if len(page) < 1000:
            return list(reversed(out)), True
        cur = page[-1]["signature"]
    return list(reversed(out)), False


def block_index(url, slot, sigs, cache):
    if slot not in cache:
        b = rpc(url, "getBlock", [slot, {"transactionDetails": "signatures", "rewards": False,
                                         "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}])
        cache[slot] = {s: i for i, s in enumerate((b or {}).get("signatures") or [])}
    return [cache[slot].get(s) for s in sigs]


def main():
    a = sys.argv[1:]
    path = a[0] if a and not a[0].startswith("--") else "grad-ride.jsonl"
    pages = int(a[a.index("--pages") + 1]) if "--pages" in a else 20
    rows = []
    with open(path, "rb") as f:
        for ln in f:
            try:
                rows.append(json.loads(ln))
            except ValueError:
                pass
    if "--since" in a:
        since = float(a[a.index("--since") + 1])
    else:
        sf = [r.get("t") for r in rows if r.get("kind") in ("garm_crew", "garm_trade") and r.get("shred_fire")
              and isinstance(r.get("t"), (int, float))]
        hrs = float(a[a.index("--hours") + 1]) if "--hours" in a else 6.0
        since = (min(sf) - 1) if sf and "--hours" not in a else time.time() - hrs * 3600
    crew = [r for r in rows if r.get("kind") in ("garm_crew", "garm_trade") and r.get("mode") == "crew"
            and isinstance(r.get("t"), (int, float)) and r["t"] >= since]
    print("since %s UTC, %d crew rows" % (time.strftime("%m-%d %H:%M", time.gmtime(since)), len(crew)))
    why = {}
    for r in crew:
        if r.get("kind") == "garm_crew" and r.get("skip"):
            k = r["skip"].split("(")[0].strip()[:60]
            why[k] = why.get(k, 0) + 1
    for k, n in sorted(why.items(), key=lambda x: -x[1]):
        print("  skip %4d  %s" % (n, k))
    fired = {}
    for r in crew:
        if r.get("kind") == "garm_trade" or r.get("armed"):
            fired[r.get("curve")] = r if r.get("kind") == "garm_trade" or r.get("curve") not in fired else fired[r["curve"]]
    print("fired %d" % len(fired))
    url = rpc_url()
    bcache = {}
    tot, failed_n = 0.0, 0
    for r in sorted(fired.values(), key=lambda x: x.get("t") or 0):
        m8, pool = (r.get("mint") or "")[:8], r.get("pool")
        print("\n=== %s  %s UTC  pool %s" % (m8, time.strftime("%m-%d %H:%M:%S", time.gmtime(r.get("t") or 0)),
                                           (pool or "?")[:8]))
        print("  fired on shred migrate: slot %s pos %s payer %s  shred_fire %s  rts %s top10 %s  buys in slot %s (%.2f SOL)" % (
            r.get("slot"), r.get("mig_pos"), r.get("mig_payer"), r.get("shred_fire"), r.get("rts"), r.get("top10"),
            r.get("buys_in_slot"), r.get("buy_sol_in_slot") or 0))
        print("  landed slot %s (+%s after the fired slot) err %s  tokens %s / exp %s = %s  min_out/exp %s  exit %s  net %s" % (
            r.get("landed_slot"), r.get("land_slots_after_mig"), r.get("landed_err"), r.get("tokens"),
            r.get("exp_tokens"),
            ("%.3f" % (r["tokens"] / r["exp_tokens"])) if r.get("tokens") and r.get("exp_tokens") else "-",
            r.get("min_out_vs_exp"), r.get("exit"), r.get("true_net_sol")))
        if isinstance(r.get("true_net_sol"), (int, float)):
            tot += r["true_net_sol"]
        if not pool:
            continue
        before = r.get("landed_sig")
        sigs, full = pool_sigs_before(url, pool, before, pages)
        ok = [s for s in sigs if not s.get("err")]
        bad = [s for s in sigs if s.get("err")]
        if not ok:
            print("  pool: no successful tx before our buy (pages full=%s, failed %d)" % (full, len(bad)))
            continue
        first = ok[0]
        mtx = gtx(url, first["signature"])
        real_slot = first.get("slot")
        mig_payer = keys_of(mtx)[0][:8] if mtx else "?"
        print("  pool's first successful tx (real migration%s): slot %s payer %s %s" % (
            "" if mtx and is_migrate(mtx) else " ?not a migrate tx", real_slot, mig_payer,
            "" if full else "(PAGES CAPPED: may be later than the real first tx)"))
        if isinstance(r.get("slot"), int) and isinstance(real_slot, int):
            d = real_slot - r["slot"]
            if d > 0:
                failed_n += 1
                print("  >>> FIRED ON A FAILED ATTEMPT: real migration came %d slots after the one we fired on" % d)
            elif d < 0:
                print("  >>> fired on a LATE REPEAT: pool already existed %d slots before the attempt we saw" % -d)
            else:
                print("  >>> fired on the real migration slot")
        att = [s for s in bad if isinstance(r.get("slot"), int) and s.get("slot") == r["slot"]]
        print("  failed pool txs before our buy: %d (%d in the fired slot)" % (len(bad), len(att)))
        between = ok[1:]
        print("  successful pool txs from the migration to our buy: %d" % len(between))
        for s in between[:25]:
            tx = gtx(url, s["signature"])
            if not tx:
                continue
            pre, post = pool_wsol(tx, pool)
            idx = block_index(url, s["slot"], [s["signature"]], bcache)[0]
            print("    slot %s (+%d) idx %s  payer %s  pool SOL %+.3f" % (
                s["slot"], s["slot"] - real_slot, idx, keys_of(tx)[0][:8], (post - pre) / 1e9))
        if len(between) > 25:
            print("    ... %d more" % (len(between) - 25))
        if before and r.get("landed_slot"):
            idx = block_index(url, r["landed_slot"], [before], bcache)[0]
            print("  OUR BUY slot %s idx %s" % (r["landed_slot"], idx))
    print("\nfired %d, on a failed attempt %d, net %+.4f SOL" % (len(fired), failed_n, tot))


if __name__ == "__main__":
    main()
