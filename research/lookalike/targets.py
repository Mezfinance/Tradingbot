"""Look-alike wallet targets (12-07, Jerome: "someone is watching their pools and pressing rug in some cases; how close
can we get to the operator's wallet address?"). Read only, free, runs on the Mac where the flows files are.

Theory under test: some hand-made pumpswap operators watch their pools on a screen and pull by hand when an outside
wallet buys. Trading tools show a wallet as its first 4 and last 4 base58 characters, so a buy from a wallet that
matches one of the operator's OWN wallets on 4+4 may pass as theirs. This script picks which of their wallets to copy.

A wallet is an operator's own when it trades in >= --min-share of that operator's pools (and >= 3 of them) and in few
pools of anyone else (<= --max-other). Roles: creator (funded the empty SOL vault), puller (sent an LP withdrawal that
took >= 50% of pool SOL), wash (bought in the pool). Operator = pool creator, or with --by cluster creators joined by a
shared private wallet (research/tenx/opscript.py cluster_creators).

For each target the script prints how many of the operator's pools it showed up in, when it was last seen, how often
the operator's pools get pulled (LP rows inside the flows window, plus watch.db pulled_ts from --ops), and the
expected number of keys to grind for a 4+4 match. The first character of a Solana address is not uniform (a 44-char
address can only start with 1..J), so the prefix odds are computed exactly per target; the last 4 are uniform (58^-4).

It writes --out targets.json (the ranked list; public addresses only) and --patterns grind_pairs.txt (one
"PREFIX SUFFIX WALLET" line per target, the grinder's input). The look-alikes are for trading in the operator's own
pools only: never receive funds from anyone else with them, never send to or message anyone with them.

    python research/lookalike/targets.py --flows flows-hist.jsonl flows-cache.jsonl [--ops ops.json.gz] \\
        [--recent-days 7] [--top 40] --out targets.json --patterns grind_pairs.txt > targets.out
"""
import argparse
import gzip
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from tradingbot import absmove_lead as al  # noqa: E402

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
IDX = {c: i for i, c in enumerate(B58)}
PULL_FRAC = 0.5          # an LP withdrawal row that takes >= 50% of pool SOL = a pull
OUTSIDE_MIN_SOL = 0.05   # an outside buy worth noticing


# ------------------------------------------------------------------ grind odds

def prefix_prob(prefix):
    """P(a uniform 32-byte public key's base58 starts with `prefix`). Exact over every address length."""
    if not prefix or prefix[0] == "1":
        return None              # leading '1' = a leading zero byte; never a real operator target
    k = len(prefix)
    pv = 0
    for c in prefix:
        pv = pv * 58 + IDX[c]
    top = 1 << 256
    tot = 0
    for length in range(k, 46):
        lo, hi = pv * 58 ** (length - k), (pv + 1) * 58 ** (length - k)
        lo, hi = max(lo, 58 ** (length - 1)), min(hi, top)
        if hi > lo:
            tot += hi - lo
    return tot / top


def match_prob(addr, k_pre=4, k_suf=4):
    p = prefix_prob(addr[:k_pre])
    return None if p is None else p * 58.0 ** -k_suf


# ------------------------------------------------------------------ data

def creator_of(rec):
    if rec.get("creator"):
        return rec["creator"]
    for t in rec.get("txs") or []:
        if len(t) > 6 and t[4] and t[4] > 0 and t[6] == t[4]:
            return t[2]
    txs = rec.get("txs") or []
    return txs[0][2] if txs else None


def pool_facts(rec):
    """(creator, {wallet: Counter(role)}, puller or None, pull_t or None, outside buys before the pull [(t, wallet, sol)],
    buy SOL per wallet)."""
    txs = [t for t in rec.get("txs") or [] if len(t) > 6 and t[2] and not (len(t) > 8 and t[8] is True)]
    cr = creator_of(rec)
    roles = defaultdict(Counter)
    buy_sol = defaultdict(float)
    if cr:
        roles[cr]["creator"] += 1
    prev_sol = None
    puller = pull_t = None
    for t in sorted(txs, key=lambda r: (r[1] or 0, r[0] or 0)):
        _ts, _slot, w, d_tok, d_sol, _tok_after, sol_after = t[:7]
        if d_sol is not None and d_sol > 0 and d_tok is not None and d_tok < 0:
            roles[w]["buy"] += 1
            buy_sol[w] += d_sol
        elif d_sol is not None and d_sol < 0 and d_tok is not None and d_tok > 0:
            roles[w]["sell"] += 1
        elif d_sol is not None and d_sol < 0 and d_tok is not None and d_tok < 0:
            roles[w]["lp_out"] += 1
            if pull_t is None and prev_sol and -d_sol >= PULL_FRAC * prev_sol:
                puller, pull_t = w, t[0]
                roles[w]["puller"] += 1
        if sol_after is not None:
            prev_sol = sol_after
    return cr, roles, puller, pull_t, buy_sol, txs


