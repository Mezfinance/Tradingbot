#!/usr/bin/env python3
"""01-01 offline replay of a shred-fired bundle rule that waits for the real migration (coordinator + Jerome: keep
shreds, the failed attempt blocked the real one). For every live bundle buy (garm_trade crew rows, default since
12-26 = the 3012 era, plus the 12-27 winners) it lines up:

  - every migrate attempt the shred watcher SAW for the pool (grad-events.jsonl 'migration' rows: forwarded first
    attempt of each 5-slot window + the repeats it only listed in 'attempts'), marked FWD (reached grad_arm) / seen;
  - the real pool creation slot (verify row tx_slot, else the pool's oldest tx with --rpc);
  - with --rpc --go (PAID, printed first: ~10 credits per 100 curve txs, stops at the completing tx): the tx that
    COMPLETED the curve (the curve's token balance goes to 0): slot, top-level pump (shreds forward it as a curve
    buy) or a router (shreds only see a 'touch', the amount comes with the WS push ~1-2 slots later).

Rules compared:
  OLD  fire on the first forwarded attempt, one decision per curve (what ran).
  NEW  watched curve (we know the SOL left) and not complete: no fire, coin stays open; every attempt is forwarded;
       fire on the first attempt at or after the completion is visible (top-level completing buy: same slot or later;
       router completion: from completion slot + --ws-lag 2). Curve not on our WS watch, or already complete: fire at
       once as OLD. Backup: a 3012 frees the coin (e7b71f7b).
  A fire 'catches' the trade when the slot we fire in is >= the real creation slot (our buy lands at or after it).

Usage (box): ~/sv/bin/python crewrule.py [--since 2026-12-26T00:00] [--rpc] [--go]
"""
import argparse
import datetime as dt
import json
import os
import time
import urllib.request

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
HERE = os.path.dirname(os.path.abspath(__file__))


def jl(path, need=None):
    if not os.path.exists(path):
        return
    with open(path, errors="replace") as fh:
        for ln in fh:
            if need and need not in ln:
                continue
            try:
                yield json.loads(ln)
            except ValueError:
                continue


def ts(t):
    try:
        return dt.datetime.fromtimestamp(float(t), dt.timezone.utc).strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return "?"


