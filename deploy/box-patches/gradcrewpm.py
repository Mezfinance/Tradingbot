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
12-21 ~19:35 (Jerome: 'let's see what priority fee the bots paid'): each tx ahead of our buy, the migration tx
and OUR buy also show CU price (micro-lamports / CU), CU limit + used, priority fee and total fee in SOL, Jito /
Sender tips paid inside the tx, and BUNDLE? = a Jito tip paid by a tx within 2 block positions (same signer =
likely the same bundle; --no-neighbour skips that check). End table: per payer ahead of us, times ahead, median
CU price / priority SOL / Jito tip, next to ours.
Usage: gradcrewpm.py [grad-ride.jsonl] [--since UNIX_T] [--hours H] [--pages 20] [--no-neighbour]"""
import json, os, sys, time, urllib.request

WSOL = "So11111111111111111111111111111111111111112"
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
CB_PROG = "ComputeBudget111111111111111111111111111111"
JITO_TIPS = {"96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
             "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
             "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
             "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"}
SENDER_TIPS = set()
try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import creation_probe as _cp  # noqa: E402
    SENDER_TIPS = set(_cp.SENDER_TIPS)
except Exception:  # noqa: BLE001
    pass
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_TXC = {}


def b58dec(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def fee_info(tx):
    """CU price / limit / used, priority + total fee (lamports), Jito / Sender tips paid in the tx."""
    msg, meta = tx["transaction"]["message"], tx.get("meta") or {}
    ks = keys_of(tx)
    price = limit = None
    for ix in msg.get("instructions") or []:
        try:
            if ks[ix["programIdIndex"]] != CB_PROG:
                continue
            d = b58dec(ix.get("data") or "")
        except Exception:  # noqa: BLE001
            continue
        if d[:1] == b"\x03" and len(d) >= 9:
            price = int.from_bytes(d[1:9], "little")
        elif d[:1] == b"\x02" and len(d) >= 5:
            limit = int.from_bytes(d[1:5], "little")
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    jito = sender = 0
    for i, k in enumerate(ks[:len(post)]):
        dl = post[i] - pre[i] if i < len(pre) else 0
        if dl > 0 and k in JITO_TIPS:
            jito += dl
        elif dl > 0 and k in SENDER_TIPS:
            sender += dl
    lim = limit if limit is not None else 200_000 * max(1, len(msg.get("instructions") or []))
    return {"payer": ks[0] if ks else None, "cu_price": price, "cu_limit": limit, "cu_used": meta.get("computeUnitsConsumed"),
            "prio": (price or 0) * lim // 10**6, "fee": meta.get("fee") or 0, "jito": jito, "sender": sender}


def fmt_fee(f):
    return "CU price %s x limit %s (used %s) prio %.6f fee %.6f jito %.6f sender %.6f" % (
        f["cu_price"], f["cu_limit"], f["cu_used"], f["prio"] / 1e9, f["fee"] / 1e9, f["jito"] / 1e9, f["sender"] / 1e9)


def bundle_note(url, slot, idx, payer, cache):
    """Jito tip paid by a tx at idx-2..idx+2 (bundles land contiguously; the tip often sits in its own tx)."""
    sigs = cache.get(("list", slot)) or []
    out = []
    for j in range(max(0, idx - 2), min(len(sigs), idx + 3)):
        if j == idx:
            continue
        if sigs[j] not in _TXC:
            _TXC[sigs[j]] = gtx(url, sigs[j])
        t = _TXC[sigs[j]]
        if not t:
            continue
        f = fee_info(t)
        if f["jito"]:
            out.append("idx %d jito %.6f by %s%s" % (j, f["jito"] / 1e9, (f["payer"] or "?")[:8],
                                                  " SAME signer" if f["payer"] == payer else ""))
    return "BUNDLE? " + ("; ".join(out) if out else "no Jito tip within +-2")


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
        cache[("list", slot)] = (b or {}).get("signatures") or []
    return [cache[slot].get(s) for s in sigs]


def main():
    a = sys.argv[1:]
    path = a[0] if a and not a[0].startswith("--") else "grad-ride.jsonl"
    pages = int(a[a.index("--pages") + 1]) if "--pages" in a else 20
    nb = "--no-neighbour" not in a
    ahead, mine = {}, []

    def fee_line(tx, slot, idx, tag=None):
        f = fee_info(tx)
        extra = ""
        f["bundled"] = bool(f["jito"])
        if nb and isinstance(idx, int) and not f["jito"]:
            extra = " | " + bundle_note(url, slot, idx, f["payer"], bcache)
            f["bundled"] = "SAME signer" in extra
        elif f["jito"]:
            extra = " | BUNDLE (Jito tip in this tx)"
        print("      %s%s" % (fmt_fee(f), extra))
        if tag == "ahead":
            ahead.setdefault((f["payer"] or "?")[:8], []).append(f)
        elif tag == "ours":
            mine.append(f)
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
        if mtx:
            fee_line(mtx, real_slot, block_index(url, real_slot, [first["signature"]], bcache)[0])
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
            fee_line(tx, s["slot"], idx, "ahead")
        if len(between) > 25:
            print("    ... %d more" % (len(between) - 25))
        if before and r.get("landed_slot"):
            idx = block_index(url, r["landed_slot"], [before], bcache)[0]
            print("  OUR BUY slot %s idx %s" % (r["landed_slot"], idx))
            otx = gtx(url, before)
            if otx:
                fee_line(otx, r["landed_slot"], idx, "ours")
    print("\nfired %d, on a failed attempt %d, net %+.4f SOL" % (len(fired), failed_n, tot))

    def med(v):
        v = sorted(v)
        return v[len(v) // 2] if v else 0
    print("\nPAYERS AHEAD OF OUR BUYS (times ahead, median CU price uL, median prio SOL, median fee SOL, Jito tip in tx: n / median, bundled = tip in tx or same-signer tip next to it)")
    rowsp = sorted(ahead.items(), key=lambda x: -len(x[1]))
    for p, fs in rowsp[:30]:
        js = [f["jito"] for f in fs if f["jito"]]
        print("  %-8s %3d  CU %12s  prio %.6f  fee %.6f  jito %d / %.6f  bundled %d" % (
            p, len(fs), med([f["cu_price"] or 0 for f in fs]), med([f["prio"] for f in fs]) / 1e9,
            med([f["fee"] for f in fs]) / 1e9, len(js), med(js) / 1e9, sum(1 for f in fs if f["bundled"])))
    if mine:
        js = [f["jito"] for f in mine if f["jito"]]
        print("  %-8s %3d  CU %12s  prio %.6f  fee %.6f  jito %d / %.6f  sender %.6f" % (
            "OURS", len(mine), med([f["cu_price"] or 0 for f in mine]), med([f["prio"] for f in mine]) / 1e9,
            med([f["fee"] for f in mine]) / 1e9, len(js), med(js) / 1e9, med([f["sender"] for f in mine]) / 1e9))


if __name__ == "__main__":
    main()