def load(paths):
    comb = al.Combined(paths)
    out = []
    for m in comb.metas:
        have = comb._src.get(m["pool"])
        rec = have.get(m["pool"]) if have is not None else None       # untrimmed: wallets over the whole window
        if not rec or not rec.get("txs") or len(rec["txs"][0]) < 7:
            continue
        out.append((m["pool"], float(m.get("create_ts") or rec.get("create_ts") or 0.0), rec))
    return comb, out


# ------------------------------------------------------------------ main

def run(a):
    comb, pools = load(a.flows)
    for p, n, k in comb.per_file:
        print(f"flows {p}: {n} pools, {k} new")
    ops = {}
    if a.ops:
        opn = gzip.open if a.ops.endswith(".gz") else open
        with opn(a.ops, "rt") as fh:
            ops = json.load(fh)
    facts = {}
    w_pools = defaultdict(set)
    for pool, ts, rec in pools:
        cr, roles, puller, pull_t, buy_sol, txs = pool_facts(rec)
        if not cr:
            continue
        o = ops.get(pool) or {}
        pulled_ts = o.get("pulled_ts")
        facts[pool] = {"ts": ts, "op": cr, "roles": roles, "puller": puller, "pull_t": pull_t,
                       "pulled_ops": (pulled_ts not in (None, 0)) if o else None, "buy_sol": buy_sol, "txs": txs,
                       "funder": o.get("funder")}
        for w in roles:
            w_pools[w].add(pool)
    if not facts:
        print("no pools with per-tx wallets")
        return 1
    if a.by == "cluster":
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "opscript", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tenx", "opscript.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cluster_creators = mod.cluster_creators
        prof = {q: {"op": f["op"]} for q, f in facts.items()}
        recs = {q: {"txs": f["txs"]} for q, f in facts.items()}
        root = cluster_creators(prof, recs, a.cluster_max_pools)
        for f in facts.values():
            f["op"] = root.get(f["op"], f["op"])
    elif a.by == "funder":
        for f in facts.values():
            f["op"] = f["funder"] or f["op"]

    t_end = max(f["ts"] for f in facts.values())
    recent_cut = t_end - a.recent_days * 86400
    by_op = defaultdict(list)
    for q, f in facts.items():
        by_op[f["op"]].append(q)
    # one-off wallets: the 'outside buyer' stand-in (in <= 2 pools of the whole data)
    oneoff = {w for w, qs in w_pools.items() if len(qs) <= 2}

    print(f"\n{len(facts)} pools, {len(by_op)} operators (by {a.by}); data ends "
          f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(t_end))} UTC; recent = last {a.recent_days:g} d")
    sizes = Counter(min(len(v), 20) for v in by_op.values())
    print("pools per operator: " + ", ".join(f"{k if k < 20 else '20+'}: {sizes[k]}" for k in sorted(sizes)))

    rows = []
    for op, qs in by_op.items():
        if len(qs) < a.min_pools:
            continue
        qs.sort(key=lambda q: facts[q]["ts"])
        recent = [q for q in qs if facts[q]["ts"] >= recent_cut]
        pulled_rows = sum(1 for q in qs if facts[q]["pull_t"] is not None)
        ops_known = [facts[q]["pulled_ops"] for q in qs if facts[q]["pulled_ops"] is not None]
        # pulled after an outside buy: a one-off wallet bought >= OUTSIDE_MIN_SOL before the in-window pull
        after_out = 0
        for q in qs:
            f = facts[q]
            if f["pull_t"] is None:
                continue
            if any(t[2] in oneoff and t[4] and t[4] >= OUTSIDE_MIN_SOL and t[3] < 0 and t[0] <= f["pull_t"]
                   for t in f["txs"]):
                after_out += 1
        # the operator's own wallets
        cnt = Counter()
        role_of = defaultdict(Counter)
        last = {}
        for q in qs:
            for w, rc in facts[q]["roles"].items():
                cnt[w] += 1
                role_of[w].update(rc)
                last[w] = max(last.get(w, 0.0), facts[q]["ts"])
        own_q = set(qs)
        for w, n in cnt.items():
            share = n / len(qs)
            if n < 3 or share < a.min_share:
                continue
            other = len(w_pools[w] - own_q)
            if other > a.max_other:
                continue
            p = match_prob(w)
            if p is None:
                continue
            rc = role_of[w]
            role = "+".join(r for r in ("creator", "puller", "lp_out", "buy", "sell") if rc.get(r))
            rec_n = sum(1 for q in recent if w in facts[q]["roles"])
            rows.append({
                "wallet": w, "operator": op, "role": role, "op_pools": len(qs), "op_recent_pools": len(recent),
                "pools_with_wallet": n, "share": round(share, 3), "recent_pools_with_wallet": rec_n,
                "other_pools": other, "buys": rc.get("buy", 0),
                "med_buy_sol": round(statistics.median([facts[q]["buy_sol"][w] for q in qs
                                                        if facts[q]["buy_sol"].get(w)] or [0.0]), 4),
                "last_seen": time.strftime("%Y-%m-%d %H:%M", time.gmtime(last[w])),
                "pulled_in_window": pulled_rows, "pulled_after_outside_buy": after_out,
                "pulled_ops": f"{sum(ops_known)}/{len(ops_known)}" if ops_known else "",
                "pools_per_day_recent": round(len(recent) / a.recent_days, 2),
                "match_prob": p, "keys_expected": 1.0 / p,
            })
    # rank: active now first, then wallet in most recent pools, then how often the operator pulls after outsiders
    rows.sort(key=lambda r: (-r["recent_pools_with_wallet"], -r["pulled_after_outside_buy"], -r["share"],
                             r["keys_expected"]))
    top = rows[:a.top]
    print(f"\n{len(rows)} own wallets of operators with >= {a.min_pools} pools (share >= {a.min_share:g}, "
          f"other pools <= {a.max_other}); top {len(top)}:")
    hdr = (f"{'wallet':<46}{'role':<22}{'op':>4}{'rec':>5}{'in':>4}{'rin':>5}{'oth':>4}{'medbuy':>8}"
           f"{'pull':>5}{'p>out':>6}{'opsP':>8}{'last seen':>18}{'keys(1e12)':>12}")
    print(hdr)
    for r in top:
        print(f"{r['wallet']:<46}{r['role'][:21]:<22}{r['op_pools']:>4}{r['op_recent_pools']:>5}"
              f"{r['pools_with_wallet']:>4}{r['recent_pools_with_wallet']:>5}{r['other_pools']:>4}"
              f"{r['med_buy_sol']:>8.3f}{r['pulled_in_window']:>5}{r['pulled_after_outside_buy']:>6}"
              f"{r['pulled_ops']:>8}{r['last_seen']:>18}{r['keys_expected'] / 1e12:>12.1f}")
    print("columns: op = operator pools, rec = operator pools in the recent window, in / rin = pools (recent) the wallet "
          "traded in, oth = pools of other operators it traded in, pull = pools pulled inside the flows window, "
          "p>out = of those, pulled after a one-off wallet bought >= 0.05 SOL, opsP = watch.db pulled/scored, "
          "keys = expected keys to grind for this one 4+4 match")
    if top:
        tot_p = sum(r["match_prob"] for r in top)
        print(f"\nall {len(top)} targets ground together: one hit every {1 / tot_p / 1e12:.2f}e12 keys on average")
        for rate in a.rates:
            one = statistics.median([r["keys_expected"] for r in top]) / rate / 3600
            allh = 1 / tot_p / rate / 3600
            print(f"  at {rate / 1e6:,.0f}M keys/s: median single target {one:,.1f} h; any of the {len(top)} "
                  f"targets {allh:,.2f} h per hit")
    if a.out:
        with open(a.out, "w") as fh:
            json.dump(top, fh, indent=1)
        print(f"wrote {a.out}")
    if a.patterns:
        with open(a.patterns, "w") as fh:
            for r in top:
                fh.write(f"{r['wallet'][:4]} {r['wallet'][-4:]} {r['wallet']}\n")
        print(f"wrote {a.patterns} ({len(top)} pairs)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--ops", help="ops.json.gz from research/tenx/export_ops.py (pulled_ts, funder)")
    ap.add_argument("--by", choices=("creator", "cluster", "funder"), default="creator")
    ap.add_argument("--cluster-max-pools", type=int, default=30)
    ap.add_argument("--min-pools", type=int, default=3, help="operators with at least this many pools")
    ap.add_argument("--min-share", type=float, default=0.5, help="wallet must trade in this share of the operator's pools")
    ap.add_argument("--max-other", type=int, default=2, help="max pools of OTHER operators the wallet traded in")
    ap.add_argument("--recent-days", type=float, default=7.0)
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--rates", type=lambda s: [float(x) for x in s.split(",")], default=[77e6, 616e6],
                    help="keys/s for the time table (77M = one RTX 4090, 616M = 8x4090, SolVanityCL FAQ)")
    ap.add_argument("--out")
    ap.add_argument("--patterns")
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
