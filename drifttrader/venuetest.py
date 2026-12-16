"""Is one venue's lead in a drift book more than luck? (12-16, Jerome: MEXC best in fade15 by a lot.)

Read-only. Reads a book's trades (own rows; --history adds the recorder backfill + short-only predecessor via
trader.load_history), joins each close to its enter row (settlement T, coin, side, |f|), then per venue:
  n, mean / median ret %, win %, $ net, 90% bootstrap CI of the mean (resampled by settlement time, so trades at
  the same T move together), share of $ from the top coin, mean without the top coin;
  PERMUTATION: venue labels shuffled WITHIN each settlement time (same market moment), p = share of shuffles where
  the venue's mean beats the rest by at least the observed gap;
  PAIRED: same coin + same settlement traded on the venue and on another venue: mean difference + 90% CI.

  python3 venuetest.py --dir /data/drift_fade15 [--venue mexc] [--history] [--mode PAPER] [--drop EWY]
"""
import argparse
import os
import random
import re
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trader  # noqa: E402


def base(sym):
    s = sym.upper().replace("-USDT-SWAP", "").replace("_USDT", "")
    s = re.sub(r"USDT$", "", s)
    return re.sub(r"^1000+", "", s)


def trades(rows):
    ent = {r["id"]: r for r in rows if r.get("k") == "enter" and r.get("id")}
    out = []
    for r in rows:
        if r.get("k") != "close" or r.get("ret_pct") is None or r.get("id") not in ent:
            continue
        e = ent[r["id"]]
        T = e.get("T") or 0
        out.append({"v": r["v"], "coin": base(r["sym"]), "T": int(T), "ret": float(r["ret_pct"]),
                    "net": float(r.get("net") or 0), "side": e.get("side"), "f": e.get("f"),
                    "mode": r.get("mode") or e.get("mode"), "period": r.get("period", "")})
    return out


def boot_ci(xs_by_T, n_boot, rng):
    keys = list(xs_by_T)
    if not keys:
        return None, None
    means = []
    for _ in range(n_boot):
        pick = [x for k in (rng.choice(keys) for _ in keys) for x in xs_by_T[k]]
        means.append(sum(pick) / len(pick))
    means.sort()
    return means[int(0.05 * n_boot)], means[int(0.95 * n_boot) - 1]


def venue_table(ts, n_boot, rng):
    print(f"{'venue':<8}{'n':>5}{'mean%':>8}{'med%':>8}{'win%':>6}{'$net':>9}{'CI90 mean':>18}"
          f"{'top coin':>14}{'top $%':>7}{'mean ex-top':>12}")
    for v in sorted({t["v"] for t in ts}):
        vt = [t for t in ts if t["v"] == v]
        rs = [t["ret"] for t in vt]
        byT = {}
        for t in vt:
            byT.setdefault(t["T"], []).append(t["ret"])
        lo, hi = boot_ci(byT, n_boot, rng)
        coin = {}
        for t in vt:
            coin[t["coin"]] = coin.get(t["coin"], 0) + t["net"]
        top = max(coin, key=coin.get)
        tot = sum(t["net"] for t in vt)
        ex = [t["ret"] for t in vt if t["coin"] != top]
        print(f"{v:<8}{len(vt):>5}{st.mean(rs):>+8.2f}{st.median(rs):>+8.2f}{100 * sum(r > 0 for r in rs) / len(rs):>6.0f}"
              f"{tot:>+9.0f}   [{lo:+6.2f},{hi:+6.2f}]{top:>14}{(100 * coin[top] / tot if tot else 0):>7.0f}"
              f"{(st.mean(ex) if ex else float('nan')):>+12.2f}")


