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
     Size = min(--size, first depth read's crossed size if any, else 5x top-of-book $). Trades are built while the log
     streams (no per-row storage), so memory stays at ~0.5 KB per spot episode.
"""
from __future__ import annotations

import argparse
import gzip
import json
import statistics
import sys
from collections import defaultdict

KRW = {"upbit_spot", "bithumb_spot"}
PERP_E = (0.0, 0.001, 0.003, 0.01)
BUCKETS = [(0, 0.001), (0.001, 0.003), (0.003, 0.01), (0.01, 0.03), (0.03, 0.1), (0.1, 0.3), (0.3, 9)]


def venue(m):
    return m.split("_")[0]


def kind(m):
    return "perp" if m.endswith("_perp") else "spot"


def lines(paths):
    for p in paths:
        op = gzip.open if p.endswith(".gz") else open
        try:
            with op(p, "rt") as fh:
                for ln in fh:
                    yield ln
        except (EOFError, OSError):
            pass    # cut-off last gzip member while the capture still runs


def _is_row(ln):
    h = ln[:16].replace(" ", "")
    return h.startswith('{"k":"x"') or h.startswith('{"k":"e"')


def _canon_w(w, cache):
    """Transfer snapshots ('w', every 30 min) hold ~20k venue/coin entries each and barely change between
    snapshots: share identical entries (and contract strings) across snapshots so 30+ of them cost ~one."""
    out = {}
    for v, coins in (w or {}).items():
        d = {}
        for b, ent in coins.items():
            try:
                key = (b, json.dumps(ent, separators=(",", ":")))
            except Exception:  # noqa: BLE001
                d[b] = ent
                continue
            hit = cache.get(key)
            if hit is None:
                hit = cache[key] = ent
            d[sys.intern(b) if isinstance(b, str) else b] = hit
        out[sys.intern(v) if isinstance(v, str) else v] = d
    return out


def load(paths, from_h=None, to_h=None):
    """Everything except the crossing rows ('x') and end markers ('e'), which are streamed by stream().
    With from_h/to_h (hours after the first round) rounds and depth reads outside the window are never kept,
    and only the transfer snapshot in force at the window start plus those inside it are kept."""
    R = defaultdict(list)
    cache = {}
    t00 = lo = None
    hi = float("inf")
    win = from_h is not None or to_h is not None
    for ln in lines(paths):
        if _is_row(ln):
            continue
        try:
            r = json.loads(ln)
        except Exception:  # noqa: BLE001
            continue
        k = r.get("k")
        t = r.get("t", 0)
        if k == "r" and t00 is None:
            t00 = t
            lo = t00 + 3600 * (from_h or 0.0)
            if to_h is not None:
                hi = t00 + 3600 * to_h
        if k == "w":
            r["w"] = _canon_w(r.get("w"), cache)
            if win and lo is not None:
                if t > hi:
                    continue
                if t < lo:          # keep only the latest snapshot before the window
                    R["w"] = [x for x in R["w"] if x["t"] >= lo]
        elif win and k in ("r", "d"):
            if lo is None or not (lo <= t <= hi):
                continue
        R[k].append(r)
    for k in R:
        R[k].sort(key=lambda r: r["t"])
    R["_paths"] = paths
    if win:
        R["_win"] = (lo if lo is not None else 0.0, hi)
    return R


def stream(paths):
    for ln in lines(paths):
        if _is_row(ln):
            try:
                yield json.loads(ln)
            except Exception:  # noqa: BLE001
                continue


def contract_mismatch(w, b, A, B):
    ca = ((w or {}).get(venue(A)) or {}).get(b)
    cb = ((w or {}).get(venue(B)) or {}).get(b)
    if not ca or not cb or len(ca) < 4 or not ca[3] or not cb[3]:
        return None
    return not (set(ca[3]) & set(cb[3]))


class Ep:
    """Episode record with dict-style access (e["net"], e.get("d"), dict(e, ...)); __slots__ keeps ~400k of them
    small (a plain dict per episode took ~1 KB and pushed a 1 GB helper into page thrash)."""
    __slots__ = ("key", "start", "end", "n", "net", "gross", "maxnet", "top", "dur", "d", "usd", "cm", "sus", "cens")

    def __init__(self, **kw):
        self.cens = None
        for k, v in kw.items():
            setattr(self, k, v)

    def __getitem__(self, k):
        return getattr(self, k)

    def __setitem__(self, k, v):
        setattr(self, k, v)

    def get(self, k, default=None):
        v = getattr(self, k, None)
        return default if v is None else v

    def keys(self):
        return [k for k in self.__slots__ if getattr(self, k, None) is not None or k in ("d", "cm")]


class EpR(Ep):
    """Episode plus the REALISTIC table's fields; a view that shares the base episode's values (no dict copy)."""
    __slots__ = ("usd_r", "net_r", "krw", "usd_c")

    @classmethod
    def of(cls, e, **kw):
        x = cls.__new__(cls)
        for k in Ep.__slots__:
            setattr(x, k, getattr(e, k, None) if isinstance(e, Ep) else e.get(k))
        for k in cls.__slots__:
            setattr(x, k, getattr(e, k, None) if isinstance(e, EpR) else None)
        for k, v in kw.items():
            setattr(x, k, v)
        return x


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
        fk = [r["fxk"] for r in rs if r.get("fxk")]
        if fk:
            for n in sorted({k for x in fk for k in x}):
                vals = [x[n] for x in fk if n in x]
                print(f"   {n} own KRW per USDT median {med(vals):.2f} (min {min(vals):.2f} max {max(vals):.2f})")
        elif any("upbit_spot" in (r.get("ok") or []) for r in rs):
            print("   !! log has no per-venue KRW rate (pre-fix capture): Bithumb prices used Upbit's USDT rate, so Bithumb gaps are biased")
        w = self.R.get("w", [])
        if w:
            print("   transfer status coins known: " + " ".join(f"{k}={len(v)}" for k, v in w[-1]["w"].items()))

    # ------------------------------------------------------------ episodes
    def scan(self):
        """One pass over the crossing rows. Spot: episodes per (coin, buy venue, sell venue), opened by a row netting
        > 0 after both taker fees, closed by the capture's end marker (the first round the pair no longer nets > 0;
        rows repeat only on a quote change or every 60 s, so the marker, not the last row, dates the end). A reopen
        within 2.5 rounds continues the episode. Perp: observation lists for pairs from their first entry-grade row."""
        gap = 2.5 * self.every
        open_, last_closed, eps = {}, {}, []
        self.perp_trades = {E: [] for E in PERP_E}
        keys = {}
        pos = {}          # (key, E) -> (t, row) of the open perp position
        plast = {}        # key -> (t, row) last perp sighting (for censored exits)
        lo, hi = self.R.get("_win", (None, None))
        for rec in stream(self.R["_paths"]):
            t = rec["t"]
            if lo is not None and not (lo <= t <= hi):
                continue
            if rec["k"] == "e":
                for k in rec["e"]:
                    key = tuple(k)
                    e = open_.pop(key, None)
                    if e:
                        e["end"] = max(e["end"], t - self.every); last_closed[key] = e
                continue
            for row in rec["x"]:
                b, A, B, askA, bidB = row[:5]
                if not askA or not bidB: continue
                key = (b, A, B)
                key = keys.setdefault(key, key)       # one shared tuple per pair
                g = bidB / askA - 1
                if kind(A) == "perp":
                    if len(row) >= 9 and None not in row[7:9]:
                        self._perp_step(key, t, row, g, pos, plast)
                    continue
                net = g - self.f(A) - self.f(B)
                if net <= 0: continue
                e = open_.get(key)
                if e is None:
                    lc = last_closed.get(key)
                    if lc and t - lc["end"] <= gap:
                        e = lc; open_[key] = e
                if e:
                    e["end"] = max(e["end"], t); e["n"] += 1; e["maxnet"] = max(e["maxnet"], net)
                    continue
                tops = [v for v in (row[5], row[6]) if v]
                e = Ep(key=key, start=t, end=t, n=1, net=net, gross=g, maxnet=net,
                       top=min(tops) if len(tops) == 2 else None)
                open_[key] = e; eps.append(e)
        for e in open_.values():
            e["end"] = max(e["end"], self.t1); e["cens"] = True
        for (key, E), (t0, row0) in pos.items():
            tl, rl = plast[key]
            if tl > t0:
                self.perp_trades[E].append(self._perp_trade(key, t0, row0, tl, rl, True))
        ws = self.R.get("w", [])
        for e in eps:
            e["dur"] = e["end"] - e["start"] + self.every
            ds = [d for d in self.depth.get(e["key"], []) if e["start"] - 5 <= d["t"] <= e["end"] + 60]
            e["d"] = ds[0] if ds else None
            e["usd"] = self.ep_usd(e)
            w = nearest(ws, e["start"])
            e["cm"] = contract_mismatch(w["w"] if w else None, *e["key"])
            e["sus"] = "contract" if e["cm"] else ("gap>=10%" if e["net"] >= 0.1 else "")
        return eps

    def two(self, e):
        return e["dur"] >= 2 * self.every - 0.5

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
        sus = [e for e in eps if e["sus"]]
        print(f"   left out as likely different coins: {len(sus)} episodes ({sum(1 for e in sus if e['sus'] == 'contract')} with different contract "
              f"addresses on the two venues, {sum(1 for e in sus if e['sus'] != 'contract')} netting >= 10% with no contract data)")
        cm = defaultdict(int)
        for e in eps:
            cm["same contract" if e["cm"] is False else ("different" if e["cm"] else "unknown")] += 1
        print("   contract check of all episodes: " + ", ".join(f"{k} {v}" for k, v in sorted(cm.items())))
        eps = [e for e in eps if not e["sus"]]
        groups = [("all venues", lambda e: True),
                  ("no KRW leg", lambda e: not ({e['key'][1], e['key'][2]} & KRW)),
                  ("KRW leg (Upbit/Bithumb)", lambda e: bool({e['key'][1], e['key'][2]} & KRW))]
        if self.acc:
            groups.append((f"accounts {'/'.join(sorted(self.acc))}", lambda e: venue(e['key'][1]) in self.acc and venue(e['key'][2]) in self.acc))
        for gname, fn in groups:
            sub = [e for e in eps if fn(e)]
            print(f"\n-- {gname}: {len(sub)} episodes ({len(sub) / self.days:.0f}/day), 2+ rounds {sum(1 for e in sub if self.two(e))}")
            print(f"   {'net at first sight':20s} {'eps/day':>8s} {'2+rnd':>6s} {'len med':>8s} {'depth n':>8s} {'$/ep med':>9s} {'$/day 2+':>10s} {'$/day all':>10s}")
            for lo, hi in BUCKETS:
                bs = [e for e in sub if lo <= e["net"] < hi]
                if not bs: continue
                two = [e for e in bs if self.two(e)]
                dn = [e for e in bs if e["d"]]
                print(f"   {pct(lo):>8s} .. {pct(hi) if hi < 9 else '   up':>8s} {len(bs) / self.days:8.1f} {len(two) / max(len(bs), 1):6.0%} "
                      f"{med([e['dur'] for e in bs]):7.0f}s {len(dn):8d} {med([e['usd'] for e in bs]):9.2f} "
                      f"{sum(e['usd'] for e in two) / self.days:10.0f} {sum(e['usd'] for e in bs) / self.days:10.0f}")
            two = [e for e in sub if self.two(e)]
            same = [e for e in two if e["cm"] is False]
            print(f"   TOTAL $/day: 2+ rounds {sum(e['usd'] for e in two) / self.days:,.0f} (contracts confirmed same: {sum(e['usd'] for e in same) / self.days:,.0f}); "
                  f"all {sum(e['usd'] for e in sub) / self.days:,.0f}")
        self.realistic(eps)
        self.by_table(eps, "venue pair", lambda e: f"{e['key'][1]} -> {e['key'][2]}")
        self.by_table(eps, "coin", lambda e: e["key"][0])
        self.transfer_split(eps)
        self.inventory(eps)

    def realistic(self, eps):
        """The episode table counts every venue pair of a coin and every reopening of a gap as fresh money. Here:
        (1) 2+ round episodes only; (2) a KRW leg pays --krw-conv (KRW<->USDT conversion back to the other venue's
        quote); (3) the same (coin, buy, sell) counts at most once per --recount-min (a reopened gap is mostly the
        same stale quote whose depth was already taken); (4) per coin, episodes that overlap in time and share a buy
        or sell venue compete for the same book: the best one is kept (greedy by $). Then per-venue inventory turns:
        what one direction can move per day is capped at --inv x --turns per coin and venue pair."""
        a = self.a
        cand = []
        for e in eps:
            if not self.two(e): continue
            krw = bool({e["key"][1], e["key"][2]} & KRW)
            net = e["net"] - (a.krw_conv if krw else 0.0)
            if net <= 0: continue
            cand.append(EpR.of(e, usd_r=e["usd"] * net / e["net"], net_r=net, krw=krw))
        last = {}
        kept1 = []
        for e in sorted(cand, key=lambda e: e["start"]):
            k = e["key"]
            if k in last and e["start"] - last[k] < a.recount_min * 60: continue
            last[k] = e["start"]; kept1.append(e)
        by_coin = defaultdict(list)
        for e in kept1:
            by_coin[e["key"][0]].append(e)
        kept = []
        for b, es in by_coin.items():
            acc = []
            for e in sorted(es, key=lambda e: -e["usd_r"]):
                if any(not (e["end"] < x["start"] or e["start"] > x["end"]) and ({e["key"][1], e["key"][2]} & {x["key"][1], x["key"][2]}) for x in acc):
                    continue
                acc.append(e)
            kept += acc
        flow = defaultdict(float)
        capped = []
        cap = a.inv * a.turns * self.days
        for e in sorted(kept, key=lambda e: e["start"]):
            b, A, B = e["key"]
            sz = e["usd_r"] / max(e["net_r"], 1e-9)       # $ traded
            k = (b, A, B)
            room = cap - flow[k]
            if room <= 0: continue
            f = min(1.0, room / max(sz, 1e-9))
            flow[k] += sz * f
            e.usd_c = e.usd_r * f
            capped.append(e)
        print(f"\n   REALISTIC (2+ rounds, KRW conversion {a.krw_conv:.2%}, same pair once per {a.recount_min:g} min, one episode per coin+venue at a time, "
              f"inventory ${a.inv:,.0f} x {a.turns:g} turns/day per coin and direction):")
        groups = [("all venues", lambda e: True), ("no KRW leg", lambda e: not e["krw"]), ("KRW leg", lambda e: e["krw"])]
        if self.acc:
            groups.append(("accounts " + "/".join(sorted(self.acc)), lambda e: venue(e["key"][1]) in self.acc and venue(e["key"][2]) in self.acc))
            groups.append(("accounts + Upbit/Bithumb", lambda e: venue(e["key"][1]) in self.acc | {"upbit", "bithumb"} and venue(e["key"][2]) in self.acc | {"upbit", "bithumb"}))
        for gname, fn in groups:
            sub = [e for e in capped if fn(e)]
            same = [e for e in sub if e["cm"] is False]
            half = self.t0 + (self.t1 - self.t0) / 2
            h1 = sum(e["usd_c"] for e in sub if e["start"] < half); h2 = sum(e["usd_c"] for e in sub if e["start"] >= half)
            top = defaultdict(float)
            for e in sub: top[e["key"][0]] += e["usd_c"]
            tops = sorted(top.items(), key=lambda kv: -kv[1])[:5]
            tot = sum(top.values())
            print(f"     {gname:26s} eps/day {len(sub) / self.days:7.0f}  $/day {tot / self.days:9,.0f}  (halves {h1 / self.days * 2:,.0f} / {h2 / self.days * 2:,.0f}; "
                  f"contract-confirmed {sum(e['usd_c'] for e in same) / self.days:,.0f}; depth-read share {sum(e['usd_c'] for e in sub if e['d']) / max(tot, 1e-9):.0%})  "
                  f"top: " + ", ".join(f"{b} {v / max(tot, 1e-9):.0%}" for b, v in tops))

    def by_table(self, eps, label, keyf, top=20):
        agg = defaultdict(lambda: [0, 0, 0.0, []])
        for e in eps:
            if not self.two(e) or e["net"] >= 0.1: continue
            a = agg[keyf(e)]
            a[0] += 1; a[1] += e["dur"]; a[2] += e["usd"]; a[3].append(e["net"])
        print(f"\n   by {label} (2+ round episodes, net < 10%), top {top} by $/day:")
        for k, (n, dur, usd, nets) in sorted(agg.items(), key=lambda kv: -kv[1][2])[:top]:
            print(f"     {k:34s} eps/day {n / self.days:7.1f}  net med {pct(med(nets))}  pair-hours in gap/day {dur / 3600 / self.days:6.1f}  $/day {usd / self.days:9.0f}")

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
        eps = [e for e in eps if not e["sus"] or (e["sus"] == "gap>=10%" and e["cm"] is False)]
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

    # ------------------------------------------------------------ 3 (streamed in scan)
    def _perp_step(self, key, t, row, g, pos, plast):
        """One perp sighting: per entry level E, close an open position on convergence (B mid <= A mid) or the 24 h
        cap, else open one when gross - 4 fees >= E (and gross < 10%). A row that closes a position can't reopen it."""
        plast[key] = (t, row)
        cost = None
        for E in PERP_E:
            p = pos.get((key, E))
            if p is not None:
                t0, row0 = p
                if t - t0 > 86400 or (row[4] + row[8]) / 2 <= (row[7] + row[3]) / 2:
                    self.perp_trades[E].append(self._perp_trade(key, t0, row0, t, row, False))
                    del pos[(key, E)]
                continue
            if cost is None:
                cost = 2 * (self.f(key[1]) + self.f(key[2]))
            if g - cost >= E and g < 0.1:
                pos[(key, E)] = (t, row)

    def frate(self, t, m, b):
        fund = self.R.get("f", [])
        fr = nearest(fund, t)
        if not fr: return 0.0
        rc = self.__dict__.setdefault("_rate_cache", {})
        key = (fr["t"], m, b)
        if key not in rc:
            hit = 0.0
            for s, v in (fr["f"].get(m) or {}).items():
                if self.symmap.get((m, s), [None])[0] == b and v and v[0] is not None:
                    hit = v[0] / (v[1] or 8.0); break
            rc[key] = hit
        return rc[key]       # per hour, paid by longs when positive

    def _perp_trade(self, key, t, row, tj, rj, cens):
        b, A, B = key
        cost = 2 * (self.f(A) + self.f(B))
        askA, bidB = row[3], row[4]
        g = bidB / askA - 1
        hold_h = (tj - t) / 3600
        pnl = (rj[7] / askA - 1) - (rj[8] / bidB - 1) - cost
        carry = (self.frate(t, B, b) - self.frate(t, A, b)) * hold_h
        d = (self.depth.get(key) or [None])[0]
        tops = [v for v in (row[5], row[6]) if v]
        size = min(self.a.size, d["usd"] if d and d.get("usd") else (5 * min(tops) if len(tops) == 2 else 0))
        return {"key": key, "t": t, "g": g, "pnl": pnl + carry, "carry": carry, "h": hold_h, "cens": cens, "usd": size * (pnl + carry),
                "cost": cost, "dt": row[9] if len(row) > 9 and row[9] is not None else None, "exit_t": tj}

    def perp_perp(self):
        print("\n=== 3. PERP-PERP CONVERGENCE (long cheap / short dear, 4 taker fees, exit when mids converge, cap 24 h)")
        for E in PERP_E:
            trades = sorted(self.perp_trades.get(E, []), key=lambda x: x["t"])
            if not trades:
                print(f"   E {pct(E)}: no trades"); continue
            ps = [x["pnl"] for x in trades]
            half = self.t0 + (self.t1 - self.t0) / 2
            h1 = [x["usd"] for x in trades if x["t"] < half]; h2 = [x["usd"] for x in trades if x["t"] >= half]
            hd = self.days / 2
            acc = [x for x in trades if venue(x["key"][1]) in self.acc and venue(x["key"][2]) in self.acc] if self.acc else []
            print(f"   E {pct(E)}: n {len(trades)} ({len(trades) / self.days:.0f}/day) win {sum(1 for p in ps if p > 0) / len(ps):.0%} "
                  f"mean {pct(sum(ps) / len(ps))} med {pct(med(ps))} hold med {med([x['h'] for x in trades]):.2f} h "
                  f"censored {sum(1 for x in trades if x['cens'])} carry mean {pct(sum(x['carry'] for x in trades) / len(trades))} | "
                  f"$/day {sum(x['usd'] for x in trades) / self.days:,.0f} (halves ${sum(h1) / hd:,.0f} / ${sum(h2) / hd:,.0f} per day)"
                  + (f" | accounts n {len(acc)} $/day {sum(x['usd'] for x in acc) / self.days:,.0f}" if self.acc else ""))
            self.perp_split(trades)
            self.perp_realistic(trades, E)
            if E == 0.001:
                agg = defaultdict(lambda: [0, 0.0])
                for x in trades:
                    k = f"{x['key'][1]} / {x['key'][2]}"; agg[k][0] += 1; agg[k][1] += x["usd"]
                for k, (n, usd) in sorted(agg.items(), key=lambda kv: -kv[1][1])[:12]:
                    print(f"      {k:30s} n {n:5d}  $/day {usd / self.days:9,.0f}")
                for x in sorted(trades, key=lambda x: -x["usd"])[:8]:
                    print(f"      top {x['key'][0]:10s} {x['key'][1]} -> {x['key'][2]} gap {pct(x['g'])} pnl {pct(x['pnl'])} hold {x['h']:.2f} h ${x['usd']:,.0f}{' (censored)' if x['cens'] else ''}")

    def perp_split(self, trades):
        """Raw trades split by whether a leg is Gate (slow bulk ticker) and by the quote-time gap at entry."""
        groups = defaultdict(list)
        for x in trades:
            groups["gate leg" if "gate" in (venue(x["key"][1]), venue(x["key"][2])) else "no gate"].append(x)
            if x["dt"] is not None:
                groups["quote dt < 1 s" if x["dt"] < 1 else "quote dt >= 1 s"].append(x)
        print("      raw split: " + " | ".join(
            f"{k} n {len(v)} win {sum(1 for x in v if x['pnl'] > 0) / len(v):.0%} $/day {sum(x['usd'] for x in v) / self.days:,.0f}"
            for k, v in sorted(groups.items())))

    def perp_realistic(self, trades, E):
        """Book-confirmed trades only: a depth read of the same pair within [t-5 s, t+30 s] must still show book
        gross - 4 fees >= E. Entry P&L is cut by (ticker gap - book gap), size = min(--size, depth $ that still nets > 0).
        One position per coin at a time (first come). Exit stays on tickers (can be optimistic too)."""
        kept, unconf, rejected, busy = [], 0, 0, {}
        for x in sorted(trades, key=lambda x: x["t"]):
            ds = [d for d in self.depth.get(x["key"], []) if x["t"] - 5 <= d["t"] <= x["t"] + 30]
            if not ds:
                unconf += 1; continue
            d = min(ds, key=lambda d: abs(d["t"] - x["t"]))
            if d["gross"] - x["cost"] < E or not d.get("usd"):
                rejected += 1; continue
            b = x["key"][0]
            if busy.get(b, 0) > x["t"]:
                continue
            busy[b] = x["exit_t"]
            pnl = x["pnl"] - max(0.0, x["g"] - d["gross"])
            kept.append(dict(x, pnl=pnl, usd=min(self.a.size, d["usd"]) * pnl))
        n = len(trades)
        line = (f"      REALISTIC (book-confirmed, 1 position per coin): entries with a depth read {n - unconf} of {n}, "
                f"book kills {rejected}")
        if kept:
            ps = [x["pnl"] for x in kept]
            half = self.t0 + (self.t1 - self.t0) / 2; hd = self.days / 2
            acc = [x for x in kept if venue(x["key"][1]) in self.acc and venue(x["key"][2]) in self.acc]
            g = [x for x in kept if "gate" in (venue(x["key"][1]), venue(x["key"][2]))]
            line += (f", kept {len(kept)} win {sum(1 for p in ps if p > 0) / len(ps):.0%} mean {pct(sum(ps) / len(ps))} "
                     f"$/day {sum(x['usd'] for x in kept) / self.days:,.0f} (halves {sum(x['usd'] for x in kept if x['t'] < half) / hd:,.0f} / "
                     f"{sum(x['usd'] for x in kept if x['t'] >= half) / hd:,.0f}) gate legs {len(g)} ${sum(x['usd'] for x in g) / self.days:,.0f}/day"
                     + (f" | accounts n {len(acc)} $/day {sum(x['usd'] for x in acc) / self.days:,.0f}" if self.acc else ""))
        print(line)

    def ticker_vs_book(self):
        """Every depth read: the gap the bulk tickers showed vs the gap the order books showed at once.
        A venue whose ticker lags shows big ticker gaps that the book doesn't confirm."""
        print("\n=== TICKER vs BOOK (depth reads: ticker gap vs book gap read seconds later; stale tickers = book net <= 0)")
        agg = defaultdict(list)
        for ds in self.depth.values():
            for d in ds:
                k = kind(d["A"]) + " " + venue(d["A"]) + " -> " + venue(d["B"])
                agg[k].append(d)
        if not agg:
            print("   no depth reads"); return
        rows = sorted(agg.items(), key=lambda kv: -len(kv[1]))
        for k, ds in rows[:30]:
            print(f"   {k:32s} n {len(ds):6d} ticker gap med {pct(med([d['gross_tk'] for d in ds]))} "
                  f"book gap med {pct(med([d['gross'] for d in ds]))} book net > 0 {sum(1 for d in ds if d['net'] > 0) / len(ds):.0%} "
                  f"quote dt med {med([d.get('dt') or 0 for d in ds]):.1f} s")
        for kd in ("perp", "spot"):
            for gl in (True, False):
                ds = [d for k, v in agg.items() if k.startswith(kd) for d in v
                      if ("gate" in (venue(d["A"]), venue(d["B"]))) == gl]
                if ds:
                    print(f"   ALL {kd} {'with gate leg' if gl else 'no gate leg ':14s} n {len(ds):6d} book net > 0 "
                          f"{sum(1 for d in ds if d['net'] > 0) / len(ds):.0%} ticker med {pct(med([d['gross_tk'] for d in ds]))} "
                          f"book med {pct(med([d['gross'] for d in ds]))}")

    def run(self):
        self.coverage()
        self.ticker_vs_book()
        eps = self.scan()
        try:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        except Exception:  # noqa: BLE001
            rss = float("nan")
        print(f"\n   (scan done: {len(eps):,} spot episodes, {sum(len(v) for v in self.perp_trades.values()):,} perp trades, peak memory {rss:,.0f} MB)")
        self.spot_prefunded(eps)
        self.transfer_based(eps)
        self.perp_perp()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--accounts", default="bybit,gate,mexc", help="venues Jerome can trade (comma list); '' to skip")
    ap.add_argument("--size", type=float, default=10000.0, help="max $ per episode / position")
    ap.add_argument("--krw-conv", type=float, default=0.001, help="cost of the KRW<->USDT conversion on a KRW leg (fee + half spread)")
    ap.add_argument("--recount-min", type=float, default=30.0, help="count the same (coin, buy, sell) at most once per this many minutes")
    ap.add_argument("--inv", type=float, default=10000.0, help="inventory $ per coin per venue (pre-funded)")
    ap.add_argument("--turns", type=float, default=2.0, help="rebalance transfers per day per coin and direction")
    ap.add_argument("--from-h", type=float, default=None, help="only rounds from this many hours after the first round")
    ap.add_argument("--to-h", type=float, default=None, help="only rounds up to this many hours after the first round")
    ap.add_argument("--max-mb", type=int, default=0, help="hard memory cap (address space, MB): the report stops with MemoryError "
                    "instead of pushing a small helper into swap-less thrash next to the capture; 0 = no cap")
    a = ap.parse_args()
    if a.max_mb:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (a.max_mb * 1024 * 1024, a.max_mb * 1024 * 1024))
    import gc
    gc.disable()        # millions of small records, no reference cycles: the cyclic GC only costs time here
    R = load(a.paths, a.from_h, a.to_h)
    if not R.get("r"):
        sys.exit("no round records in " + ", ".join(a.paths) + (" inside the --from-h/--to-h window" if "_win" in R else ""))
    if "_win" in R:
        print(f"window: hours {a.from_h or 0:g} to {a.to_h if a.to_h is not None else 'end'} after the first round")
    try:
        Rep(R, a).run()
    except MemoryError:
        sys.exit(f"\n!! stopped at the --max-mb {a.max_mb} memory cap: rerun on a shorter window (--from-h/--to-h)")


if __name__ == "__main__":
    main()
