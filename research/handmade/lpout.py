"""lpout.py (12-16, Jerome: hand-made pools with OUTSIDE liquidity, like BROK: "did we not pull data that can show us
that already?"). Free, read only, runs on the Mac where the per-tx flows files are.

The per-tx flows files (flows-hist.jsonl, flows-cache.jsonl, Helius launch_record shape) keep EVERY successful pool
row with its payer: [t, slot, payer, d_tok, d_sol, tok_after, sol_after, ...]. A liquidity ADD is a row where both
SOL and tokens go into the pool (d_sol > 0 and d_tok > 0); a withdrawal takes both out. So an outside LP add = an add
row whose payer is not the pool creator (creator = the wallet that funded the empty SOL vault). Caveat: these files
cover only the first ~180 s of each pool, so adds made later (as BROK's) are not seen.

Per pool: creator, adds by the creator / by others (SOL, time), whether an outside adder also bought, later pulled
(an LP-out row taking >= 50% of pool SOL) or created other pools in the files (operator network). Outcome splits,
outside-LP pools vs the rest:
  - pulled inside the window (LP-out row >= 50% of SOL),
  - --pulled pulled_all.json (scorer pulled_ts {pool: ts or 0}): pulled at all, within 6 min, within 1 h,
  - --chain chain.jsonl / --surv surv_hel.jsonl (hmsurv helper files): chain state now and read alive at 24 h,
  - --outcomes outcomes*.jsonl (hmsurv): best daily close vs the first close for the overlapping survivors.

    python research/handmade/lpout.py --flows flows-hist.jsonl flows-cache.jsonl --pulled pulled_all.json \\
        [--chain chain.jsonl --surv surv_hel.jsonl --outcomes outcomes_hel.jsonl] --out lpout.json > lpout.out
"""
import argparse
import json
import os
import statistics
import sys
from collections import Counter, defaultdict

PULL_FRAC = 0.5
MIN_ADD_SOL = 0.01   # ignore dust adds


def read_jsonl(path):
    out = []
    if not path or not os.path.exists(path):
        return out
    with open(path) as fh:
        for ln in fh:
            ln = ln.strip()
            if ln:
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
    return out


def load_flows(paths):
    """{pool: (create_ts, rec)}: first file wins on duplicates; only records with per-tx rows that carry a payer."""
    pools = {}
    for p in paths:
        with open(p) as fh:
            for ln in fh:
                try:
                    o = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                rec = o.get("rec") if isinstance(o.get("rec"), dict) else o
                pool = o.get("pool") or rec.get("pool")
                txs = rec.get("txs") or []
                if not pool or pool in pools or not txs or len(txs[0]) < 7:
                    continue
                pools[pool] = (float(o.get("create_ts") or rec.get("create_ts") or 0), rec, os.path.basename(p))
    return pools


def creator_of(rec):
    if rec.get("creator"):
        return rec["creator"]
    for t in rec.get("txs") or []:
        if len(t) > 6 and t[4] and t[4] > 0 and t[6] == t[4]:
            return t[2]
    txs = rec.get("txs") or []
    return txs[0][2] if txs else None


def facts(rec):
    txs = [t for t in rec.get("txs") or [] if len(t) > 6 and t[2] and not (len(t) > 8 and t[8] is True)]
    txs.sort(key=lambda r: (r[1] or 0, r[0] or 0))
    cr = creator_of(rec)
    adds, buyers, prev_sol = [], set(), None
    puller = pull_t = None
    for t in txs:
        ts, _slot, w, d_tok, d_sol, _ta, sol_after = t[:7]
        if d_sol is None or d_tok is None:
            continue
        if d_sol > 0 and d_tok < 0:
            buyers.add(w)
        elif d_sol > 0 and d_tok > 0 and d_sol >= MIN_ADD_SOL:
            adds.append((float(ts or 0), w, float(d_sol), float(prev_sol or 0)))
        elif d_sol < 0 and d_tok < 0 and pull_t is None and prev_sol and -d_sol >= PULL_FRAC * prev_sol:
            puller, pull_t = w, float(ts or 0)
        if sol_after is not None:
            prev_sol = sol_after
    t0 = float(txs[0][0] or 0) if txs else 0.0
    out_adds = [a for a in adds if a[1] != cr]
    return {"creator": cr, "adds": adds, "out_adds": out_adds, "buyers": buyers, "puller": puller,
            "pull_t": pull_t, "t0": t0}