def permutation(ts, venue, n_perm, rng):
    byT = {}
    for t in ts:
        byT.setdefault(t["T"], []).append(t)
    groups = [g for g in byT.values() if len({x["v"] for x in g}) > 1 and any(x["v"] == venue for x in g)]
    if not groups:
        print(f"PERMUTATION: no settlement time where {venue} traded beside another venue")
        return

    def gap(labels_per_group):
        a, b = [], []
        for g, labs in zip(groups, labels_per_group):
            for x, lab in zip(g, labs):
                (a if lab == venue else b).append(x["ret"])
        return (sum(a) / len(a) - sum(b) / len(b)) if a and b else 0.0
    obs_labels = [[x["v"] for x in g] for g in groups]
    obs = gap(obs_labels)
    hits = 0
    for _ in range(n_perm):
        sh = []
        for labs in obs_labels:
            labs = labs[:]
            rng.shuffle(labs)
            sh.append(labs)
        hits += gap(sh) >= obs
    n_v = sum(lab == venue for labs in obs_labels for lab in labs)
    n_o = sum(len(labs) for labs in obs_labels) - n_v
    print(f"PERMUTATION (labels shuffled within each settlement time; {len(groups)} shared times, {venue} n {n_v} vs "
          f"other n {n_o}): {venue} mean - others mean = {obs:+.2f} pts, p = {hits / n_perm:.3f}")


def paired(ts, venue, n_boot, rng):
    key = {}
    for t in ts:
        key.setdefault((t["coin"], t["T"]), {}).setdefault(t["v"], []).append(t["ret"])
    for other in sorted({t["v"] for t in ts} - {venue}):
        d = [(st.mean(k[venue]) - st.mean(k[other])) for k in key.values() if venue in k and other in k]
        if not d:
            print(f"PAIRED {venue} vs {other}: no same coin + settlement")
            continue
        ms = []
        for _ in range(n_boot):
            s = [rng.choice(d) for _ in d]
            ms.append(sum(s) / len(s))
        ms.sort()
        print(f"PAIRED {venue} vs {other}: n {len(d)} same coin + settlement, mean diff {st.mean(d):+.2f} pts "
              f"(median {st.median(d):+.2f}), 90% CI [{ms[int(0.05 * n_boot)]:+.2f},{ms[int(0.95 * n_boot) - 1]:+.2f}], "
              f"{venue} better in {100 * sum(x > 0 for x in d) / len(d):.0f}%")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/data/drift_fade15")
    ap.add_argument("--venue", default="mexc")
    ap.add_argument("--history", action="store_true", help="include backfill + short-only predecessor rows")
    ap.add_argument("--mode", default=None, help="only rows of this mode (PAPER / LIVE / BACKFILL)")
    ap.add_argument("--drop", default="", help="coins left out, comma list (e.g. EWY)")
    ap.add_argument("--boot", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    rng = random.Random(a.seed)
    rows = trader.load_history(a.dir)[0] if a.history else trader.load(a.dir)
    ts = trades(rows)
    if a.mode:
        ts = [t for t in ts if (t["mode"] or "").upper() == a.mode.upper()]
    drop = {c.strip().upper() for c in a.drop.split(",") if c.strip()}
    if drop:
        ts = [t for t in ts if t["coin"] not in drop]
        print(f"left out: {','.join(sorted(drop))}")
    if not ts:
        print("no closed trades")
        return
    print(f"book {a.dir}{' (+history)' if a.history else ''}: {len(ts)} closed trades, "
          f"{len({t['T'] for t in ts})} settlement times, {len({t['coin'] for t in ts})} coins")
    venue_table(ts, a.boot, rng)
    for side in (-1, 1):
        s = [t for t in ts if t["side"] == side and t["v"] == a.venue]
        if s:
            print(f"  {a.venue} {'shorts' if side < 0 else 'longs'}: n {len(s)} mean {st.mean([t['ret'] for t in s]):+.2f}%")
    vc = [t for t in ts if t["v"] == a.venue]
    if vc:
        coins = {}
        for t in vc:
            coins.setdefault(t["coin"], []).append(t["net"])
        top = sorted(coins.items(), key=lambda kv: -sum(kv[1]))[:5]
        print(f"  {a.venue} top coins $: " + ", ".join(f"{c} {sum(x):+.0f} (n {len(x)})" for c, x in top))
    permutation(ts, a.venue, a.boot, rng)
    paired(ts, a.venue, a.boot, rng)


if __name__ == "__main__":
    main()
