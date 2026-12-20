#!/usr/bin/env python3
"""Is the rival completer selective? (12-20 coordinator after gradlanded: all 11 no-bags would have won, the curves we
landed mostly lost; 8 of 10 no-bags were completed by ONE wallet 38nrHYJx).

Read-only, box. For every ride fire in grad-ride.jsonl since --hours ago (bag and no-bag, remainder <= --cap) reads
every curve tx, successful AND failed, from the push slot - 2 to max(push, landing) + --after slots (Helius
getTransactionsForAddress with a slot filter, 10 credits per 100 txs) and prints per fire:
  outcome (BAG = we completed / NO BAG), the real or gradlanded-modelled net, whether the watched wallet (--wallet,
  prefix, default 38nrHYJx) sent a curve tx in that range (OK = it completed, FAIL + error = it tried and lost to us),
  its slot vs our push, and the other curve-tx senders (payer prefix, ok/fail).
If the wallet shows NO tx at all on the curves we landed, it declined them (it did not just lose the race: a lost
non-bundled tx lands as a failed tx). A Jito-bundled attempt that reverted leaves no trace, so 'absent' with a Jito
habit is ambiguous: the summary prints how its successful completions were sent (Jito tip in the tx or not).
Net for no-bags comes from gradlanded-cache.jsonl when present (run gradlanded first), else '-'.

RPC from env RPC (set -a; . ~/.shredenv; set +a). Cache gradrival-cache.jsonl per curve.
usage: gradrival.py [grad-ride.jsonl] [--hours 14] [--wallet 38nrHYJx] [--cap 4.0] [--after 15] [--refresh]
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gradlanded as gl  # noqa: E402  (rpc, gtfa, keys_of, err_code, ride pricing)

JITO_TIPS = {"96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
             "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
             "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
             "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"}


def curve_txs(curve, lo, hi, max_pages=5):
    out, tok = [], None
    for _ in range(max_pages):
        o = {"sortOrder": "asc", "limit": 100, "filters": {"slot": {"gte": lo, "lte": hi}}}
        if tok:
            o["paginationToken"] = tok
        res = gl.gtfa(curve, o)
        for tx in res.get("data") or []:
            keys = gl.keys_of(tx)
            meta = tx.get("meta") or {}
            out.append({"slot": tx.get("slot"), "payer": keys[0] if keys else None,
                        "err": gl.err_code(meta.get("err")) if meta.get("err") else None,
                        "jito": bool(JITO_TIPS & set(keys)), "fee": (meta.get("fee") or 0) / 1e9,
                        "sig": ((tx.get("transaction") or {}).get("signatures") or [None])[0]})
        tok = res.get("paginationToken")
        if not tok:
            break
    return out


def main(a):
    path = next((x for x in a if not x.startswith("--") and x.endswith(".jsonl")), "grad-ride.jsonl")

    def opt(k, d):
        return type(d)(a[a.index(k) + 1]) if k in a else d
    hours, wallet, cap, after = opt("--hours", 14.0), opt("--wallet", "38nrHYJx"), opt("--cap", 4.0), opt("--after", 15)
    d = os.path.dirname(os.path.abspath(path))
    cpath = os.path.join(d, "gradrival-cache.jsonl")
    cache, landed_cache = {}, {}
    if os.path.exists(cpath) and "--refresh" not in a:
        for line in open(cpath):
            try:
                r = json.loads(line)
                cache[r["curve"]] = r
            except Exception:  # noqa: BLE001
                continue
    lpath = os.path.join(d, "gradlanded-cache.jsonl")
    if os.path.exists(lpath):
        for line in open(lpath):
            try:
                r = json.loads(line)
                if r.get("mig_bt"):
                    landed_cache[r["curve"]] = r
            except Exception:  # noqa: BLE001
                continue
    t_min = time.time() - hours * 3600
    fires = []
    for line in open(path):
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if r.get("kind") != "garm_trade" or not r.get("ride"):
            continue
        t = r.get("t_wall") or r.get("ts") or r.get("t") or 0
        if t >= t_min and r.get("curve") and r.get("slot") and r.get("rem_sol") is not None:
            if float(r["rem_sol"]) > cap and not r.get("tokens"):
                continue
            r["_t"] = t
            fires.append(r)
    print("== ride fires in the last %.0f h (remainder <= %g): %d   watched wallet %s*" % (hours, cap, len(fires), wallet))
    print("   time UTC        mint     rem SOL  ours    net SOL  %-9s  slot-push  others (payer:ok/FAIL)" % wallet[:9])
    summ = {}
    for r in fires:
        curve = r["curve"]
        lo = int(r["slot"]) - 2
        hi = max(int(r["slot"]), int(r.get("landed_slot") or 0)) + after
        c = cache.get(curve)
        if c is None or c.get("lo") != lo or c.get("hi") != hi:
            c = {"curve": curve, "lo": lo, "hi": hi, "txs": curve_txs(curve, lo, hi)}
            cache[curve] = c
            tmp = cpath + ".tmp"
            with open(tmp, "w") as fh:
                for x in cache.values():
                    fh.write(json.dumps(x) + "\n")
            os.replace(tmp, cpath)
        bag = bool(r.get("tokens"))
        if bag:
            net = r.get("true_net_sol")
        else:
            p = landed_cache.get(curve)
            pth = gl.ride_path(p, float(r["rem_sol"]), 125.0) if p else None
            net = gl.exit_rule(pth, float(r["rem_sol"]), 0.004, 30, 15, 10, 2)[0] if pth else None
        mine = [x for x in c["txs"] if (x.get("payer") or "").startswith(wallet)]
        if mine:
            ok = [x for x in mine if not x["err"]]
            w = ("OK" if ok else "FAIL %s" % mine[0]["err"]) + (" jito" if any(x["jito"] for x in mine) else "")
            ds = "%+d" % (mine[0]["slot"] - int(r["slot"]))
        else:
            w, ds = "absent", "-"
        others = {}
        for x in c["txs"]:
            if (x.get("payer") or "").startswith(wallet) or not x.get("payer"):
                continue
            k = x["payer"][:6]
            o = others.setdefault(k, [0, 0])
            o[1 if x["err"] else 0] += 1
        oth = " ".join("%s:%d/%d" % (k, v[0], v[1]) for k, v in sorted(others.items(), key=lambda kv: -sum(kv[1]))[:6])
        print("   %s %-8s %7.3f  %-6s %8s  %-9s  %9s  %s" % (
            time.strftime("%m-%d %H:%M:%S", time.gmtime(r["_t"])), (r.get("mint") or "")[:8], float(r["rem_sol"]),
            "BAG" if bag else "NO BAG", ("%.4f" % net) if net is not None else "-", w, ds, oth))
        key = ("BAG" if bag else "NO BAG", "present" if mine else "absent")
        s = summ.setdefault(key, [0, 0.0, 0])
        s[0] += 1
        if net is not None:
            s[1] += net
            s[2] += 1
    print("\n== summary (outcome x %s on the curve)" % wallet)
    for (o, p), (n, tot, nn) in sorted(summ.items()):
        print("   %-7s %-8s n %2d   net %.4f SOL over %d priced" % (o, p, n, tot, nn))
    print("\ncredits ~%d this run (cache %s)" % (gl.CREDITS[0], cpath))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
