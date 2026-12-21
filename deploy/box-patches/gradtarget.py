#!/usr/bin/env python3
"""Are our ride trades targeted? (12-21, Jerome after fvcdP523 -14% trail: 'starting to feel like a pattern and that
we're being targeted in a way the study doesn't show').

READ-ONLY, box, RPC from env RPC (set -a; . ~/.shredenv; set +a), never printed. Needs gradlanded.py and
gradsellers.py beside it (imports their chain readers so pricing = gradlanded = research/gradfilter).

Two groups of ride curves since --hours ago, both passed the same live filter:
  LANDED  = our ride buy landed with a bag (we were in the pool);
  CONTROL = ride fires that never got a bag ('no bag': someone else completed first) and ride triggers skipped for
            a reason that is not a filter (busy / wallet / max trades / max loss / stale push): we were NOT in the pool.
For every curve: the pool's migration (pool first txs), every successful pool tx from the migration to +--to s
(traders, SOL in/out, reserves), boost. Then:
  A. same pricing for both groups: the live exit (hold --hold, SL --sl from +--sl-delay s, trail --trail) on the bag
     the last S SOL buys (S = remainder at the fire) -> model net %; landed also REAL net % (true_net_sol / cost).
     Flow after the migration in % of the pool's opening SOL: sells 0-10 s / 10-30 s, biggest sell, sells by holder
     class (top-10 curve holder, other curve holder, NOT ON CURVE = sold tokens it never bought on the curve or in
     the pool here), new-money buys 0-30 s. If we are targeted, LANDED pools dump harder / sooner than CONTROL.
     Caveat: no-bag curves are the ones a faster rival (38nrHYJx) also chose; busy / wallet skips are the cleanest.
  B. repeat sellers: wallets that sold >= --min-sol in >= 2 curves, counts in LANDED vs CONTROL (a wallet that only
     shows up where we are = reacting to us).
  C. our buy's fingerprint per landed trade (getTransaction of landed_sig, 1 call each): CU price, CU limit, fee,
     tips, instruction programs, size; which fields never change (= how a bot could spot us besides our one wallet).
  D. the newest landed trade (or --mint PREFIX) in detail: every swap >= --show-sol to our sell + 5 s, with class.
Credits: ~2-8 getTransactionsForAddress pages per curve (10 credits each, full txs) + 1; cached per curve in
gradtarget-cache.jsonl (rerun skips; --refresh re-reads).

usage: gradtarget.py [grad-ride.jsonl] [--hours 6] [--cap 6] [--hold 30] [--sl 15] [--sl-delay 2] [--trail 15]
                     [--to 45] [--min-sol 0.5] [--show-sol 0.3] [--max-pages 10] [--mint PREFIX] [--refresh]
"""
import base64
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gradlanded as gl          # noqa: E402
import gradsellers as gs         # noqa: E402

ME = "9LEnwHyAKRyfWnPEDE9BiYHLEdE8fiWJXgE1UdKKzp9c"
CB = "ComputeBudget111111111111111111111111111111"
SUPPLY = 1e9
CONTROL_SKIPS = ("busy", "wallet", "max trades", "max loss", "stale push", "measure only")
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def opt(a, k, d):
    return type(d)(a[a.index(k) + 1]) if k in a and a.index(k) + 1 < len(a) else d


def load(path):
    out = []
    with open(path) as fh:
        for ln in fh:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out


def fetch_pool(pool, mint, mig_bt, to_s, max_pages):
    """Every successful pool tx from the migration to +to_s: compact rows [bt, slot, trader, dq, dtok, q, b]."""
    rows, tok, done = [], None, False
    for _ in range(max_pages):
        o = {"sortOrder": "asc", "filters": {"blockTime": {"gte": int(mig_bt)}, "status": "succeeded"}}
        if tok:
            o["paginationToken"] = tok
        res = gl.gtfa(pool, o)
        data = res.get("data") or []
        for tx in data:
            st = gl.pool_state(tx, pool, mint)
            sw = gs.swap(tx, pool, mint)
            rows.append([tx.get("blockTime"), tx.get("slot"), sw[0] if sw else None,
                         round(sw[1], 6) if sw else 0.0, round(sw[2], 3) if sw else 0.0,
                         round(st[0], 6) if st else None, round(st[1], 3) if st else None])
        tok = res.get("paginationToken")
        if data and (data[-1].get("blockTime") or 0) > mig_bt + to_s:
            done = True
        if not tok or not data or done:
            break
    return rows, done