class Rpc:
    def __init__(self, url, rps=4.0):
        self.url, self.gap, self.last, self.credits = url, 1.0 / rps, 0.0, 0

    def call(self, method, params, credits=10):
        w = self.last + self.gap - time.time()
        if w > 0:
            time.sleep(w)
        self.last = time.time()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        for i in range(4):
            try:
                out = json.load(urllib.request.urlopen(req, timeout=30))
                self.credits += credits
                return out.get("result")
            except Exception:  # noqa: BLE001
                time.sleep(1 + 2 * i)
        return None

    def gtfa(self, addr, opts):
        o = {"transactionDetails": "full", "limit": 100, "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}
        o.update(opts)
        return self.call("getTransactionsForAddress", [addr, o])


def curve_tok(tx, curve, mint, side):
    for b in (tx.get("meta") or {}).get(side) or []:
        if b.get("owner") == curve and b.get("mint") == mint:
            return float((b.get("uiTokenAmount") or {}).get("amount") or 0)
    return None


def top_progs(tx):
    out = []
    for ix in ((tx.get("transaction") or {}).get("message") or {}).get("instructions") or []:
        p = ix.get("programId")
        if p and p not in out:
            out.append(p)
    return out


def completion(rpc, curve, mint, t_from, max_pages=30):
    """First successful curve tx after t_from whose post curve token balance is ~0 (pre > 0) -> dict or None."""
    tok = None
    for _ in range(max_pages):
        opts = {"sortOrder": "asc", "filters": {"status": "succeeded", "blockTime": {"gte": int(t_from)}}}
        if tok:
            opts["paginationToken"] = tok
        res = rpc.gtfa(curve, opts)
        if not res:
            return None
        for tx in res.get("data") or []:
            pre, post = curve_tok(tx, curve, mint, "preTokenBalances"), curve_tok(tx, curve, mint, "postTokenBalances")
            if pre and pre > 0 and post is not None and post < 1e6:      # < 1 token left (6 decimals)
                progs = top_progs(tx)
                return {"slot": tx.get("slot"), "top_pump": PUMP in progs,
                        "progs": [p[:6] for p in progs if not p.startswith("ComputeBudget")][:4]}
        tok = res.get("paginationToken")
        if not tok:
            return None
    return None


def pool_first_slot(rpc, pool, t_from):
    res = rpc.gtfa(pool, {"sortOrder": "asc", "limit": 1, "transactionDetails": "signatures",
                          "filters": {"status": "succeeded", "blockTime": {"gte": int(t_from) - 60}}})
    d = (res or {}).get("data") or []
    return d[0].get("slot") if d else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", default=os.path.join(HERE, "grad-ride.jsonl"))
    ap.add_argument("--events", default=os.path.join(HERE, "grad-events.jsonl"))
    ap.add_argument("--since", default="2026-12-26T00:00")
    ap.add_argument("--ws-lag", type=int, default=2)
    ap.add_argument("--rpc", action="store_true")
    ap.add_argument("--go", action="store_true")
    a = ap.parse_args()
    since = dt.datetime.strptime(a.since, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
    trades = [r for r in jl(a.rows, '"garm_trade"') if r.get("crew") and (r.get("t") or 0) >= since]
    pools = {r.get("pool") for r in trades}
    seen, verify = {}, {}
    for r in jl(a.events, '"pool"'):
        p = r.get("pool")
        if p not in pools:
            continue
        if r.get("kind") == "migration" and r.get("slot"):
            base = int(r["slot"])
            for k, at in enumerate(r.get("attempts") or [[0]]):
                s = base + int(at[0])
                if s not in seen.setdefault(p, {}) or k == 0:
                    seen[p][s] = "FWD" if k == 0 else "seen"
        elif r.get("kind") == "verify" and r.get("tx_slot"):
            verify.setdefault(p, []).append(int(r["tx_slot"]))
    for r in jl(a.rows, '"garm_shred_mig"'):
        if r.get("pool") in pools and r.get("slot"):
            seen.setdefault(r["pool"], {})[int(r["slot"])] = "FWD"
    print("== %d live bundle buys since %s UTC; shred-seen attempts from %s" % (len(trades), a.since, a.events))
    rpc = None
    if a.rpc:
        url = os.environ.get("RPC") or os.environ.get("HELIUS_RPC_URL")
        if not url:
            raise SystemExit("RPC not in env: set -a; . ~/.shredenv; set +a")
        print("   --rpc: completing tx per coin (~10 credits per 100 curve txs from the fire time, stops at "
              "the completion) + pool first tx where the verify row has no slot (10 credits) => roughly %d-%d "
              "credits" % (len(trades) * 10, len(trades) * 100))
        if not a.go:
            print("   nothing spent: add --go")
        else:
            rpc = Rpc(url)
    tot = {"OLD": [0, 0], "NEW": [0, 0]}
    for r in trades:
        p, c, m, t = r.get("pool"), r.get("curve"), r.get("mint"), r.get("t") or 0
        dec = int(r.get("slot") or 0)
        att = seen.get(p) or {}
        if dec and dec not in att:
            att[dec] = "FWD"
        cre = min(verify.get(p) or [0]) or None
        comp = None
        if rpc:
            comp = completion(rpc, c, m, t - 30)
            if cre is None:
                cre = pool_first_slot(rpc, p, t)
        watched = r.get("ws_rem_sol") is not None
        old_slot = dec
        old_ok = (cre is not None and old_slot >= cre) if r.get("tokens") is None else bool(r.get("tokens"))
        if not watched:
            new_slot, why = dec, "not watched or complete: fire at once (as OLD)"
        elif comp is None:
            new_slot, why = None, "completion unknown (run with --rpc --go)"
        else:
            vis = comp["slot"] if comp["top_pump"] else comp["slot"] + a.ws_lag
            cand = sorted(s for s in att if s >= vis)
            new_slot = cand[0] if cand else None
            why = "completion slot %s (%s), visible from %s" % (
                comp["slot"], "top-level pump buy: shreds forward it" if comp["top_pump"] else
                "router %s: shreds see a touch, WS amount ~%d slots later" % ("/".join(comp["progs"]), a.ws_lag), vis)
            if new_slot is None:
                why += "; NO attempt seen at/after it (the migration tx itself never decoded?)"
        new_ok = new_slot is not None and cre is not None and new_slot >= cre
        if not watched:
            new_ok = old_ok
        for k, ok in (("OLD", old_ok), ("NEW", new_ok)):
            tot[k][0] += 1
            tot[k][1] += bool(ok)
        print("\n  %s %s pool %s  live %s  real creation %s  watched %s  SOL left at fire %s" % (
            ts(t), (m or "")[:8], (p or "")[:8], "BAG" if r.get("tokens") else "NO-BAG", cre, watched,
            r.get("ws_rem_sol")))
        print("     attempts seen: %s" % (", ".join("%s%s(%+d)" % (s, "*" if v == "FWD" else "", s - (cre or s))
                                                   for s, v in sorted(att.items())) or "none in grad-events"))
        print("     OLD fires %s -> %s | NEW fires %s -> %s | %s" % (
            old_slot, "catch" if old_ok else "miss", new_slot,
            ("catch (%s vs creation)" % ("%+d" % (new_slot - cre) if cre else "?")) if new_ok else "miss", why))
    print("\n== caught: OLD %d of %d, NEW %d of %d   (* = forwarded to grad_arm today; others only listed as "
          "repeats inside the shred watcher's 5-slot window; (+n) = slots after the real creation)" % (
              tot["OLD"][1], tot["OLD"][0], tot["NEW"][1], tot["NEW"][0]))
    if rpc:
        print("credits spent ~%d" % rpc.credits)


if __name__ == "__main__":
    main()
