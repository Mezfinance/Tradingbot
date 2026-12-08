"""Cross-venue CEX arbitrage, step 2: report on a capture.py log (stdlib, offline).

    python report.py /tmp/ca/arb.jsonl.gz [more.jsonl.gz ...] [--accounts bybit,gate,mexc] [--size 10000]

Sections
  0. coverage: hours, rounds, markets answering, fetch lag, pairs checked per round, mismatch drops
  1. SPOT-SPOT PRE-FUNDED: episodes = runs of rounds where the same (coin, buy venue, sell venue) nets > 0 after both
     taker fees (a gap of up to 2.5 rounds between sightings keeps the run). Per net bucket: episodes/day, median
     length, share seen in 2+ rounds (the trustworthy part: a one-round gap may be a stale ticker), $ per episode
     from the first depth read (walk both books, stop where the marginal unit nets 0; capped at --size), else the
     top-of-book size x net (floor). $/day counts each episode ONCE (no refills), 2+ round episodes only.
     Splits: all venues / KRW legs (Upbit/Bithumb need Korean accounts) / --accounts venues only; by venue pair; by
     coin; transfer status at the episode (A withdraw, B deposit: open / closed / unknown; closed or unknown on a
     pre-funded pair still works until the inventory runs out). Inventory: net $ moved per (coin, venue pair) per
     day and the known withdrawal fee of one rebalance transfer.
  2. SPOT-SPOT VIA TRANSFER: episodes lasting >= 10 / 30 / 60 min, net >= 0.5% + withdrawal fee at --size, with A's
     withdrawals and B's deposits open (known) vs closed / unknown.
  3. PERP-PERP CONVERGENCE: enter at the first round a pair nets >= E after 4 taker fees (open + close both legs),
     long A at its ask, short B at its bid; exit at the first later sighting where B's mid is at or below A's mid
     (converged), else at the 24 h cap / end of log (censored, marked at the last quotes). Funding difference over
     the hold from the nearest funding snapshot (short receives B's rate, long pays A's). One position per pair.
     Size = min(--size, first depth read's crossed size if any, else 5x top-of-book $).
"""
from __future__ import annotations

import argparse
import gzip
import json
import statistics
import sys
from collections import defaultdict

KRW = {"upbit_spot", "bithumb_spot"}
BUCKETS = [(0, 0.001), (0.001, 0.003), (0.003, 0.01), (0.01, 0.03), (0.03, 0.1), (0.1, 0.3), (0.3, 9)]


def venue(m):
    return m.split("_")[0]


def kind(m):
    return "perp" if m.endswith("_perp") else "spot"


def load(paths):
    R = defaultdict(list)
    for p in paths:
        op = gzip.open if p.endswith(".gz") else open
        try:
            with op(p, "rt") as fh:
                for ln in fh:
                    try:
                        r = json.loads(ln)
                    except Exception:  # noqa: BLE001
                        continue
                    R[r.get("k")].append(r)
        except (EOFError, OSError):
            pass    # cut-off last gzip member while the capture still runs
    for k in R:
        R[k].sort(key=lambda r: r["t"])
    return R


def med(xs):
    return statistics.median(xs) if xs else float("nan")


def pct(x):
    return f"{x * 100:+.2f}%" if x == x else "   n/a"


def nearest(recs, t):
    """latest record at or before t (else the first)."""
    best = None
    for r in recs:
        if r["t"] <= t: best = r
        else: break
    return best or (recs[0] if recs else None)


