"""Repeat operators: do the same operator's pools repeat a script we can trade at a 2-4 slot hold? (12-07, Jerome:
"a bot operator may run the same clock in each pool they start", "maybe there's always a buy in a particular slot
with one operator", "other identifying features that work across the same operator's pools".) Read only, free.

Input: per-tx flows files that start at pool creation (helius.launch_record shape: flows-hist.jsonl from
fetch_grad, flows-cache.jsonl from watch.db), rows [t, slot, payer, d_tok, d_sol, tok_after, sol_after].
--by cluster (12-07, free): creators joined into one operator when their pools share a 'private' wallet (a wallet
seen in 2..--cluster-max-pools pools; public cross-pool bots trade in many more), union-find; Part 1 prints the result.
Optional --ops ops.json.gz (research/tenx/export_ops.py on a watch.db copy): creator funder, name/symbol, pull time.

Operator = the pool's creator (the wallet that funded the empty SOL vault, as launch_record), or with --by funder the
creator's funder (needs --ops). Every test is causal: a pool only uses the operator's pools created BEFORE it.
Offsets are slots after the creation slot C0. An "up leg" is a slot whose closing price is above the previous one.

Part 1  linkage: operators, pools per operator, how many pools have 1/2/3+ earlier pools from the same operator.
Part 2  stability: for each pool feature, how alike consecutive pools of one operator are vs random pairs of pools
        (median |relative diff|, or same-value rate); up-leg offset sets (Jaccard, and the share of the previous
        pool's up-leg offsets that are up legs again); modal clock gap.
Part 3  trade tests (entry front of N+1 = end-of-N price, exit end of N+h, h = 2/3/4; 1% round trip, constant-product
        impact at 0.2/0.5/1% of pool SOL, --fixed-sol per trade, LP pull or SOL <= 50% of entry = -100%):
          script k/m     offsets where the operator had an up leg in >= k of its m most recent earlier pools; decide
                         at C0 + o - 1 so the predicted buy is the first slot of the hold
          script shuffle the same offsets applied to a pool of ANOTHER operator created nearby (control)
          op clock 2     a pool's up leg whose gap from the previous up leg equals the operator's modal gap from
                         earlier pools (>= 50% of their gaps) -> next buy predicted at + gap
          op clock 1     every up leg once the operator's clock is known -> next buy at + gap (one leg, not two)
          clock buys 2/3/4  the generic wash_rhythm rules in the same pools (baseline)
          wallet clock x a buy by a wallet that ran an even clock (>= 4 buys, gaps within 1) in an EARLIER pool of any
                         operator -> its next buy at + its gap (Jerome's same-bot-across-pools reading)
          script big k/m offsets where the operator had an up leg of >= BIG (4%) in >= k of its m most recent pools
          wallet slot k/m  (12-07, Jerome: wash bots that buy across pools at the same timing) once a wallet is seen in
                         the pool, its buy offsets from C0 that repeated in >= k of its m most recent earlier pools (of
                         ANY operator) -> fire one slot before each still-ahead offset
          wallet rel k/m the same with offsets counted from the wallet's FIRST tx in each pool (a bot that joins at a
                         random time, then buys at a fixed delay after it joins); 'big' = only buys whose own price
                         impact was >= BIG_W (3%) in those pools; 'wallet rel shuffle' = the rel 2/3 delays applied
                         from another wallet's first tx in the same pool (control)
        Each row: n, pools, operators, next leg up / down / none, median and mean mid return, net SOL per trade at
        0.5% of pool after the fixed cost, both time halves (pool create time), fires per 1,000 pools.
Part 4  open feature sweep on 'clock buys 2' and 'script' fires at hold 3: each operator-history feature (earlier
        pools' count, mean fire return, pull rate, lifetime, seed SOL, ...) split in terciles, mean net SOL per
        tercile in both halves. A feature is worth chasing only if one tercile is positive in both halves.

Walk-forward (12-07, Jerome: a live runner would learn operators on the go): a pool is learned from (operator history,
script offsets, wallet clocks) only after its whole --window-s (180 s) has passed, so every fire uses only what an
online learner would already have recorded.

Mid-to-mid on untouched pools: hypotheses only (CLAUDE.md conventions).

    python research/tenx/opscript.py --flows flows-hist.jsonl flows-cache.jsonl [--ops ops.json.gz] \\
        [--fixed-sol 0.0025] [--holds 2,3,4] [--by creator|funder] > opscript.out
"""
import argparse
import bisect
import gzip
import heapq
import json
import math
import os
import random
import statistics
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from tradingbot import absmove_lead as al  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402
from tradingbot import wash_rhythm as wr  # noqa: E402