def holders(d, curve):
    p = os.path.join(d, "grad-rts", curve + ".json")
    try:
        pos = json.load(open(p)).get("pos") or {}
    except (OSError, ValueError):
        return {}, {}
    ranked = sorted((w for w, v in pos.items() if v > 1.0), key=lambda w: -pos[w])
    return pos, {w: i + 1 for i, w in enumerate(ranked)}


def cls_of(who, dq, rank, pool_bought):
    if who == ME:
        return "US"
    if who in rank:
        return "top10 holder" if rank[who] <= 10 else "curve holder"
    if who in pool_bought:
        return "pool buyer"
    return "new buyer" if dq > 0 else "NOT ON CURVE"


def analyse(c, S, rank, hold, sl, sl_delay, trail, fixed=0.004, fee_bps=125.0):
    p = {"mig_bt": c["mig_bt"], "seed_sol": c["seed_sol"], "seed_tok": c["seed_tok"], "boost": c.get("boost"),
         "reads": [[r[0], r[1], r[5], r[6]] for r in c["txs"] if r[5] and r[6]]}
    out = {}
    pth = gl.ride_path(p, S, fee_bps)
    if pth:
        net, ex = gl.exit_rule(pth, S, fixed, hold, sl, trail, sl_delay)
        out.update({"model_pct": net / S * 100 if net is not None else None, "model_exit": ex,
                    "low_pct": min(v for t, v in pth if t <= hold) / S * 100 - 100,
                    "peak_pct": max(v for t, v in pth if t <= hold) / S * 100 - 100})
    q0 = c["seed_sol"] or 1.0
    f = {"s0_10": 0.0, "s10_30": 0.0, "b0_30": 0.0, "top10": 0.0, "holder": 0.0, "noc": 0.0, "pbuyer": 0.0}
    big, pool_bought, sellers = (0.0, None, None), set(), {}
    for bt, slot, who, dq, dtok, _q, _b in c["txs"]:
        if not who or not dq or bt is None:
            continue
        t = bt - c["mig_bt"]
        if t > 30:
            break
        k = cls_of(who, dq, rank, pool_bought)
        if dq > 0:
            pool_bought.add(who)
            if k != "US":
                f["b0_30"] += dq
            continue
        s = -dq
        if k == "US":
            continue
        f["s0_10" if t <= 10 else "s10_30"] += s
        f[{"top10 holder": "top10", "curve holder": "holder", "NOT ON CURVE": "noc"}.get(k, "pbuyer")] += s
        sellers[who] = sellers.get(who, 0.0) + s
        if s > big[0]:
            big = (s, t, k)
    out.update({k: v / q0 * 100 for k, v in f.items()})
    out["big_pct"], out["big_t"], out["big_cls"] = big[0] / q0 * 100, big[1], big[2]
    out["sellers"] = sellers
    return out


def cu_fields(tx):
    """CU price / limit, tips (lamports to accounts other than ours), programs, fee, our SOL out."""
    msg = (tx.get("transaction") or {}).get("message") or {}
    meta = tx.get("meta") or {}
    price = limit = None
    tips, progs = [], []
    for ix in msg.get("instructions") or []:
        pid = ix.get("programId")
        progs.append((pid or "?")[:6])
        if pid == CB and ix.get("data"):
            try:
                raw = gl.b58decode(ix["data"])
            except ValueError:
                continue
            if raw[:1] == b"\x02":
                limit = int.from_bytes(raw[1:5], "little")
            elif raw[:1] == b"\x03":
                price = int.from_bytes(raw[1:9], "little")
        pr = ix.get("parsed") if isinstance(ix.get("parsed"), dict) else None
        if pr and pr.get("type") == "transfer" and (pr.get("info") or {}).get("source") == ME:
            tips.append(((pr["info"].get("destination") or "")[:6], pr["info"].get("lamports")))
    ks = gl.keys_of(tx)
    sol_out = None
    if ME in ks:
        i = ks.index(ME)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pre) and i < len(post):
            sol_out = (pre[i] - post[i]) / 1e9
    return {"cu_price": price, "cu_limit": limit, "fee": meta.get("fee"), "tips": tips, "progs": "/".join(progs),
            "cu_used": meta.get("computeUnitsConsumed"), "sol_out": sol_out, "n_keys": len(ks)}