class Rep:
    def __init__(self, R, a):
        self.R, self.a = R, a
        self.fee = {}
        for m in R.get("m", []):
            self.fee.update(m.get("fee") or {})
        rs = R.get("r", [])
        self.t0 = rs[0]["t"] if rs else 0
        self.t1 = rs[-1]["t"] if rs else 0
        self.days = max((self.t1 - self.t0) / 86400, 1e-9)
        dts = [b["t"] - a_["t"] for a_, b in zip(rs, rs[1:])]
        self.every = med(dts) if dts else 10.0
        self.symmap = {}
        for s in R.get("s", []):
            for n, m in s["s"].items():
                for sym, x in m.items():
                    self.symmap[(n, sym)] = x
        self.depth = defaultdict(list)
        for d in R.get("d", []):
            self.depth[(d["b"], d["A"], d["B"])].append(d)
        self.acc = set(x for x in a.accounts.split(",") if x)

    def f(self, m):
        return self.fee.get(m, 0.001)

    # ------------------------------------------------------------ 0
    def coverage(self):
        rs = self.R.get("r", [])
        print(f"=== 0. COVERAGE: {len(rs)} rounds over {self.days * 24:.1f} h (round every {self.every:.1f} s)")
        if not rs:
            print("no rounds logged"); return
        okc = defaultdict(int); lag = defaultdict(list)
        for r in rs:
            for m in r.get("ok", []): okc[m] += 1
            for m, l in (r.get("lag") or {}).items(): lag[m].append(l)
        for m in sorted(set(okc) | set(lag)):
            print(f"   {m:14s} answered {okc[m] / len(rs):6.1%}  fetch median {med(lag[m]):.2f}s  p90 {sorted(lag[m])[int(0.9 * (len(lag[m]) - 1))] if lag[m] else 0:.2f}s")
        print(f"   coins on 2+ venues per round median {med([r['nb'] for r in rs]):.0f}; pairs checked {med([r['n'] for r in rs]):.0f}; "
              f"mismatch drops {med([r['drop'] for r in rs]):.0f}; crossed {med([r['nx'] for r in rs]):.0f}; net>0 {med([r.get('nnet', 0) for r in rs]):.0f}")
        w = self.R.get("w", [])
        if w:
            print("   transfer status coins known: " + " ".join(f"{k}={len(v)}" for k, v in w[-1]["w"].items()))

    # ------------------------------------------------------------ episodes
    def episodes(self, want_kind):
        gap = 2.5 * self.every
        seen = defaultdict(list)       # key -> [(t, row, net)]
        for x in self.R.get("x", []):
            for row in x["x"]:
                b, A, B, askA, bidB = row[:5]
                if kind(A) != want_kind or not askA or not bidB: continue
                g = bidB / askA - 1
                if g <= 0: continue
                seen[(b, A, B)].append((x["t"], row, g))
        eps = []
        for key, obs in seen.items():
            cur = None
            for t, row, g in obs:
                net = g - self.f(key[1]) - self.f(key[2])
                if net <= 0:
                    continue
                if cur and t - cur["end"] <= gap:
                    cur["end"] = t; cur["n"] += 1; cur["maxnet"] = max(cur["maxnet"], net); cur["last"] = row
                else:
                    if cur: eps.append(cur)
                    tops = [v for v in (row[5], row[6]) if v]
                    cur = {"key": key, "start": t, "end": t, "n": 1, "net": net, "gross": g, "maxnet": net, "row": row,
                           "last": row, "top": min(tops) if len(tops) == 2 else None}
            if cur: eps.append(cur)
        for e in eps:
            e["dur"] = e["end"] - e["start"] + self.every
            ds = [d for d in self.depth.get(e["key"], []) if e["start"] - 5 <= d["t"] <= e["end"] + 60]
            e["d"] = ds[0] if ds else None
            e["usd"] = self.ep_usd(e)
        return eps

    def ep_usd(self, e):
        S = self.a.size
        d = e.get("d")
        if d:
            at = d.get("pnl_at") or {}
            ks = sorted(int(k) for k in at)
            k = max([x for x in ks if x <= S], default=None)
            return max(0.0, float(at[str(k)])) if k is not None else max(0.0, d.get("pnl") or 0)
        if e.get("top"):
            return min(e["top"], S) * e["net"]
        return 0.0

    # ------------------------------------------------------------ 1
    def spot_prefunded(self, eps):
        print(f"\n=== 1. SPOT-SPOT PRE-FUNDED (inventory on both venues; taker both legs; size cap ${self.a.size:,.0f})")
        groups = [("all venues", lambda e: True),
                  ("no KRW leg", lambda e: not ({e['key'][1], e['key'][2]} & KRW)),
                  ("KRW leg (Upbit/Bithumb)", lambda e: bool({e['key'][1], e['key'][2]} & KRW))]
        if self.acc:
            groups.append((f"accounts {'/'.join(sorted(self.acc))}", lambda e: venue(e['key'][1]) in self.acc and venue(e['key'][2]) in self.acc))
        for gname, fn in groups:
            sub = [e for e in eps if fn(e)]
            print(f"\n-- {gname}: {len(sub)} episodes ({len(sub) / self.days:.0f}/day), 2+ rounds {sum(1 for e in sub if e['n'] >= 2)}")
            print(f"   {'net at first sight':20s} {'eps/day':>8s} {'2+rnd':>6s} {'len med':>8s} {'depth n':>8s} {'$/ep med':>9s} {'$/day 2+':>10s} {'$/day all':>10s}")
            for lo, hi in BUCKETS:
                bs = [e for e in sub if lo <= e["net"] < hi]
                if not bs: continue
                two = [e for e in bs if e["n"] >= 2]
                dn = [e for e in bs if e["d"]]
                print(f"   {pct(lo):>8s} .. {pct(hi) if hi < 9 else '   up':>8s} {len(bs) / self.days:8.1f} {len(two) / max(len(bs), 1):6.0%} "
                      f"{med([e['dur'] for e in bs]):7.0f}s {len(dn):8d} {med([e['usd'] for e in bs]):9.2f} "
                      f"{sum(e['usd'] for e in two) / self.days:10.0f} {sum(e['usd'] for e in bs) / self.days:10.0f}")
            two = [e for e in sub if e["n"] >= 2]
            ex = [e for e in two if e["net"] < 0.1]
            print(f"   TOTAL $/day: 2+ rounds {sum(e['usd'] for e in two) / self.days:,.0f} (net < 10% only: {sum(e['usd'] for e in ex) / self.days:,.0f}); "
                  f"all {sum(e['usd'] for e in sub) / self.days:,.0f}")
        self.by_table(eps, "venue pair", lambda e: f"{e['key'][1]} -> {e['key'][2]}")
        self.by_table(eps, "coin", lambda e: e["key"][0])
        self.transfer_split(eps)
        self.inventory(eps)

    def by_table(self, eps, label, keyf, top=20):
        agg = defaultdict(lambda: [0, 0, 0.0, []])
        for e in eps:
            if e["n"] < 2 or e["net"] >= 0.1: continue
            a = agg[keyf(e)]
            a[0] += 1; a[1] += e["dur"]; a[2] += e["usd"]; a[3].append(e["net"])
        print(f"\n   by {label} (2+ round episodes, net < 10%), top {top} by $/day:")
        for k, (n, dur, usd, nets) in sorted(agg.items(), key=lambda kv: -kv[1][2])[:top]:
            print(f"     {k:34s} eps/day {n / self.days:7.1f}  net med {pct(med(nets))}  hours in gap/day {dur / 3600 / self.days:5.1f}  $/day {usd / self.days:9.0f}")

    def status(self, e):
        w = nearest(self.R.get("w", []), e["start"])
        if not w: return "unknown", "unknown", None
        b, A, B = e["key"]
        wa = (w["w"].get(venue(A)) or {}).get(b)
        wb = (w["w"].get(venue(B)) or {}).get(b)
        sa = "unknown" if wa is None else ("open" if wa[1] else "closed")
        sb = "unknown" if wb is None else ("open" if wb[0] else "closed")
        return sa, sb, (wa[2] if wa else None)

    def transfer_split(self, eps):
        agg = defaultdict(lambda: [0, 0.0])
        for e in eps:
            if e["n"] < 2 or e["net"] >= 0.1: continue
            sa, sb, _ = self.status(e)
            k = "both open" if sa == sb == "open" else ("one closed" if "closed" in (sa, sb) else "unknown")
            agg[k][0] += 1; agg[k][1] += e["usd"]
        print("\n   transfer status at the episode (A withdraw / B deposit; 2+ rounds, net < 10%):")
        for k, (n, usd) in sorted(agg.items()):
            print(f"     {k:12s} eps/day {n / self.days:7.1f}  $/day {usd / self.days:9.0f}")

    def inventory(self, eps):
        flow = defaultdict(float)
        for e in eps:
            if e["n"] < 2 or e["net"] >= 0.1: continue
            b, A, B = e["key"]
            d = e.get("d")
            sz = min(self.a.size, d["usd"]) if d and d.get("usd") else min(self.a.size, e["top"] or 0)
            pair = tuple(sorted((A, B)))
            flow[(b, pair)] += sz if A == pair[0] else -sz    # + = coin piles up on pair[0]
        print("\n   inventory drift (largest net $ moved per day per coin and venue pair; one rebalance transfer pays the withdrawal fee):")
        w = self.R.get("w", [])
        last = w[-1]["w"] if w else {}
        for (b, pair), usd in sorted(flow.items(), key=lambda kv: -abs(kv[1]))[:15]:
            src = pair[0] if usd > 0 else pair[1]
            fee = (last.get(venue(src)) or {}).get(b, [None, None, None])[2]
            print(f"     {b:10s} {pair[0]:13s} <-> {pair[1]:13s} net ${usd / self.days:+10,.0f}/day piles on {src:13s} wd fee {fee if fee is not None else 'unknown'} {b}")

    # ------------------------------------------------------------ 2
    def transfer_based(self, eps):
        print("\n=== 2. SPOT-SPOT VIA TRANSFER (gap must outlast the withdrawal; net >= 0.5% at first sight, < 30%)")
        for mins in (10, 30, 60):
            sub = [e for e in eps if e["dur"] >= mins * 60 and 0.005 <= e["net"] < 0.3]
            agg = defaultdict(lambda: [0, 0.0, set()])
            for e in sub:
                sa, sb, _ = self.status(e)
                k = "both open" if sa == sb == "open" else ("one closed" if "closed" in (sa, sb) else "unknown")
                agg[k][0] += 1; agg[k][1] += e["usd"]; agg[k][2].add(e["key"][0])
            print(f"   lasting >= {mins:2d} min: {len(sub)} episodes ({len(sub) / self.days:.1f}/day)  " +
                  "  ".join(f"{k}: {n / self.days:.1f}/day ${usd / self.days:,.0f}/day coins {len(c)}" for k, (n, usd, c) in sorted(agg.items())))
        sub = sorted([e for e in eps if e["dur"] >= 1800 and 0.005 <= e["net"] < 0.3], key=lambda e: -e["usd"])[:15]
        for e in sub:
            sa, sb, fee = self.status(e)
            print(f"     {e['key'][0]:10s} {e['key'][1]:13s} -> {e['key'][2]:13s} net {pct(e['net'])} max {pct(e['maxnet'])} "
                  f"{e['dur'] / 60:6.0f} min  wd {sa:7s} dep {sb:7s} wd fee {fee}  ${e['usd']:,.0f}")

    # ------------------------------------------------------------ 3
    def perp_perp(self):
        print("\n=== 3. PERP-PERP CONVERGENCE (long cheap / short dear, 4 taker fees, exit when mids converge, cap 24 h)")
        obs = defaultdict(list)
        for x in self.R.get("x", []):
            for row in x["x"]:
                if kind(row[1]) != "perp" or None in row[3:5] or len(row) < 9 or None in row[7:9]: continue
                obs[(row[0], row[1], row[2])].append((x["t"], row))
        fund = self.R.get("f", [])
        sm = self.symmap
        rate_cache = {}

        def frate(t, m, b):
            fr = nearest(fund, t)
            if not fr: return 0.0
            key = (fr["t"], m, b)
            if key not in rate_cache:
                hit = 0.0
                for s, v in (fr["f"].get(m) or {}).items():
                    if sm.get((m, s), [None])[0] == b and v and v[0] is not None:
                        hit = v[0] / (v[1] or 8.0); break
                rate_cache[key] = hit
            return rate_cache[key]       # per hour, paid by longs when positive

        for E in (0.0, 0.001, 0.003, 0.01):
            trades = []
            for key, ob in obs.items():
                b, A, B = key
                cost = 2 * (self.f(A) + self.f(B))
                i = 0
                while i < len(ob):
                    t, row = ob[i]
                    askA, bidB = row[3], row[4]
                    g = bidB / askA - 1
                    if g - cost < E or g >= 0.3:
                        i += 1; continue
                    # open
                    exit_j, cens = None, False
                    for j in range(i + 1, len(ob)):
                        tj, rj = ob[j]
                        if tj - t > 86400: exit_j = j; break
                        midA, midB = (rj[7] + rj[3]) / 2, (rj[4] + rj[8]) / 2
                        if midB <= midA: exit_j = j; break
                    if exit_j is None:
                        exit_j, cens = len(ob) - 1, True
                    if exit_j == i:
                        break
                    tj, rj = ob[exit_j]
                    bidA1, askB1 = rj[7], rj[8]
                    hold_h = (tj - t) / 3600
                    pnl = (bidA1 / askA - 1) - (askB1 / bidB - 1) - cost
                    carry = (frate(t, B, b) - frate(t, A, b)) * hold_h
                    d = (self.depth.get(key) or [None])[0]
                    tops = [v for v in (row[5], row[6]) if v]
                    size = min(self.a.size, d["usd"] if d and d.get("usd") else (5 * min(tops) if len(tops) == 2 else 0))
                    trades.append({"key": key, "t": t, "g": g, "pnl": pnl + carry, "carry": carry, "h": hold_h, "cens": cens, "usd": size * (pnl + carry)})
                    nxt = [k for k in range(exit_j + 1, len(ob))]
                    i = nxt[0] if nxt else len(ob)
            if not trades:
                print(f"   E {pct(E)}: no trades"); continue
            ps = [x["pnl"] for x in trades]
            half = self.t0 + (self.t1 - self.t0) / 2
            h1 = [x["usd"] for x in trades if x["t"] < half]; h2 = [x["usd"] for x in trades if x["t"] >= half]
            acc = [x for x in trades if venue(x["key"][1]) in self.acc and venue(x["key"][2]) in self.acc] if self.acc else []
            print(f"   E {pct(E)}: n {len(trades)} ({len(trades) / self.days:.0f}/day) win {sum(1 for p in ps if p > 0) / len(ps):.0%} "
                  f"mean {pct(sum(ps) / len(ps))} med {pct(med(ps))} hold med {med([x['h'] for x in trades]):.2f} h "
                  f"censored {sum(1 for x in trades if x['cens'])} carry mean {pct(sum(x['carry'] for x in trades) / len(trades))} | "
                  f"$/day {sum(x['usd'] for x in trades) / self.days:,.0f} (halves ${sum(h1):,.0f} / ${sum(h2):,.0f})"
                  + (f" | accounts n {len(acc)} $/day {sum(x['usd'] for x in acc) / self.days:,.0f}" if self.acc else ""))
            if E == 0.001:
                agg = defaultdict(lambda: [0, 0.0])
                for x in trades:
                    k = f"{x['key'][1]} / {x['key'][2]}"; agg[k][0] += 1; agg[k][1] += x["usd"]
                for k, (n, usd) in sorted(agg.items(), key=lambda kv: -kv[1][1])[:12]:
                    print(f"      {k:30s} n {n:5d}  $/day {usd / self.days:9,.0f}")
                for x in sorted(trades, key=lambda x: -x["usd"])[:8]:
                    print(f"      top {x['key'][0]:10s} {x['key'][1]} -> {x['key'][2]} gap {pct(x['g'])} pnl {pct(x['pnl'])} hold {x['h']:.2f} h ${x['usd']:,.0f}{' (censored)' if x['cens'] else ''}")

    def run(self):
        self.coverage()
        eps = self.episodes("spot")
        self.spot_prefunded(eps)
        self.transfer_based(eps)
        self.perp_perp()
        big = [e for e in eps if e["net"] >= 0.1]
        print(f"\nnote: {len(big)} spot episodes netted >= 10% (mostly different coins under one ticker, or closed wallets); kept out of the 'net < 10%' totals.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--accounts", default="bybit,gate,mexc", help="venues Jerome can trade (comma list); '' to skip")
    ap.add_argument("--size", type=float, default=10000.0, help="max $ per episode / position")
    a = ap.parse_args()
    R = load(a.paths)
    if not R.get("r"):
        sys.exit("no round records in " + ", ".join(a.paths))
    Rep(R, a).run()


if __name__ == "__main__":
    main()