MAX_OFF = 450                 # ~180 s of slots
SIZES = (0.002, 0.005, 0.01)
MAIN_SIZE = 0.005
BIG = 0.04                    # 'big' operator up leg (slot close / previous close - 1)
DUST = 0.001                  # up legs below 0.1% are fee / rounding noise, ignored for leg-size features
BIG_W = 0.03                 # 'big' wallet buy (own constant-product price impact)
REL_MAX = 60                  # wallet rel delays considered (slots after the wallet's first tx)
WALLET_HIST = 5               # earlier pools kept per wallet


# ------------------------------------------------------------------ pool profiles

def creator_of(rec):
    if rec.get("creator"):
        return rec["creator"]
    for t in rec.get("txs") or []:
        if len(t) > 6 and t[4] and t[4] > 0 and t[6] == t[4]:
            return t[2]
    txs = rec.get("txs") or []
    return txs[0][2] if txs else None


def seed_row(rec):
    for t in rec.get("txs") or []:
        if len(t) > 6 and t[4] and t[4] > 0 and t[6] == t[4]:
            return t
    return None


def profile(pool, rec, ser, ops):
    txs = [t for t in rec.get("txs") or [] if len(t) > 6 and t[1] is not None]
    if not txs:
        return None
    sd = seed_row(rec)
    c0 = sd[1] if sd else txs[0][1]
    cr = creator_of(rec)
    up = [(s - c0) for s, sg, _r, _d in ser.legs if sg > 0 and 0 <= s - c0 <= MAX_OFF]
    gaps = [b - a for a, b in zip(up, up[1:]) if 1 <= b - a <= 10]
    gc = Counter(gaps)
    g, gn = gc.most_common(1)[0] if gc else (None, 0)
    # non-dust up legs only: most slot-level 'legs' are fee / rounding moves of ~1e-6, which made the median
    # meaningless (12-07 run: op_prev_med_leg cuts 4.6e-07 / 6.6e-05, every bigop row empty)
    ups_rel = [r for s, sg, r, _d in ser.legs if sg > 0 and r >= DUST and 0 <= s - c0 <= MAX_OFF]
    in_c0 = [t for t in txs if t[1] == c0]
    first3 = {t[2] for t in txs if c0 <= t[1] <= c0 + 2 and t[2]}
    sells = [t[1] - c0 for t in txs if t[4] is not None and t[4] < 0]
    o = (ops or {}).get(pool) or {}
    name = o.get("name") or ""
    f = {
        "seed_sol": sd[6] if sd else None,
        "seed_tok": sd[5] if sd else None,
        "c0_txs": len(in_c0),
        "c0_creator_buys": sum(1 for t in in_c0 if t[2] == cr and t[4] and t[4] > 0 and t is not sd),
        "payers_first3": len(first3),
        "first_sell_off": sells[0] if sells else None,
        "n_up_450": len(up),
        "modal_gap": g,
        "gap_share": (gn / len(gaps)) if gaps else None,
        "med_up_leg": statistics.median(ups_rel) if ups_rel else None,
        "big_leg_share": (sum(1 for r in ups_rel if r >= BIG) / len(ups_rel)) if ups_rel else None,
        "lifetime_s": txs[-1][0] - txs[0][0],
        "hour": int(((rec.get("create_ts") or 0) % 86400) // 3600),
        "name_len": len(name) if name else None,
        "name_digits": (sum(ch.isdigit() for ch in name) > 0) if name else None,
        "funder": o.get("funder"),
        "pulled": (o.get("pulled_ts") not in (None, 0)) if o else None,
    }
    upbig = {(s - c0) for s, sg, r, _d in ser.legs if sg > 0 and r is not None and r >= BIG and 0 <= s - c0 <= MAX_OFF}
    return {"pool": pool, "op": cr, "c0": c0, "ts": rec.get("create_ts") or 0.0, "up": set(up), "upbig": upbig,
            "f": f}


def buy_impact(t):
    """Price impact of one buy row [t, slot, payer, d_tok, d_sol, tok_after, sol_after] on a constant-product pool."""
    d, after = t[4], t[6]
    if not d or d <= 0 or not after or after - d <= 0:
        return 0.0
    return (after / (after - d)) ** 2 - 1.0


def wallet_timing(rec, c0):
    """{wallet: (abs offsets, rel offsets, abs big offsets, rel big offsets)} of each wallet's buys in one pool.
    abs = slots after C0 (1..MAX_OFF); rel = slots after the wallet's first tx in the pool (1..REL_MAX)."""
    first, out = {}, {}
    for t in rec.get("txs") or []:
        if len(t) < 7 or not t[2] or t[1] is None:
            continue
        w = t[2]
        if w not in first:
            first[w] = t[1]
        if t[4] and t[4] > 0:
            a = t[1] - c0
            r = t[1] - first[w]
            big = buy_impact(t) >= BIG_W
            o = out.setdefault(w, (set(), set(), set(), set()))
            if 1 <= a <= MAX_OFF:
                o[0].add(a)
                if big:
                    o[2].add(a)
            if 1 <= r <= REL_MAX:
                o[1].add(r)
                if big:
                    o[3].add(r)
    return out


def cluster_creators(prof, recs, max_pools):
    """{creator: root}: creators whose pools share a wallet seen in 2..max_pools pools (union-find)."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    w_pools = defaultdict(set)
    for q, rec in recs.items():
        for t in rec.get("txs") or []:
            if len(t) > 2 and t[2]:
                w_pools[t[2]].add(q)
    for _w, qs in w_pools.items():
        if 2 <= len(qs) <= max_pools:
            cs = list({prof[q]["op"] for q in qs})
            for c in cs[1:]:
                ra, rb = find(cs[0]), find(c)
                if ra != rb:
                    parent[rb] = ra
    return {c: find(c) for c in {p["op"] for p in prof.values()}}


# ------------------------------------------------------------------ trades

def row_for(ser, pool, n, h, cost):
    t = ser.trade(n, h, cost)
    if t is None:
        return None
    return {"pool": pool, "ret": t[0], "leg": t[1], "sol": ser.sol_at(n), "nxt": wr.next_leg_sign(ser, n, h)}


def summarize(name, rows, fixed, cost, half_ts, n_pools, ops_of):
    if not rows:
        return f"  {name:<18} n     0"
    rets = [r["ret"] for r in rows]
    nx = Counter(r["nxt"] for r in rows)
    sized = wr.fixed_cost_rets(rows, cost, MAIN_SIZE, fixed)
    sol = [q for _r, q in sized]
    h1 = [q for r, (_x, q) in zip([r for r in rows if r["sol"]], sized) if r["ts"] < half_ts]
    h2 = [q for r, (_x, q) in zip([r for r in rows if r["sol"]], sized) if r["ts"] >= half_ts]
    m = lambda xs: (sum(xs) / len(xs)) if xs else float("nan")  # noqa: E731
    pools = {r["pool"] for r in rows}
    return (f"  {name:<18} n {len(rows):5d} pools {len(pools):4d} ops {len({ops_of[p] for p in pools}):4d}  "
            f"next up {100 * nx[1] / len(rows):3.0f}% down {100 * nx[-1] / len(rows):3.0f}% none "
            f"{100 * nx[0] / len(rows):3.0f}%  mid med {100 * statistics.median(rets):+5.1f}% mean "
            f"{100 * m(rets):+5.1f}%  |  0.5%+fixed SOL/trade {m(sol):+.4f}  halves {m(h1):+.4f} / {m(h2):+.4f}  "
            f"traps {sum(1 for x in rets if x <= -0.999)}  per 1k pools {1000 * len(rows) / max(1, n_pools):.0f}")


def sized_table(name, rows, fixed, cost):
    out = []
    for fr in SIZES:
        s = [q for _r, q in wr.fixed_cost_rets(rows, cost, fr, fixed)]
        if s:
            out.append(f"{fr * 100:g}%: {sum(s) / len(s):+.4f}")
    return f"    {name:<18} SOL/trade by size  " + "  ".join(out) if out else ""


def even_wallet_clocks(rec):
    """{wallet: gap} for wallets with >= 4 buys whose gaps are within 1 slot of each other (in this pool)."""
    buys = defaultdict(list)
    for t in rec.get("txs") or []:
        if len(t) > 6 and t[2] and t[4] and t[4] > 0 and t[1] is not None:
            if not buys[t[2]] or buys[t[2]][-1] != t[1]:
                buys[t[2]].append(t[1])
    out = {}
    for w, ss in buys.items():
        if len(ss) >= 4:
            gaps = [b - a for a, b in zip(ss, ss[1:])]
            if min(gaps) >= 1 and max(gaps) - min(gaps) <= 1 and max(gaps) <= 30:
                out[w] = int(statistics.median(gaps))
    return out


# ------------------------------------------------------------------ main

def rel_diff(a, b):
    if a is None or b is None:
        return None
    if isinstance(a, bool) or isinstance(b, bool) or isinstance(a, str):
        return 0.0 if a == b else 1.0
    d = max(abs(a), abs(b))
    return abs(a - b) / d if d else 0.0


def terciles(vals):
    xs = sorted(v for v in vals if v is not None)
    if len(xs) < 9:
        return None
    return xs[len(xs) // 3], xs[2 * len(xs) // 3]


def run(a):
    cost = a.cost_pct / 100.0
    holds = [int(x) for x in a.holds.split(",")]
    ops = None
    if a.ops:
        op = gzip.open if a.ops.endswith(".gz") else open
        with op(a.ops, "rt") as fh:
            ops = json.load(fh)
    comb = al.Combined(a.flows)
    out = [f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file]
    prof, sers, recs = {}, {}, {}
    for m in comb.metas:
        rec = comb.get(m["pool"])
        if not rec or not rec.get("txs") or len(rec["txs"][0]) < 7:
            continue
        flow = fl.slot_flow(rec)
        if not flow:
            continue
        ser = wr.Series(flow)
        p = profile(m["pool"], rec, ser, ops)
        if not p or not p["op"]:
            continue
        if a.by == "funder":
            p["op"] = p["f"]["funder"] or p["op"]
        p["ts"] = m.get("create_ts") or p["ts"]
        prof[m["pool"]], sers[m["pool"]], recs[m["pool"]] = p, ser, rec
    cluster_note = None
    if a.by == "cluster" and prof:
        n_cr = len({p["op"] for p in prof.values()})
        root = cluster_creators(prof, recs, a.cluster_max_pools)
        for p in prof.values():
            p["op"] = root[p["op"]]
        csz = Counter(Counter(root.values()).values())
        cluster_note = (f"  clusters: {n_cr} creators -> {len(set(root.values()))} operators (shared wallets seen in "
                        f"2..{a.cluster_max_pools} pools); creators per operator: " +
                        ", ".join(f"{k}: {csz[k]}" for k in sorted(csz)[:10]) + f"  largest {max(csz)}")
    pools = sorted(prof, key=lambda q: prof[q]["ts"])
    n_pools = len(pools)
    ops_of = {q: prof[q]["op"] for q in pools}
    by_op = defaultdict(list)
    for q in pools:
        by_op[ops_of[q]].append(q)
    half_ts = prof[pools[n_pools // 2]]["ts"] if pools else 0
    out.append(f"pools with a creation-start per-tx rec: {n_pools}   operator key: {a.by}   guard ON "
               f"(min SOL {fl.MIN_SOL_RES:g})   fixed cost {a.fixed_sol} SOL/trade   holds {holds}")
    out.append("mid-to-mid on untouched pools: hypothesis only")

    # Part 1
    sizes = Counter(len(v) for v in by_op.values())
    prior = Counter(min(3, i) for v in by_op.values() for i in range(len(v)))
    out += ["", "PART 1  LINKAGE",
            f"  operators {len(by_op)}; pools per operator: " + ", ".join(
                f"{k}: {sizes[k]}" for k in sorted(sizes)[:12]) + (" ..." if len(sizes) > 12 else ""),
            f"  pools by earlier same-operator pools in the file: 0: {prior[0]}  1: {prior[1]}  2: {prior[2]}  "
            f"3+: {prior[3]}",
            "  top operators: " + ", ".join(f"{o[:8]} {len(v)}" for o, v in
                                             sorted(by_op.items(), key=lambda kv: -len(kv[1]))[:8])]
    if cluster_note:
        out.append(cluster_note)

    # Part 2
    rng = random.Random(7)
    feats = list(next(iter(prof.values()))["f"].keys()) if prof else []
    out += ["", "PART 2  STABILITY (consecutive pools of one operator vs random pairs; lower = more alike)",
            f"  {'feature':<16} {'same-op med':>11} {'random med':>11} {'n pairs':>8}"]
    pairs = [(v[i - 1], v[i]) for v in by_op.values() for i in range(1, len(v))]
    rpairs = [tuple(rng.sample(pools, 2)) for _ in range(max(200, 3 * len(pairs)))] if n_pools > 2 else []
    for k in feats:
        s = [d for x, y in pairs if (d := rel_diff(prof[x]["f"][k], prof[y]["f"][k])) is not None]
        r = [d for x, y in rpairs if (d := rel_diff(prof[x]["f"][k], prof[y]["f"][k])) is not None]
        if s and r:
            out.append(f"  {k:<16} {statistics.median(s):11.3f} {statistics.median(r):11.3f} {len(s):8d}"
                       f"   (mean {sum(s) / len(s):.3f} vs {sum(r) / len(r):.3f})")

    def jac(x, y):
        u = prof[x]["up"] | prof[y]["up"]
        return len(prof[x]["up"] & prof[y]["up"]) / len(u) if u else None

    def again(x, y):
        return len(prof[x]["up"] & prof[y]["up"]) / len(prof[x]["up"]) if prof[x]["up"] else None
    for nm, fn in (("up-offset Jaccard", jac), ("prev offsets again", again)):
        s = [d for x, y in pairs if (d := fn(x, y)) is not None]
        r = [d for x, y in rpairs if (d := fn(x, y)) is not None]
        if s and r:
            out.append(f"  {nm:<16} same-op mean {sum(s) / len(s):.3f} vs random {sum(r) / len(r):.3f} "
                       f"(higher = more alike; n {len(s)})")

    # Part 3
    rules = defaultdict(lambda: defaultdict(list))        # rule -> h -> rows
    seen_wallet_clock = {}                                # wallet -> gap from earlier pools
    wallet_hist = defaultdict(list)                       # wallet -> wallet_timing tuples of its earlier pools
    op_hist = defaultdict(list)                           # op -> earlier pools (time order)
    pool_fire_ret = {}                                    # pool -> mean clock-buys-2 mid return at hold 3
    feat_rows = defaultdict(list)                         # (rule) -> rows with op-history features at hold 3
    by_ts = [prof[q]["ts"] for q in pools]
    pending = []                                          # (ts when fully observed, pool): walk-forward learning
    for q in pools:
        p, ser, rec = prof[q], sers[q], recs[q]
        while pending and pending[0][0] <= p["ts"]:       # only pools whose whole window ended before this one
            _t, done = heapq.heappop(pending)
            op_hist[ops_of[done]].append(done)
            for w, g in even_wallet_clocks(recs[done]).items():
                seen_wallet_clock[w] = g
            for w, tm in wallet_timing(recs[done], prof[done]["c0"]).items():
                h_ = wallet_hist[w]
                h_.append(tm)
                if len(h_) > WALLET_HIST:
                    del h_[0]
        op = p["op"]
        hist = op_hist[op]
        c0 = p["c0"]
        ohf = {"op_prev_pools": len(hist)}
        if hist:
            fr = [pool_fire_ret[x] for x in hist if x in pool_fire_ret]
            ohf["op_prev_fire_ret"] = sum(fr) / len(fr) if fr else None
            ohf["op_prev_lifetime"] = statistics.median(prof[x]["f"]["lifetime_s"] for x in hist)
            ohf["op_prev_n_up"] = statistics.median(prof[x]["f"]["n_up_450"] for x in hist)
            pl = [prof[x]["f"]["pulled"] for x in hist if prof[x]["f"]["pulled"] is not None]
            ohf["op_prev_pull_rate"] = (sum(pl) / len(pl)) if pl else None
            ml = [prof[x]["f"]["med_up_leg"] for x in hist if prof[x]["f"]["med_up_leg"] is not None]
            ohf["op_prev_med_leg"] = statistics.median(ml) if ml else None
            bs = [prof[x]["f"]["big_leg_share"] for x in hist if prof[x]["f"]["big_leg_share"] is not None]
            ohf["op_prev_big_share"] = (sum(bs) / len(bs)) if bs else None
        # operators whose earlier pools ran big up legs (median non-dust up leg), two cut levels
        big_ops = [t for t, cut in (("bigop2", 0.02), ("bigop4", BIG)) if (ohf.get("op_prev_med_leg") or 0) >= cut]
        ohf["seed_sol"] = p["f"]["seed_sol"]
        ohf["payers_first3"] = p["f"]["payers_first3"]
        ohf["c0_txs"] = p["f"]["c0_txs"]
        fired = set()

        def add(rule, n):
            if (rule, n) in fired:                        # one trade per rule per decision slot
                return
            fired.add((rule, n))
            for h in holds:
                r = row_for(ser, q, n, h, cost)
                if r is not None:
                    r["ts"] = p["ts"]
                    rules[rule][h].append(r)
                    if h == 3 and rule in ("clock buys 2", "script 2/3", "script 1/1", "op clock 2"):
                        feat_rows[rule].append(dict(r, **ohf))

        # script rules from the operator's earlier pools
        for k, mm in ((1, 1), (2, 2), (2, 3), (3, 3), (3, 5)):
            recent = hist[-mm:]
            if len(recent) < mm:
                continue
            cnt = Counter(o for x in recent for o in prof[x]["up"])
            offs = sorted(o for o, c in cnt.items() if c >= k and o >= 1)
            for o in offs:
                add(f"script {k}/{mm}", c0 + o - 1)
            if (k, mm) == (2, 3) and offs:                # control: same offsets in a nearby other-operator pool
                j = bisect.bisect_left(by_ts, p["ts"])
                cand = [pools[i] for i in range(max(0, j - 20), min(n_pools, j + 20))
                        if ops_of[pools[i]] != op and pools[i] != q]
                if cand:
                    z = rng.choice(cand)
                    zs, zc = sers[z], prof[z]["c0"]
                    for o in offs:
                        for h in holds:
                            r = row_for(zs, z, zc + o - 1, h, cost)
                            if r is not None:
                                r["ts"] = prof[z]["ts"]
                                rules["script shuffle"][h].append(r)
        for k, mm in ((1, 1), (2, 3)):                    # big operator legs at a repeated offset
            recent = hist[-mm:]
            if len(recent) < mm:
                continue
            cnt = Counter(o for x in recent for o in prof[x]["upbig"])
            for o in sorted(o for o, c in cnt.items() if c >= k and o >= 1):
                add(f"script big {k}/{mm}", c0 + o - 1)
        # operator clock from earlier pools
        gs = [prof[x]["f"]["modal_gap"] for x in hist if prof[x]["f"]["modal_gap"] and
              (prof[x]["f"]["gap_share"] or 0) >= 0.5]
        if gs:
            g = Counter(gs).most_common(1)[0][0]
            ups = [s for s, sg, _r, _d in ser.legs if sg > 0]
            ls = ser.leg_slots
            for i, s in enumerate(ups):
                n = s + g - 1
                j = bisect.bisect_right(ls, s)
                if j < len(ls) and ls[j] <= n:            # a leg already came before the decision slot
                    continue
                add("op clock 1", n)
                if i and s - ups[i - 1] == g:
                    add("op clock 2", n)
                    for t in big_ops:
                        add("op clock 2 " + t, n)
        # generic clocks
        fires = wr.pool_fires(ser, rec)
        cb2 = []
        for rule in ("clock buys 2", "clock buys 3", "clock buys"):
            for n in fires.get(rule, ()):
                add(rule if rule != "clock buys" else "clock buys 4", n)
                if rule != "clock buys 2":
                    for t in big_ops:
                        add((rule if rule != "clock buys" else "clock buys 4") + " " + t, n)
                if rule == "clock buys 2":
                    t = ser.trade(n, 3, cost)
                    if t:
                        cb2.append(t[0])
        if cb2:
            pool_fire_ret[q] = sum(cb2) / len(cb2)
        # same bot wallet across pools
        for t in rec.get("txs") or []:
            if len(t) > 6 and t[2] in seen_wallet_clock and t[4] and t[4] > 0 and t[1] is not None:
                g = seen_wallet_clock[t[2]]
                n = t[1] + g - 1
                j = bisect.bisect_right(ser.leg_slots, t[1])
                if j < len(ser.leg_slots) and ser.leg_slots[j] <= n:
                    continue
                add("wallet clock x", n)
        # same wallet, same timing across pools (any operator); a wallet counts once it has traded in this pool
        first_seen = {}
        for t in rec.get("txs") or []:
            if len(t) > 6 and t[2] and t[1] is not None and t[2] not in first_seen:
                first_seen[t[2]] = t[1]
        others = list(first_seen)
        for w, s0 in first_seen.items():
            wh = wallet_hist.get(w)
            if not wh:
                continue
            for k, mm in ((2, 3), (3, 3)):
                recent = wh[-mm:]
                if len(recent) < mm:
                    continue
                ca = Counter(o for x in recent for o in x[0])
                cr_ = Counter(o for x in recent for o in x[1])
                for o, c in ca.items():
                    if c >= k and c0 + o - 1 >= s0:
                        add(f"wallet slot {k}/{mm}", c0 + o - 1)
                rel = [d for d, c in cr_.items() if c >= k]
                for d in rel:
                    add(f"wallet rel {k}/{mm}", s0 + d - 1)
                if (k, mm) == (2, 3) and rel and len(others) > 1:
                    z = rng.choice(others)
                    if z != w:
                        for d in rel:
                            add("wallet rel shuffle", first_seen[z] + d - 1)
            for k, mm in ((1, 1), (2, 3)):
                recent = wh[-mm:]
                if len(recent) < mm:
                    continue
                ca = Counter(o for x in recent for o in x[2])
                cr_ = Counter(o for x in recent for o in x[3])
                for o, c in ca.items():
                    if c >= k and c0 + o - 1 >= s0:
                        add(f"wallet slot big {k}/{mm}", c0 + o - 1)
                for d, c in cr_.items():
                    if c >= k:
                        add(f"wallet rel big {k}/{mm}", s0 + d - 1)
        heapq.heappush(pending, (p["ts"] + a.window_s, q))

    order = ["script 1/1", "script 2/2", "script 2/3", "script 3/3", "script 3/5", "script shuffle",
             "script big 1/1", "script big 2/3", "op clock 2", "op clock 1", "clock buys 2", "clock buys 3",
             "clock buys 4", "op clock 2 bigop2", "clock buys 3 bigop2", "clock buys 4 bigop2", "op clock 2 bigop4",
             "clock buys 3 bigop4", "clock buys 4 bigop4", "wallet clock x", "wallet slot 2/3", "wallet slot 3/3", "wallet rel 2/3", "wallet rel 3/3",
             "wallet rel shuffle", "wallet slot big 1/1", "wallet slot big 2/3", "wallet rel big 1/1",
             "wallet rel big 2/3"]
    for h in holds:
        out += ["", f"PART 3  TRADES  hold {h}  (0.5% of pool SOL, 1% round trip, impact, {a.fixed_sol} SOL fixed; "
                    f"halves = pool create time before/after {half_ts:.0f})"]
        for rule in order:
            out.append(summarize(rule, rules[rule][h], a.fixed_sol, cost, half_ts, n_pools, ops_of))
        for rule in order:
            st = sized_table(rule, rules[rule][h], a.fixed_sol, cost)
            if st:
                out.append(st)

    # Part 4
    out += ["", "PART 4  FEATURE SWEEP at hold 3 (mean net SOL/trade at 0.5% + fixed, per tercile: all | half A | half B)"]
    for rule, rows in feat_rows.items():
        out.append(f"  {rule}: n {len(rows)}")
        keys = sorted({k for r in rows for k in r if k.startswith("op_") or k in ("seed_sol", "payers_first3",
                                                                                     "c0_txs")})
        for k in keys:
            cuts = terciles([r.get(k) for r in rows])
            if not cuts:
                continue
            cells = []
            for lab, lo, hi in (("low", -math.inf, cuts[0]), ("mid", cuts[0], cuts[1]), ("high", cuts[1], math.inf)):
                g = [r for r in rows if r.get(k) is not None and lo <= r[k] < hi]
                vals = []
                for part in (g, [r for r in g if r["ts"] < half_ts], [r for r in g if r["ts"] >= half_ts]):
                    s = [q for _r, q in wr.fixed_cost_rets(part, cost, MAIN_SIZE, a.fixed_sol)]
                    vals.append(f"{sum(s) / len(s):+.4f}" if s else "   nan ")
                cells.append(f"{lab} n{len(g)} " + "|".join(vals))
            out.append(f"    {k:<18} cuts {cuts[0]:.3g}/{cuts[1]:.3g}   " + "   ".join(cells))
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--ops", help="ops.json(.gz) from export_ops.py (funder, name, pull)")
    ap.add_argument("--by", choices=("creator", "funder", "cluster"), default="creator")
    ap.add_argument("--cluster-max-pools", type=int, default=8,
                    help="--by cluster: a shared wallet links creators only if it traded in at most this many pools")
    ap.add_argument("--holds", default="2,3,4")
    ap.add_argument("--fixed-sol", type=float, default=0.0025)
    ap.add_argument("--cost-pct", type=float, default=1.0)
    ap.add_argument("--min-sol-res", type=float, default=20.0)
    ap.add_argument("--window-s", type=float, default=180.0,
                    help="an earlier pool is learned from only once its whole window has passed (walk-forward)")
    a = ap.parse_args(argv)
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, a.min_sol_res
        text = run(a)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    print(text, flush=True)
    return text


if __name__ == "__main__":
    main()