def main(a):
    path = next((x for x in a if not x.startswith("--") and x.endswith(".jsonl")), "grad-ride.jsonl")
    hours, cap = opt(a, "--hours", 6.0), opt(a, "--cap", 6.0)
    hold, sl, sl_delay, trail = opt(a, "--hold", 30.0), opt(a, "--sl", 15.0), opt(a, "--sl-delay", 2.0), opt(a, "--trail", 15.0)
    to_s, min_sol, show_sol = opt(a, "--to", 45.0), opt(a, "--min-sol", 0.5), opt(a, "--show-sol", 0.3)
    max_pages, mpre = opt(a, "--max-pages", 10), opt(a, "--mint", "")
    d = os.path.dirname(os.path.abspath(path))
    cache_path = os.path.join(d, "gradtarget-cache.jsonl")
    cache = {}
    if os.path.exists(cache_path) and "--refresh" not in a:
        for r in load(cache_path):
            if r.get("curve") and (r.get("done") or r.get("why")):
                cache[r["curve"]] = r
    rows = load(path)
    t_min = time.time() - hours * 3600
    pools = {}
    for r in rows:
        if r.get("kind") in ("garm_shred_mig", "garm_ride", "garm_ride_after", "garm_ride_hold") and r.get("pool"):
            pools.setdefault(r.get("curve"), (r["pool"], r.get("mint")))
    cases = {}          # curve -> (group, row, S)
    for r in rows:
        t = r.get("t") or 0
        if t < t_min or not r.get("curve"):
            continue
        if r.get("kind") == "garm_trade" and r.get("ride"):
            S = r.get("rem_sol")
            if r.get("tokens") and not r.get("landed_err"):
                cases[r["curve"]] = ("LANDED", r, S)
            elif S is not None and S <= cap and r["curve"] not in cases:
                cases[r["curve"]] = ("CONTROL no-bag", r, S)
        elif r.get("kind") == "garm" and r.get("mode") == "ride" and r.get("skip") and r["curve"] not in cases:
            sk = r["skip"].lower()
            if any(x in sk for x in CONTROL_SKIPS) and r.get("rem_sol") is not None and 0.05 <= r["rem_sol"] <= cap:
                cases[r["curve"]] = ("CONTROL skip: " + r["skip"].split(" (")[0].split(" %")[0][:20], r, r["rem_sol"])
    print("== gradtarget: %d curves since %.1f h ago (cap %g); live rule hold %gs, SL %g%% from +%gs, trail %g%%"
          % (len(cases), hours, cap, hold, sl, sl_delay, trail))
    res = []
    for curve, (grp, r, S) in sorted(cases.items(), key=lambda kv: kv[1][1].get("t") or 0):
        c = cache.get(curve)
        if c is None:
            pool, mint = pools.get(curve, (None, r.get("mint")))
            mint = mint or r.get("mint")
            if not pool and mint:
                pool = gl.derive_pool(mint)
            c = {"curve": curve}
            mig, why = gl.migration_from_pool(pool, mint) if pool and mint else (None, "no pool / mint")
            if mig:
                c.update(mig)
                c["txs"], c["done"] = fetch_pool(mig["pool"], mint, mig["mig_bt"], to_s, max_pages)
                c["boost"] = gl.boost_of(mig["pool"])
                c["done"] = c["done"] or True     # page limit hit still counts as read (rerun: --refresh)
            else:
                c["why"] = why
            cache[curve] = c
            tmp = cache_path + ".tmp"
            with open(tmp, "w") as fh:
                for x in cache.values():
                    fh.write(json.dumps(x) + "\n")
            os.replace(tmp, cache_path)
        if not c.get("mig_bt"):
            print("   %-22s %s  no migration: %s" % (grp, (r.get("mint") or "")[:8], c.get("why")))
            continue
        pos, rank = holders(d, curve)
        x = analyse(c, float(S), rank, hold, sl, sl_delay, trail)
        x.update({"grp": grp, "r": r, "S": float(S), "c": c, "rank": rank, "pos": pos})
        if r.get("tokens") and r.get("true_net_sol") is not None and r.get("cost_lam"):
            x["real_pct"] = r["true_net_sol"] / (r["cost_lam"] / 1e9) * 100
        res.append(x)

    # ---- A
    print("\n== A. per curve (flow = SOL in % of the pool's opening SOL, first 30 s after the migration, ours left out)")
    print("   %-22s %-11s %-8s %6s %7s %7s %6s %6s | %6s %6s %6s %6s %6s %6s | %-16s" % (
        "group", "time UTC", "mint", "S", "model%", "REAL%", "low%", "peak%", "s0-10", "s10-30", "top10", "holdr",
        "NOTcur", "buys", "biggest sell"))
    f1 = lambda v: "%6.1f" % v if isinstance(v, (int, float)) else "     -"  # noqa: E731
    for x in res:
        r = x["r"]
        print("   %-22s %-11s %-8s %6.2f %7s %7s %s %s | %s %s %s %s %s %s | %4.1f%% @%.0fs %s" % (
            x["grp"][:22], time.strftime("%d %H:%M:%S", time.gmtime(r.get("t") or 0)), (r.get("mint") or "")[:8],
            x["S"], f1(x.get("model_pct")).strip() + ("" if not x.get("model_exit") else x["model_exit"][0]),
            f1(x.get("real_pct")).strip(), f1(x.get("low_pct")), f1(x.get("peak_pct")), f1(x["s0_10"]),
            f1(x["s10_30"]), f1(x["top10"]), f1(x["holder"]), f1(x["noc"]), f1(x["b0_30"]),
            x["big_pct"], x["big_t"] or 0, x["big_cls"] or "-"))
    print("\n   GROUP SUMMARY (means; model% = live exit on our pricing, same for both groups)")
    groups = {}
    for x in res:
        groups.setdefault("LANDED" if x["grp"] == "LANDED" else "CONTROL (all)", []).append(x)
        if x["grp"] != "LANDED":
            groups.setdefault(x["grp"].split(":")[0] if "skip" not in x["grp"] else "CONTROL skips", []).append(x)
    m = lambda xs: statistics.mean(xs) if xs else float("nan")  # noqa: E731
    md = lambda xs: statistics.median(xs) if xs else float("nan")  # noqa: E731
    for g, xs in groups.items():
        mp = [x["model_pct"] for x in xs if x.get("model_pct") is not None]
        rp = [x["real_pct"] for x in xs if x.get("real_pct") is not None]
        print("   %-16s n %2d  model mean %6.1f%% med %6.1f%% win %d/%d | REAL mean %s | sells 0-10s %5.1f%% "
              "10-30s %5.1f%% | top10 %5.1f%% holder %5.1f%% NOT-on-curve %5.1f%% | buys %5.1f%% | biggest sell "
              "%4.1f%% at %4.1f s" % (
                  g, len(xs), m(mp), md(mp), sum(1 for v in mp if v > 0), len(mp),
                  ("%.1f%% (n %d)" % (m(rp), len(rp))) if rp else "-", m([x["s0_10"] for x in xs]),
                  m([x["s10_30"] for x in xs]), m([x["top10"] for x in xs]), m([x["holder"] for x in xs]),
                  m([x["noc"] for x in xs]), m([x["b0_30"] for x in xs]), m([x["big_pct"] for x in xs]),
                  m([x["big_t"] for x in xs if x["big_t"] is not None])))
    pair = [(x["model_pct"], x["real_pct"]) for x in res if x.get("real_pct") is not None and x.get("model_pct") is not None]
    if pair:
        print("   LANDED live vs model on the same pools: REAL %.1f%% vs model %.1f%% mean (gap %.1f pts, n %d; gap = "
              "our late migration sight + fill vs read)" % (m([b for _a, b in pair]), m([a for a, _b in pair]),
                                                             m([b - a for a, b in pair]), len(pair)))

    # ---- B
    print("\n== B. repeat sellers (sold >= %.2f SOL in the first 30 s in >= 2 curves)" % min_sol)
    seen = {}
    for x in res:
        lab = "L" if x["grp"] == "LANDED" else "C"
        for w, s in x["sellers"].items():
            if s >= min_sol:
                e = seen.setdefault(w, {"L": 0, "C": 0, "sol": 0.0, "cls": set()})
                e[lab] += 1
                e["sol"] += s
                e["cls"].add("top10" if x["rank"].get(w, 99) <= 10 else "holder" if w in x["rank"] else "NOTcur")
    nl = sum(1 for x in res if x["grp"] == "LANDED")
    rep = sorted(((w, e) for w, e in seen.items() if e["L"] + e["C"] >= 2), key=lambda we: -(we[1]["L"] + we[1]["C"]))
    print("   landed curves %d, control curves %d, wallets selling >= %.2f SOL: %d, of them in >= 2 curves: %d"
          % (nl, len(res) - nl, min_sol, len(seen), len(rep)))
    for w, e in rep[:25]:
        print("   %-44s landed %2d  control %2d  %7.2f SOL  as %s" % (w, e["L"], e["C"], e["sol"], "/".join(sorted(e["cls"]))))
    only_l = [w for w, e in rep if e["C"] == 0 and e["L"] >= 2]
    print("   repeat sellers seen ONLY on our curves: %d%s" % (len(only_l), (" (" + ", ".join(w[:8] for w in only_l[:10]) + ")") if only_l else ""))

    # ---- C
    print("\n== C. our buy tx fingerprint (landed trades)")
    fp = []
    for x in res:
        r = x["r"]
        if x["grp"] != "LANDED" or not r.get("landed_sig"):
            continue
        tx = gl.rpc("getTransaction", [r["landed_sig"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1,
                                                          "commitment": "confirmed"}], 1)
        if not tx:
            print("   %s getTransaction failed" % (r.get("mint") or "")[:8])
            continue
        f = cu_fields(tx)
        f["route"], f["mint"] = r.get("landed_route"), (r.get("mint") or "")[:8]
        fp.append(f)
        print("   %-8s route %-7s CU price %-9s limit %-7s used %-7s fee %-7s tips %-28s SOL out %-8s keys %s ixs %s"
              % (f["mint"], f["route"], f["cu_price"], f["cu_limit"], f["cu_used"], f["fee"],
                 ",".join("%s:%s" % t for t in f["tips"]) or "-", "%.4f" % f["sol_out"] if f["sol_out"] else "-",
                 f["n_keys"], f["progs"]))
    if fp:
        for k in ("cu_price", "cu_limit", "fee", "route", "progs", "n_keys"):
            vals = set(str(f[k]) for f in fp)
            print("   %-9s %s" % (k, ("SAME on every trade: " + vals.pop()) if len(vals) == 1 else "varies (%d values)" % len(vals)))
        tipamt = set(t[1] for f in fp for t in f["tips"])
        print("   tip amounts (lamports): %s;  signer: the same wallet %s.. on every trade" % (
            ", ".join(str(v) for v in sorted(tipamt, key=lambda v: v or 0)) or "-", ME[:8]))

    # ---- D
    lx = [x for x in res if x["grp"] == "LANDED" and (x["r"].get("mint") or "").startswith(mpre)]
    if lx:
        x = lx[-1]
        r, c = x["r"], x["c"]
        sell_slot = (r.get("sell") or {}).get("sell_slot")
        print("\n== D. %s %s  REAL %s SOL (%s), exit %s, our sell slot %s (migration slot %s, +%s)" % (
            time.strftime("%m-%d %H:%M:%S", time.gmtime(r.get("t") or 0)), r.get("mint"), r.get("true_net_sol"),
            f1(x.get("real_pct")).strip() + "%", r.get("exit"), sell_slot, c.get("mig_slot"),
            (sell_slot - c["mig_slot"]) if sell_slot and c.get("mig_slot") else "-"))
        print("   pool %s opening %.2f SOL + boost %s; curve holders known %d (rts file %s)" % (
            c.get("pool"), c["seed_sol"], c.get("boost"), len(x["rank"]), "found" if x["pos"] else "MISSING"))
        print("   %6s %6s %4s %9s  %-44s %s" % ("slot+", "t+s", "side", "SOL", "trader", "class"))
        pb = set()
        for bt, slot, who, dq, dtok, q, b in c["txs"]:
            if not who or not dq:
                continue
            k = cls_of(who, dq, x["rank"], pb)
            if dq > 0:
                pb.add(who)
            if sell_slot and slot > sell_slot + 12:
                break
            if abs(dq) >= show_sol or k == "US" or slot == sell_slot:
                extra = ""
                if k in ("top10 holder", "curve holder") and dq < 0:
                    extra = " #%d, sold %.0f%% of its curve bag" % (x["rank"][who], 100 * min(-dtok / x["pos"][who], 1.0))
                print("   %6s %6s %4s %+9.3f  %-44s %s%s%s" % (
                    slot - c["mig_slot"], "%.0f" % (bt - c["mig_bt"]) if bt else "-", "BUY" if dq > 0 else "SELL", dq,
                    who, k, extra, "   <- OUR SELL SLOT" if slot == sell_slot else ""))
    print("\ncredits ~%d this run (cache %s)" % (gl.CREDITS[0], cache_path))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