def pct(n, d):
    return f"{100.0 * n / d:5.1f}%" if d else "   - "


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0} (scorer)")
    ap.add_argument("--chain", help="hmsurv chain.jsonl")
    ap.add_argument("--surv", help="hmsurv surv_hel.jsonl")
    ap.add_argument("--outcomes", nargs="*", default=[], help="hmsurv outcomes*.jsonl")
    ap.add_argument("--min-out-sol", type=float, default=0.1, help="an outside add must bring at least this SOL")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--out")
    a = ap.parse_args(argv)

    pools = load_flows(a.flows)
    pulled = json.load(open(a.pulled)) if a.pulled else {}
    chain = {r["pool"]: r for r in read_jsonl(a.chain)}
    surv = {}
    for r in read_jsonl(a.surv):
        surv[r["pool"]] = r
    oc = {}
    for f in a.outcomes:
        for r in read_jsonl(f):
            if r.get("c"):
                oc[r["pool"]] = r

    F = {p: facts(rec) for p, (_ct, rec, _src) in pools.items()}
    creators = Counter(f["creator"] for f in F.values() if f["creator"])
    groups = {"outside LP": [], "creator adds only": [], "no add after creation": []}
    for p, f in F.items():
        big = [x for x in f["out_adds"] if x[2] >= a.min_out_sol]
        if big:
            groups["outside LP"].append(p)
        elif len([x for x in f["adds"] if x[1] == f["creator"]]) > 1:
            groups["creator adds only"].append(p)
        else:
            groups["no add after creation"].append(p)

    n = len(F)
    by_src = Counter(src for _c, _r, src in pools.values())
    print(f"pools with per-tx rows: {n:,} ({', '.join(f'{k} {v:,}' for k, v in by_src.items())}); window ~first 180 s")
    print(f"outside LP = an add (SOL + tokens in) by a wallet other than the creator, >= {a.min_out_sol:g} SOL\n")

    out_pools = groups["outside LP"]
    if out_pools:
        sols = [sum(x[2] for x in F[p]["out_adds"]) for p in out_pools]
        ages = [min(x[0] for x in F[p]["out_adds"]) - F[p]["t0"] for p in out_pools]
        rel = [sum(x[2] for x in F[p]["out_adds"]) / max(F[p]["out_adds"][0][3], 1e-9) for p in out_pools]
        adders = {x[1] for p in out_pools for x in F[p]["out_adds"]}
        also_bought = sum(1 for p in out_pools if any(x[1] in F[p]["buyers"] for x in F[p]["out_adds"]))
        adder_pulled = sum(1 for p in out_pools if F[p]["puller"] in {x[1] for x in F[p]["out_adds"]})
        adder_creator_elsewhere = sum(1 for w in adders if creators.get(w))
        multi = sum(1 for w, c in Counter(w for p in out_pools for w in {x[1] for x in F[p]["out_adds"]}).items()
                    if c >= 3)
        print(f"OUTSIDE LP pools: {len(out_pools):,} ({pct(len(out_pools), n)}); distinct outside adders "
              f"{len(adders):,}, adders seen adding in >= 3 pools {multi:,}, adders who created other pools "
              f"{adder_creator_elsewhere:,}")
        print(f"  outside SOL added: median {statistics.median(sols):.2f}, mean {statistics.mean(sols):.2f}; "
              f"vs pool SOL before the add median x{statistics.median(rel):.2f}; first add at median "
              f"{statistics.median(ages):.0f} s after the first tx")
        print(f"  adder also bought in the pool {pct(also_bought, len(out_pools))}; the pool's in-window puller "
              f"was an outside adder {pct(adder_pulled, len(out_pools))}")
    print()

    hdr = (f"{'group':24s} {'pools':>7s} {'pull<180s':>9s} {'scorer pulled':>13s} {'<=6 min':>8s} {'<=1 h':>7s}"
           f" {'chain alive':>11s} {'alive 24h (read)':>17s}")
    print(hdr)
    for g, ps in groups.items():
        k = len(ps)
        win = sum(1 for p in ps if F[p]["pull_t"] is not None)
        sp = [p for p in ps if p in pulled]
        sc = [p for p in sp if pulled[p]]
        ct = {p: pools[p][0] for p in ps}
        s6 = sum(1 for p in sc if ct[p] and float(pulled[p]) - ct[p] <= 360)
        s60 = sum(1 for p in sc if ct[p] and float(pulled[p]) - ct[p] <= 3600)
        ch = [p for p in ps if p in chain]
        ca = sum(1 for p in ch if chain[p].get("state") == "alive")
        sv = [p for p in ps if p in surv and surv[p].get("status") == "ok"]
        sa = sum(1 for p in sv if surv[p].get("alive"))
        print(f"{g:24s} {k:7,d} {pct(win, k):>9s} {pct(len(sc), len(sp)):>13s} {pct(s6, len(sp)):>8s} "
              f"{pct(s60, len(sp)):>7s} {pct(ca, len(ch)):>11s} {pct(sa, len(sv)):>11s} n{len(sv):<5d}")
    print("  (scorer columns over pools present in --pulled; chain / 24 h columns over pools in those files)")

    if oc:
        print("\nsurvivor outcomes (hmsurv daily closes; best close / first close after day 1):")
        for g, ps in groups.items():
            xs = []
            for p in ps:
                r = oc.get(p)
                if not r:
                    continue
                c = [x for x in r["c"] if x[0] >= pools[p][0] + 86400]
                if len(c) >= 2 and float(c[0][4]) > 0:
                    xs.append(max(float(x[4]) for x in c) / float(c[0][4]))
            if xs:
                print(f"  {g:24s} n {len(xs):4d}  median x{statistics.median(xs):.2f}  >=10x "
                      f"{sum(1 for x in xs if x >= 10)}")
            else:
                print(f"  {g:24s} n    0")

    print(f"\ntop {a.top} outside-LP pools by outside SOL:")
    rows = sorted(out_pools, key=lambda p: -sum(x[2] for x in F[p]["out_adds"]))[:a.top]
    for p in rows:
        f = F[p]
        ws = sorted({x[1] for x in f["out_adds"]})
        s = sum(x[2] for x in f["out_adds"])
        pt = pulled.get(p)
        tags = []
        if f["puller"] in ws:
            tags.append("adder pulled")
        if any(creators.get(w) for w in ws):
            tags.append("adder creates pools")
        if f["pull_t"] is not None:
            tags.append(f"pull in window +{f['pull_t'] - f['t0']:.0f}s")
        if pt:
            tags.append(f"scorer pull +{(float(pt) - pools[p][0]) / 60:.0f} min")
        st = chain.get(p, {}).get("state")
        if st:
            tags.append(f"chain {st}")
        print(f"  {p}  out {s:7.2f} SOL from {len(ws)} wallet(s) {ws[0][:8]}..  {', '.join(tags)}")

    if a.out:
        tmp = a.out + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({g: ps for g, ps in groups.items()}, fh)
        os.replace(tmp, a.out)
        print(f"\nwrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
