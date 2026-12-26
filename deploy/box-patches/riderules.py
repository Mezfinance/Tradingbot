#!/usr/bin/env python3
"""12-26 Jerome: 'is there any rule that would have made money in both halves?' (live ride trades only, no backtest).

FREE and read-only: no RPC, no tx. Uses ridehold.py beside it (same trades, price paths, sell lag).

Exit rules   hold 1..300 s, alone or with one or two of: stop loss (level x arm delay), trailing stop (as live: armed
             once the peak is above cost), take profit, early check (at c seconds sell unless the bag is up x %).
Entry rules  one cut on one figure logged at the buy (rts, top10, top1, size, curve history, hour ..) on a few plain
             holds, listed only where the exit fails without the cut.
Three counts per rule, each split at the same point in time (the middle landed trade):
  held       trades that reached a hold and can be priced under the rule
  +open      the same plus the curve_not_complete / self_crank losses, which no exit rule avoids  <- rules are RANKED here
  +unpriced  the same plus trades the rule can't be priced on, at what they really made
Luck check: every rule's result is shifted to exactly zero in each half, the trades of each half are redrawn at random
and the whole search is run again: how often does a search over rules that make NOTHING still find a winner this good?
Prices: a sell fills --lag s after the decision (median of our own sells), and reads are cut by the usual gap between
our last read and what we really got. 'coarse' = trades whose exit falls after our own sell, where prices are only a few
points (stops between them are missed).

usage (box, /root/ls/prev2): riderules.py [--dir .] [--draws 400] [--top 20] [--min-half 6]
       riderules.py --short      only the plain 1-5 s holds + every trade at those holds (after `ridehold.py early --go`)
       riderules.py --holders [--rts-dir D]   free, needs top1check.py beside it (12-26 Jerome: would the real holder %
                                change the outcome?): the same trades split by the corrected top10 < --gate 0.5
       riderules.py --filters [--hold 2]      free (12-26 Jerome: 'choose a hold time and then do a study for filters
                                that work for that hold'): the short list FILTERS below, fixed before any result.
       riderules.py --all-holds               free (12-26 Jerome: 'do a filter test at every hold level then just choose a
                                stop'): the same short list at every hold with no stop, one hold + filter picked where
                                the neighbouring holds agree, then stops compared on that pick only
                                All print ALL SIZES, then only trades of --min-sol 0.5 or more (same date split)
"""
import argparse
import json
import math
import os
import random
import statistics as st
import sys
import time
from operator import mul

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ridehold as rh  # noqa: E402

HOLDS = (1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300)
SLS = [(lv, d) for lv in (10, 15, 20, 30, 40) for d in (0, 2, 5)]
TRAILS = (10, 15, 20, 30, 40)
TPS = (10, 15, 20, 30, 50, 100)
CHECKS = [(c, x) for c in (2, 3, 5, 10, 20) for x in (0, 10)]
FILTER_EXITS = [(h, sl) for h in (2, 3, 5, 10, 30, 60, 120, 300) for sl in (None, (30, 2))]
FIELDS = ("rem_sol", "rts", "top10", "top1", "holders", "rts_trades", "rts_wallets", "rts_both", "rts_txs",
          "rts_wait_s", "ms_queue")
NEVER = float("inf")


def name(rule):
    h, sl, tr, tp, ck = rule
    out = ["hold %ds" % h]
    if sl:
        out.append("SL %d from +%ds" % sl)
    if tr:
        out.append("trail %d" % tr)
    if tp:
        out.append("TP %d" % tp)
    if ck:
        out.append("at %ds sell unless > %+d%%" % ck)
    return ", ".join(out)


class Sim:
    """One trade: when each part of a rule trips and what a sell decided at that moment made (net % of cost)."""

    def __init__(self, t, lag, cut):
        self.t, self.lag, self.cut = t, lag, cut
        self.blind = t.pts[0][0] > 1.5 or bool(t.gap)       # little or nothing known before our own sell
        self.dense = t.dense_to()
        self.last = t.path[-1][0] if t.path else None
        self.memo = {}

    def fill(self, s):
        if s not in self.memo:
            if s == self.last:                              # the read our real sell was decided on
                v = self.t.netp
            else:
                v = self.t.at(s + self.lag)
                # fetched states are already scaled to what our own sell really got: the cut is for our own reads only
                if v is not None and s + self.lag < self.t.t_sell and self.t.path:
                    v += self.cut
            self.memo[s] = v
        return self.memo[s]

    def trip(self, kind, x):
        k = (kind, x)
        if k not in self.memo:
            self.memo[k] = self._trip(kind, x)
        return self.memo[k]

    def _trip(self, kind, x):
        """Seconds of the first trip, inf = never, None = can't be known."""
        ov, pts = self.t.ov, self.t.pts
        if self.blind:                                      # some of these ran with no stop: it may have hit unseen
            return None
        if kind == "sl":
            return next((p[0] for p in pts if p[0] >= x[1] and p[1] + ov <= -x[0]), NEVER)
        if kind == "tp":
            return next((p[0] for p in pts if p[1] + ov >= x), NEVER)
        if kind == "trail":
            peak = 0.0
            for p in pts:
                g = p[1] + ov
                if peak > 0 and 100 + g <= (100 + peak) * (1 - x / 100.0):
                    return p[0]
                peak = max(peak, g)
            return NEVER
        v = self.t.at(x[0])                                 # check
        return None if v is None else x[0] if v + ov <= x[1] else NEVER

    def run(self, rule):
        """(net %, exit s) or None when this trade can't be priced under the rule."""
        h, sl, tr, tp, ck = rule
        s = h
        for kind, x in (("sl", sl), ("trail", tr), ("tp", tp), ("check", ck)):
            if x:
                e = self.trip(kind, x)
                if e is None:
                    return None
                s = min(s, e)
        v = self.fill(s)
        return None if v is None else (v, s)


def exit_rules():
    parts = [("sl", SLS), ("tr", TRAILS), ("tp", TPS), ("ck", CHECKS)]
    combos = [{}] + [{k: x} for k, xs in parts for x in xs]
    for i, (k1, xs) in enumerate(parts):
        for k2, ys in parts[i + 1:]:
            combos += [{k1: x, k2: y} for x in xs for y in ys]
    return [(h, c.get("sl"), c.get("tr"), c.get("tp"), c.get("ck")) for h in HOLDS for c in combos
            if not c.get("ck") or c["ck"][0] < h]


class Book:
    """All landed trades in time order: held ones (a Sim) and never-held ones (their booked %)."""

    def __init__(self, held, nohold, lag, cut, split_t=None):
        rows = [(t.t, t, Sim(t, lag, cut)) for t in held] + [(t.t, t, None) for t in nohold]
        rows.sort(key=lambda r: r[0])
        self.tr, self.sim = [r[1] for r in rows], [r[2] for r in rows]
        self.n = len(rows)
        self.half = len(rows) // 2 if split_t is None else sum(r[0] < split_t for r in rows)
        self.booked = [t.netp if s else 100.0 * t.net / t.cost for t, s in zip(self.tr, self.sim)]
        self.cost = [t.cost for t in self.tr]

    def split(self, vals):
        a, b = vals[:self.half], vals[self.half:]
        return [x for x in a if x is not None], [x for x in b if x is not None]

    def vectors(self, rule, keep=None):
        """held / +open / +unpriced value lists (None = not in that count) and the coarse-exit count."""
        held, op, full, coarse = [], [], [], 0
        for i, s in enumerate(self.sim):
            if keep is not None and not keep[i]:
                held.append(None), op.append(None), full.append(None)
                continue
            r = s.run(rule) if s else None
            v = r[0] if r else None
            if r and r[1] > s.dense + 1e-9 and r[1] > s.t.t_sell:
                coarse += 1
            held.append(v)
            op.append(v if s else self.booked[i])
            full.append(v if v is not None else self.booked[i])
        return held, op, full, coarse


def mse(xs):
    m = sum(xs) / len(xs)
    return m, max(math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1) / len(xs)), 0.5) if len(xs) > 1 else 99.0


def score(book, vals, min_half):
    """(worse half's mean / its standard error, half means) or None when a half is too thin."""
    a, b = book.split(vals)
    if len(a) < min_half or len(b) < min_half:
        return None
    (m1, s1), (m2, s2) = mse(a), mse(b)
    return min(m1 / s1, m2 / s2), m1, m2, s1, s2


def evaluate(book, rules, min_half):
    """[{rule, keep label, vectors, scores}] for every rule with enough trades; same outcomes are kept once."""
    out, seen = [], set()
    for lab, rule, keep in rules:
        held, op, full, coarse = book.vectors(rule, keep)
        so, sh, sf = (score(book, v, min_half) for v in (op, held, full))
        if not so or not sh:
            continue
        key = tuple(None if x is None else round(x, 6) for x in op)
        if key in seen:                                     # simplest wording first, so the first one stays
            continue
        seen.add(key)
        out.append({"label": lab, "rule": rule, "held": held, "open": op, "full": full, "sh": sh, "so": so, "sf": sf,
                    "coarse": coarse})
    return out


def luck(book, res, which, sk, draws, seed=5):
    """Best score of the whole search on `draws` redraws in which every rule is worth exactly zero in each half."""
    prep, h, n = [], book.half, book.n
    masks = {}
    for r in res:
        _, m1, m2, s1, s2 = r[sk]
        v = r[which]
        c = [0.0 if x is None else x - (m1 if i < h else m2) for i, x in enumerate(v)]
        m = tuple(0 if x is None else 1 for x in v)
        masks[m] = None
        prep.append((c[:h], c[h:], m, s1, s2))
    rnd, best = random.Random(seed), []
    for _ in range(draws):
        w = [0] * n
        for i in range(h):
            w[int(rnd.random() * h)] += 1
        for i in range(n - h):
            w[h + int(rnd.random() * (n - h))] += 1
        w1, w2 = w[:h], w[h:]
        for m in masks:
            masks[m] = (sum(map(mul, w1, m[:h])), sum(map(mul, w2, m[h:])))
        top = -9.0
        for c1, c2, m, s1, s2 in prep:
            n1, n2 = masks[m]
            if n1 and n2:
                a = sum(map(mul, w1, c1)) / n1 / s1
                if a > top:
                    b = sum(map(mul, w2, c2)) / n2 / s2
                    top = max(top, min(a, b))
        best.append(top)
    return best


def sol(book, vals):
    a = sum(c * v / 100 for c, v in zip(book.cost[:book.half], vals[:book.half]) if v is not None)
    b = sum(c * v / 100 for c, v in zip(book.cost[book.half:], vals[book.half:]) if v is not None)
    return a, b


HEAD = ("   worse/  | held: n   mean%% ex-best%%  half1%% (n)   half2%% (n)     SOL 1   SOL 2 | +open: mean%% ex-best%%  half1%%  "
        "half2%%    SOL 1   SOL 2 | +unpriced h1%%    h2%% | coarse | rule").replace("%%", "%")


def line(book, r):
    h, o = [x for x in r["held"] if x is not None], [x for x in r["open"] if x is not None]
    a, b = book.split(r["held"])
    f1, f2 = book.split(r["full"])
    return ("   %+6.2f  | %5d  %+6.1f   %+6.1f   %+6.1f (%2d)  %+6.1f (%2d)  %+7.2f %+7.2f |      %+6.1f   %+6.1f   %+6.1f  %+6.1f"
            "  %+7.2f %+7.2f |       %+6.1f %+6.1f |  %2d/%-2d | %s") % (
        (r["so"][0], len(h), st.mean(h), st.mean(sorted(h)[:-1]), r["sh"][1], len(a), r["sh"][2], len(b))
        + sol(book, r["held"]) + (st.mean(o), st.mean(sorted(o)[:-1]), r["so"][1], r["so"][2]) + sol(book, r["open"])
        + (st.mean(f1), st.mean(f2), r["coarse"], len(h), r["label"]))


def both(s):
    return bool(s) and s[1] > 0 and s[2] > 0


def verdict(book, res, a, what):
    """Winners, luck check and the pick-on-one-half test for one set of rules."""
    print("\n   %d different rules tried on %s" % (len(res), what))
    if not res:
        return {}
    out = {"tried": len(res)}
    for which, sk, lab in (("held", "sh", "held trades only"), ("open", "so", "with the open-curve losses")):
        win = [r for r in res if both(r[sk])]
        best = max(res, key=lambda r: r[sk][0])
        b = luck(book, res, which, sk, a.draws)
        p = sum(x >= best[sk][0] for x in b) / len(b)
        print("   %s: %d rules positive in both halves. By luck alone the same search finds at least one in %.0f%% of "
              "tries, and one as good as the best here in %.0f%%" % (lab, len(win), 100 * sum(x > 0 for x in b) / len(b),
                                                                  100 * p))
        out[which] = {"winners": len(win), "luck_any": sum(x > 0 for x in b) / len(b), "luck_best": p,
                      "best": best["label"], "best_halves": best[sk][1:3]}
    for lab, i, j in (("half 1", 1, 2), ("half 2", 2, 1)):
        k = max(res, key=lambda r: r["so"][i] / r["so"][i + 2])
        print("   picked on %s alone: %s (%+.1f%%) -> other half %+.1f%%" % (lab, k["label"], k["so"][i], k["so"][j]))
    return out


def features(book):
    out = {}
    for f in FIELDS:
        out[f] = [t.r.get(f) if rh.num(t.r.get(f)) else None for t in book.tr]
    out["cost_sol"] = list(book.cost)
    out["hour_utc"] = [time.gmtime(t.t).tm_hour for t in book.tr]
    out["trades_per_wallet"] = [a / b if a and b else None for a, b in zip(out["rts_trades"], out["rts_wallets"])]
    out["min_since_last_trade"] = [None] + [(b.t - a.t) / 60 for a, b in zip(book.tr, book.tr[1:])]
    return out


def filter_rules(book):
    out = []
    for f, xs in features(book).items():
        v = sorted(x for x in xs if x is not None)
        if len(v) < 12:
            continue
        for c in sorted({v[int(len(v) * q)] for q in (0.15, 0.25, 0.35, 0.5, 0.65, 0.75, 0.85)}):
            for sign, fn in (("<", lambda x, c=c: x < c), (">=", lambda x, c=c: x >= c)):
                keep = [x is not None and fn(x) for x in xs]
                for h, sl in FILTER_EXITS:
                    rule = (h, sl, None, None, None)
                    out.append(("buy only if %s %s %.4g | %s" % (f, sign, c, name(rule)), rule, keep))
    return out


HOLDER_RULES = [(h, None, None, None, None) for h in (1, 2, 3, 4, 5)] + [(h, (30, 2), None, None, None) for h in (120, 300)]


def corrected_top10(r, ck, tc):
    """(low, high) for top10 at the trigger with the tokens our parser lost counted as ONE extra holder, or None.
    The final checkpoint's wallets should own what the curve had sold: at the trigger (low) or at completion (high).
    One extra holder is the worst case: if the lost tokens sit with many wallets the true top10 is lower."""
    if not rh.num(r.get("top10")) or not ck or ck.get("state") != "ready" or not ck.get("pos"):
        return None
    have = sum(ck["pos"].values())
    lo = max(tc.sold_at(r.get("rem_sol") or 0.0) - have, 0.0) / tc.SUPPLY
    hi = max(tc.RT0 - have, 0.0) / tc.SUPPLY
    return min(1.0, r["top10"] + min(lo, hi)), min(1.0, r["top10"] + hi)


def corrected_all(book, a):
    """[corrected_top10 per landed trade], checkpoint dir."""
    import top1check as tc
    d, out = tc.find_dir(a.rts_dir), []
    for t in book.tr:
        ck = None
        try:
            with open(os.path.join(d or "", "%s.json" % t.r.get("curve"))) as fh:
                ck = json.load(fh)
        except (OSError, ValueError):
            pass
        out.append(corrected_top10(t.r, ck, tc))
    return out, d


# One direction per figure, for the reason given, three cuts each. Fixed 12-26 before any 2 s filter result (the 3 s
# entry cuts of the first run had been seen: ms_queue, holders and size showed there, but no better than luck).
FILTERS = [("top10 corrected", "<", "fewer big holders who can dump"), ("top10", "<", "the same, as the sniper sees it"),
           ("top1", "<", "no single whale"), ("rts", "<", "fewer wallets that already flip this coin"),
           ("holders", ">=", "widely held"), ("rts_trades", ">=", "a busy curve"),
           ("rem_sol", "<", "less left to buy: easier to complete, smaller bag to sell"),
           ("rem_sol", ">=", "our own buy is a bigger share of the finish")]
# ms_queue was dropped 12-26 after leading at 2 s: it is the time a push waits inside our own program before we read it
# (cut at 0.4 ms, a slot is hundreds of ms), so it cannot move a trade and only gives luck another try.


def filter_cuts(xs, idx):
    v = sorted(xs[i] for i in idx if xs[i] is not None)
    return sorted({v[int(len(v) * q)] for q in (1 / 3, 1 / 2, 2 / 3)}) if len(v) >= 9 else []


def passes(x, sign, c):
    return x is not None and (x < c if sign == "<" else x >= c)


def filter_study(book, a):
    rule = (a.hold, None if a.hold <= 5 else (30, 2), None, None, None)
    val, h = book.vectors(rule)[1], book.half
    feats = {f: [t.r.get(f) if rh.num(t.r.get(f)) else None for t in book.tr] for f in {x[0] for x in FILTERS}}
    corr, _ = corrected_all(book, a)
    feats["top10 corrected"] = [c[1] if c else None for c in corr]
    ok = [i for i in range(book.n) if val[i] is not None]
    H = [[i for i in ok if i < h], [i for i in ok if i >= h]]
    nh = {i for i in ok if book.sim[i] is None}
    print("\n== FILTERS THAT WORK FOR: %s   (%d landed trades: %d held + %d curve not complete; %d more can't be priced)" % (
        name(rule), len(ok), len(ok) - len(nh), len(nh), book.n - len(ok)))
    print("   no filter: mean %+.1f%%, half 1 %+.1f%% (%d), half 2 %+.1f%% (%d), %+.2f SOL" % (
        st.mean(val[i] for i in ok), st.mean(val[i] for i in H[0]), len(H[0]), st.mean(val[i] for i in H[1]), len(H[1]),
        sum(book.cost[i] * val[i] / 100 for i in ok)))
    print("   short list fixed in advance: %d figure / direction pairs x up to 3 cuts (at 1/3, 1/2, 2/3 of the trades)" % len(FILTERS))

    def kept(f, sg, c, idx):
        return [i for i in idx if passes(feats[f][i], sg, c)]

    def rate(k1, k2, v):
        if len(k1) < a.min_half or len(k2) < a.min_half:
            return None
        (m1, s1), (m2, s2) = mse([v[i] for i in k1]), mse([v[i] for i in k2])
        return min(m1 / s1, m2 / s2), m1, m2
    rules, thin, seen = [], 0, set()
    for f, sg, why in FILTERS:
        for c in filter_cuts(feats[f], ok):
            k = [kept(f, sg, c, x) for x in H]
            key = (tuple(k[0]), tuple(k[1]))
            q = rate(k[0], k[1], val)
            if q is None or key in seen:
                thin += q is None
                continue
            seen.add(key)
            rules.append((q, f, sg, c, k, why))
    if not rules:
        print("   every filter leaves a half with under %d trades" % a.min_half)
        return 0
    rules.sort(key=lambda r: -r[0][0])
    print("   %d filters scored, %d left out (a half under %d trades). A trade without the figure is not kept and not counted as skipped."
          % (len(rules), thin, a.min_half))
    print("   score | kept: n  mean%  ex-best%   half1% (n)   half2% (n)     SOL  open-curve | skipped: n   mean%     SOL  open-curve | no figure | keep if")
    for q, f, sg, c, k, why in rules:
        kk = k[0] + k[1]
        sk = [i for i in ok if feats[f][i] is not None and i not in kk]
        x = [val[i] for i in kk]
        print("   %+5.2f |      %3d  %+5.1f    %+5.1f    %+6.1f (%2d)  %+6.1f (%2d)  %+6.2f     %2d     |        %3d  %s  %+6.2f     %2d     |    %3d    | %s %s %.4g%s" % (
            q[0], len(kk), st.mean(x), st.mean(sorted(x)[:-1]), q[1], len(k[0]), q[2], len(k[1]),
            sum(book.cost[i] * val[i] / 100 for i in kk), sum(i in nh for i in kk), len(sk),
            "%+6.1f" % st.mean(val[i] for i in sk) if sk else "     -", sum(book.cost[i] * val[i] / 100 for i in sk),
            sum(i in nh for i in sk), len(ok) - len(kk) - len(sk), f, sg, c,
            "   <- both halves +" if q[1] > 0 and q[2] > 0 else ""))
    # control: the same trades and figures, outcomes dealt out at random inside each half, whole list scored again
    rnd, beat, best = random.Random(9), 0, rules[0][0][0]
    for _ in range(a.draws):
        v = list(val)
        for x in H:
            y = [val[i] for i in x]
            rnd.shuffle(y)
            for i, z in zip(x, y):
                v[i] = z
        beat += max(rate(r[4][0], r[4][1], v)[0] for r in rules) >= best
    print("   CONTROL: with outcomes shuffled between trades, the best of the same %d filters scores this high in %.0f%% of %d tries "
          "(under ~5%% = more than luck)" % (len(rules), 100 * beat / a.draws, a.draws))
    for x, lab in ((0, "half 1"), (1, "half 2")):
        pick = None
        for f, sg, _ in FILTERS:
            for c in filter_cuts(feats[f], H[x]):               # cuts from the picking half only
                k = kept(f, sg, c, H[x])
                if len(k) >= a.min_half:
                    m, e = mse([val[i] for i in k])
                    if pick is None or m / e > pick[0]:
                        pick = (m / e, f, sg, c, m, len(k))
        if not pick:
            continue
        o = H[1 - x]
        k = kept(pick[1], pick[2], pick[3], o)
        known = [i for i in o if feats[pick[1]][i] is not None]
        print("   picked on %s alone: %s %s %.4g (%+.1f%%, n %d) -> other half %s" % (
            lab, pick[1], pick[2], pick[3], pick[4], pick[5],
            "%+.1f%% (n %d) vs %+.1f%% for every trade there with the figure (n %d)" % (
                st.mean(val[i] for i in k), len(k), st.mean(val[i] for i in known), len(known)) if k else "keeps no trade"))
    return 0


STOPS = (None, 15, 20, 30, 40)


def scan_rules(feats, idx, n):
    """[(label, kept index set)]: no filter first, then the fixed list with cuts taken from the trades in idx."""
    out, seen = [("no filter", frozenset(range(n)))], set()
    for f, sg, _ in FILTERS:
        for c in filter_cuts(feats[f], idx):
            k = frozenset(i for i in range(n) if passes(feats[f][i], sg, c))
            if k not in seen:
                seen.add(k)
                out.append(("%s %s %.4g" % (f, sg, c), k))
    return out


def half_stats(col, kept, lo, hi, min_half):
    """(mean, error) of the kept, priced trades with lo <= index < hi, None when too few."""
    x = [col[i] for i in kept if lo <= i < hi and col[i] is not None]
    return mse(x) if len(x) >= min_half else None


def cell(col, kept, halves, min_half):
    """Score of one hold / filter: the worst half's mean over its error (one half when picking on one half)."""
    st_ = [half_stats(col, kept, lo, hi, min_half) for lo, hi in halves]
    return None if None in st_ else min(m / e for m, e in st_)


def search(cols, rules, halves, min_half):
    """Whole search: every rule at every hold without a stop; a cell counts for no more than its worst neighbour hold.
    Then the stops on the winner. cols[(hold, stop)] = net % per trade. (score, rule number, hold, stop) or None."""
    best = None
    for j, (_, kept) in enumerate(rules):
        v = [cell(cols[h, None], kept, halves, min_half) for h in HOLDS]
        for i, h in enumerate(HOLDS):
            near = v[max(0, i - 1):i + 2]
            if None not in near and (best is None or min(near) > best[0]):
                best = (min(near), j, h)
    if best is None:
        return None
    _, j, h = best
    # like for like: a stop is scored on the trades that every stop can be priced on
    same = frozenset(i for i in rules[j][1] if all(cols[h, x][i] is not None for x in STOPS))
    sc = [(cell(cols[h, x], same, halves, min_half), k, x) for k, x in enumerate(STOPS)]
    sc = [x for x in sc if x[0] is not None]
    if not sc:
        return best[0], j, h, None
    top = max(sc, key=lambda x: (x[0], -x[1]))
    return cell(cols[h, top[2]], rules[j][1], halves, min_half) or top[0], j, h, top[2]


def all_holds(book, a):
    n, H = book.n, ((0, book.half), (book.half, book.n))
    cols, coarse, held_n = {}, {}, {}
    for h in HOLDS:
        for x in STOPS:
            held, op, _, c = book.vectors((h, (x, 2) if x else None, None, None, None))
            cols[h, x] = op
            if x is None:
                coarse[h], held_n[h] = c, sum(v is not None for v in held)
    feats = {f: [t.r.get(f) if rh.num(t.r.get(f)) else None for t in book.tr] for f in {x[0] for x in FILTERS}}
    feats["top10 corrected"] = [c[1] if c else None for c in corrected_all(book, a)[0]]
    rules = scan_rules(feats, range(n), n)
    sparse = {h: coarse[h] * 3 >= max(held_n[h], 1) for h in HOLDS}
    m2 = {(j, h): [half_stats(cols[h, None], k, lo, hi, a.min_half) for lo, hi in H]
          for j, (_, k) in enumerate(rules) for h in HOLDS}

    print("\n== FILTERS AT EVERY HOLD, no stop: %d filters (short list fixed in advance) x %d holds; open-curve losses counted" % (
        len(rules) - 1, len(HOLDS)))
    print("   hold  priced  no filter: half1%  half2% | best filter at this hold: half1% (n)  half2% (n) | + both halves | prices")
    for h in HOLDS:
        z = m2[0, h]
        ok = [(min(m / e for m, e in m2[j, h]), j) for j in range(1, len(rules)) if None not in m2[j, h]]
        txt = "none with enough trades"
        if ok:
            j = max(ok)[1]
            cnt = [sum(1 for i in rules[j][1] if lo <= i < hi and cols[h, None][i] is not None) for lo, hi in H]
            txt = "%+6.1f (%2d)  %+6.1f (%2d)  %-26s" % (m2[j, h][0][0], cnt[0], m2[j, h][1][0], cnt[1], rules[j][0])
        print("   %3ds   %3d/%-3d         %s   %s  | %s |     %2d/%-2d     | %s" % (
            h, held_n[h] + sum(x is None for x in book.sim), n, "%+6.1f" % z[0][0] if z[0] else "     -",
            "%+6.1f" % z[1][0] if z[1] else "     -", txt,
            sum(1 for _, j in ok if all(m > 0 for m, _ in m2[j, h])), len(ok),
            "SPARSE after our sell (%d of %d held)" % (coarse[h], held_n[h]) if sparse[h] else "ok"))
    print("\n   map: + both halves positive, 1 / 2 only that half, - neither, . too few trades. Look for runs of +, not single ones.")
    print("   %-28s%s" % ("hold s", "".join("%4d" % h for h in HOLDS)))
    for j, (lab, _) in enumerate(rules):
        row = ""
        for h in HOLDS:
            q = m2[j, h]
            row += "%4s" % ("." if None in q else {(1, 1): "+", (1, 0): "1", (0, 1): "2", (0, 0): "-"}[
                (int(q[0][0] > 0), int(q[1][0] > 0))])
        print("   %-28s%s" % (lab, row))

    got = search(cols, rules, H, a.min_half)
    if not got:
        print("   too few trades to pick anything")
        return 0
    sc, j, h, stop = got
    kept = rules[j][1]
    same = [i for i in sorted(kept) if all(cols[h, x][i] is not None for x in STOPS)]
    print("\n   PICK (its neighbouring holds must agree): hold %ds, %s" % (h, "no filter" if j == 0 else "buy only if " + rules[j][0]))
    print("   stops on that pick, from +2 s, on the %d of %d trades every stop can be priced on:" % (
        len(same), sum(cols[h, None][i] is not None for i in kept)))
    for x in STOPS:
        v = [cols[h, x][i] for i in same]
        q = [half_stats(cols[h, x], same, lo, hi, 1) for lo, hi in H]
        if v:
            hit = sum(1 for i in same if x and book.sim[i] and abs(cols[h, x][i] - cols[h, None][i]) > 1e-9)
            print("      %-8s mean %+5.1f%%  ex-best %s  half1 %s  half2 %s  SOL %+.2f  changes %d trades%s" % (
                "SL %d" % x if x else "no stop", st.mean(v), "%+5.1f%%" % st.mean(sorted(v)[:-1]) if len(v) > 1 else "-",
                *("%+5.1f%%" % y[0] if y else "    -" for y in q), sum(book.cost[i] * cols[h, x][i] / 100 for i in same),
                hit, "   <- best" if x == stop else ""))
    if h <= 2:
        print("      a stop that arms at +2 s cannot act on a hold this short")
    elif sparse[h]:
        print("      NOT RELIABLE: at %d s most prices after our own sell are a few points, stops between them are missed" % h)

    # luck: the whole search (all holds, filters, the pick and its stop) on made-up books built from the same trades
    rnd, keys, res = random.Random(13), list(cols), {}
    for lab in ("holds", "zero"):
        base = {}
        for k in keys:
            base[k] = list(cols[k])
            if lab == "zero":
                for lo, hi in H:
                    y = [v for v in cols[k][lo:hi] if v is not None]
                    m = st.mean(y) if y else 0.0
                    base[k][lo:hi] = [None if v is None else v - m for v in cols[k][lo:hi]]
        beat = 0
        for _ in range(a.draws):
            src = []
            for lo, hi in H:
                y = list(range(lo, hi))
                if lab == "holds":
                    rnd.shuffle(y)
                else:
                    y = [rnd.randrange(lo, hi) for _ in y]
                src += y
            g = search({k: [b[i] for i in src] for k, b in base.items()}, rules, H, a.min_half)
            beat += bool(g) and g[0] >= sc
        res[lab] = 100.0 * beat / a.draws
    print("   LUCK over the whole search, %d tries: a sniper with NO edge at any hold finds a pick this good in %.0f%%; with the "
          "holds as they are but useless filters, %.0f%% (under ~5%% = more than luck)" % (a.draws, res["zero"], res["holds"]))
    for x, lab in ((0, "half 1"), (1, "half 2")):
        ru = scan_rules(feats, range(*H[x]), n)
        g = search(cols, ru, (H[x],), a.min_half)
        if not g:
            continue
        _, j, h, stop = g
        o = [i for i in range(*H[1 - x]) if cols[h, stop][i] is not None]
        k = [i for i in o if i in ru[j][1]]
        print("   everything picked on %s alone: hold %ds, %s, %s -> other half %s, every trade there at that hold %s" % (
            lab, h, ru[j][0], "SL %d" % stop if stop else "no stop",
            "%+.1f%% (n %d)" % (st.mean(cols[h, stop][i] for i in k), len(k)) if k else "keeps no trade",
            "%+.1f%% (n %d)" % (st.mean(cols[h, stop][i] for i in o), len(o)) if o else "-"))
    return 0


def plain_table(book, a, hs):
    print(HEAD)
    for h in hs:
        r = evaluate(book, [(name((h, None, None, None, None)), (h, None, None, None, None), None)], a.min_half)
        if r:
            print(line(book, r[0]) + ("   <- both halves +" if both(r[0]["so"]) else
                                      "   <- both halves + on held only" if both(r[0]["sh"]) else ""))


def holders(book, a, every=True):
    corr, d = corrected_all(book, a)
    print("\n== HOLDER %%: would top10 < %.2f with the lost tokens counted have changed the result? (free, checkpoints in %s)" % (a.gate, d))
    grp, tag = {k: [] for k in ("KEEP", "SKIP", "BORDER", "UNKNOWN")}, []
    for i, c in enumerate(corr):
        g = "UNKNOWN" if c is None else "KEEP" if c[1] < a.gate else "SKIP" if c[0] >= a.gate else "BORDER"
        grp[g].append(i)
        tag.append((g, c))
    vec = {r: book.vectors(r)[1] for r in HOLDER_RULES}
    for r, v in vec.items():                                # the rule table: open-curve losses included, unpriced left out
        print("   %s" % name(r))
        for g, lab in ((None, "all trades"), ("KEEP", "corrected gate keeps"), ("SKIP", "corrected gate skips"),
                       ("BORDER", "borderline"), ("UNKNOWN", "corrected top10 unknown")):
            idx = [i for i in (range(book.n) if g is None else grp[g]) if v[i] is not None]
            if not idx:
                continue
            x = [v[i] for i in idx]
            h1, h2 = [v[i] for i in idx if i < book.half], [v[i] for i in idx if i >= book.half]
            print("      %-24s n %2d  mean %+6.1f%%  ex-best %s  half1 %s (%d)  half2 %s (%d)  SOL %+.2f" % (
                lab, len(x), st.mean(x), "%+6.1f%%" % st.mean(sorted(x)[:-1]) if len(x) > 1 else "     -",
                "%+6.1f%%" % st.mean(h1) if h1 else "     -", len(h1), "%+6.1f%%" % st.mean(h2) if h2 else "     -",
                len(h2), sum(book.cost[i] * v[i] / 100 for i in idx)))
        k, z = [v[i] for i in grp["KEEP"] if v[i] is not None], [v[i] for i in grp["SKIP"] if v[i] is not None]
        if len(k) >= 3 and len(z) >= 3:
            gap, pool, rnd = st.mean(k) - st.mean(z), k + z, random.Random(3)
            hit = 0
            for _ in range(2000):
                rnd.shuffle(pool)
                hit += st.mean(pool[:len(k)]) - st.mean(pool[len(k):]) >= gap
            print("      keep minus skip %+.1f pts; skipping the same number at random does as well in %.0f%% of tries" % (
                gap, hit / 20.0))
    if not every:
        return 0
    print("\n   every trade: top10 as traded -> corrected (low..high), what we really made, 2 s hold, 300 s with SL 30")
    for i, t in enumerate(book.tr):
        g, c = tag[i]
        v2, v3 = vec[HOLDER_RULES[1]][i], vec[HOLDER_RULES[-1]][i]
        print("   %s %s %-8s %6.3f SOL  %s -> %s  %-7s real %+6.1f%%  2s %s  300s %s%s" % (
            rh.day(t.t), "h1" if i < book.half else "h2", t.mint[:8], t.cost,
            "%.3f" % t.r["top10"] if rh.num(t.r.get("top10")) else "    ?", "%.3f..%.3f" % c if c else "      ?     ", g,
            book.booked[i], "%+6.1f%%" % v2 if v2 is not None else "     -", "%+6.1f%%" % v3 if v3 is not None else "     -",
            "" if book.sim[i] else "  (curve not complete)"))
    todo = [book.tr[i] for i in grp["SKIP"] + grp["BORDER"] if (book.tr[i].r.get("top10") or 1) < a.gate]
    if todo:
        known = [t.r["rts_credits"] for t in todo if rh.num(t.r.get("rts_credits"))]
        print("\n   a true per-wallet recount (PAID, not approved, nothing spent here) of the %d skip / borderline trades: ~%d credits "
              "(what the sniper paid to load them; %d without a figure at 200 each)" % (
                  len(todo), sum(known) + 200 * (len(todo) - len(known)), len(todo) - len(known)))
        for t in todo:
            print("      %s ~%s" % (t.mint[:8], t.r.get("rts_credits") or "200?"))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    p.add_argument("--draws", type=int, default=400)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--min-half", type=int, default=6)
    p.add_argument("--lag", type=float, default=None)
    p.add_argument("--short", action="store_true")
    p.add_argument("--holders", action="store_true")
    p.add_argument("--filters", action="store_true")
    p.add_argument("--all-holds", action="store_true")
    p.add_argument("--hold", type=int, default=2)
    p.add_argument("--min-sol", type=float, default=0.5, help="--filters / --holders: also show trades of this size or more")
    p.add_argument("--rts-dir", default=None)
    p.add_argument("--gate", type=float, default=0.5)
    a = p.parse_args(argv)
    a.sl, a.sl_delay, a.to = 30.0, 2.0, 300.0
    tr, _, _ = rh.prep(a)
    held = [t for t in tr if not t.why and not t.nohold and t.cost >= rh.DUST_SOL]
    nohold = [t for t in tr if t.nohold and not t.why and t.cost >= rh.DUST_SOL]
    if len(held) < 2 * a.min_half:
        print("too few held trades: %d" % len(held))
        return 1
    gaps = [t.netp - (t.path[-1][2] - t.ov) for t in held if t.path and t.exit in ("hold_backstop", "trail")]
    cut = min(0.0, st.median(gaps)) if gaps else 0.0
    book = Book(held, nohold, a.lag_used, cut)
    blind = [s.t for s in book.sim if s and s.blind and not s.t.gap]
    print("LIVE ride trades %s to %s UTC: %d held + %d never held (curve_not_complete / self_crank); halves split at %s"
          % (rh.day(book.tr[0].t), rh.day(book.tr[-1].t), len(held), len(nohold), rh.day(book.tr[book.half].t)))
    print("sell fills %.2f s after the decision; reads cut by %.1f pts (our real sells vs our last read)" % (a.lag_used, cut))
    if blind:
        print("%d held trades have no price before our own sell, so shorter holds and any SL / TP / trail can't be priced on them: %s"
              % (len(blind), " ".join("%s(%+.0f%% at %.0fs)" % (t.mint[:6], t.netp, t.t_sell) for t in blind)))

    got = [t for t in held if t.early]
    if got:
        d = [abs(x) for t in got for x in t.early_diff]
        print("%d held trades priced from fetched pool states (`ridehold.py early`), clock = migration + %.0f slots%s" % (
            len(got), a.see_slots, "; fetched vs our own reads at the same slot: n %d, median gap %.2f pts, worst %.1f" % (
                len(d), st.median(d), max(d)) if d else "; no own reads to check them against"))

    if a.holders or a.filters or a.all_holds:
        big = Book([t for t in held if t.cost >= a.min_sol], [t for t in nohold if t.cost >= a.min_sol], a.lag_used, cut,
                   book.tr[book.half].t)
        for bk, lab in ((book, "ALL SIZES"), (big, "ONLY TRADES OF %g SOL OR MORE" % a.min_sol)):
            print("\n######## %s: %d landed trades (%d in half 1, %d in half 2) ########" % (
                lab, bk.n, bk.half, bk.n - bk.half))
            if bk.n < 3:
                continue
            if a.all_holds:
                all_holds(bk, a)
                continue
            plain_table(bk, a, HOLDS[:5])
            if a.filters:
                filter_study(bk, a)
            if a.holders:
                holders(bk, a, bk is book)
        return 0

    print("\n== 1. PLAIN HOLD, no stop, every second that matters first")
    plain_table(book, a, HOLDS[:5] if a.short else HOLDS)
    print("   stress on the short holds, +open, half1 / half2:")
    for lab, lag, c in (("sell lands 1.0 s after the decision", 1.0, cut), ("sell lands 1.5 s after", 1.5, cut),
                        ("2 pts worse fill", a.lag_used, cut - 2), ("4 pts worse fill", a.lag_used, cut - 4)):
        bk = Book(held, nohold, lag, c)
        cells = []
        for h in (1, 2, 3, 4, 5):
            s = score(bk, bk.vectors((h, None, None, None, None))[1], a.min_half)
            cells.append("%ds %+.1f / %+.1f" % (h, s[1], s[2]) if s else "%ds -" % h)
        print("      %-38s %s" % (lab, "   ".join(cells)))

    if a.short:
        print("\n   every held trade, net % of cost if sold after 1-5 s (- = no price; F = from fetched prices)")
        for i, (t, s) in enumerate(zip(book.tr, book.sim)):
            if s:
                v = [s.run((h, None, None, None, None)) for h in HOLDS[:5]]
                print("   %s %s %s %-8s %6.3f SOL  %s   real %+6.1f%% at %.0fs" % (
                    rh.day(t.t), "h1" if i < book.half else "h2", "F" if t.early else " ", t.mint[:8], t.cost,
                    " ".join("%+6.1f" % x[0] if x else "     -" for x in v), t.netp, t.t_sell))
        return 0

    print("\n== 2. EXIT RULES (hold + up to two of SL / trail / TP / early check)")
    res = evaluate(book, [(name(r), r, None) for r in exit_rules()], a.min_half)
    out = {"exits": verdict(book, res, a, "%d landed trades" % book.n)}
    win = sorted((r for r in res if both(r["so"])), key=lambda r: -r["so"][0])
    print("   both-halves winners by hold (with the open-curve losses): " + (" ".join("%ds:%d/%d" % (
        h, sum(r["rule"][0] == h for r in win), sum(r["rule"][0] == h for r in res)) for h in HOLDS)))
    show = win or sorted((r for r in res if both(r["sh"])), key=lambda r: -r["sh"][0])
    print("   %s, best first (score = worse half's mean / its error):" % (
        "WINNERS with the open-curve losses" if win else "none; winners on held trades only"))
    print(HEAD)
    for r in show[:a.top]:
        print(line(book, r))
    late = [r for r in show if r["rule"][0] >= 10][:8]
    if late:
        print("   best with a hold of 10 s or more:")
        for r in late:
            print(line(book, r))

    print("\n== 3. ENTRY CUTS on plain holds, only where the same exit loses a half without the cut")
    base = {}
    for h, sl in FILTER_EXITS:
        rule = (h, sl, None, None, None)
        base[rule] = both(score(book, book.vectors(rule)[1], a.min_half))
    fr = evaluate(book, [x for x in filter_rules(book) if not base[x[1]]], a.min_half)
    out["filters"] = verdict(book, fr, a, "the entry figures")
    w3 = sorted((r for r in fr if both(r["so"])), key=lambda r: -r["so"][0])
    if w3:
        print(HEAD)
    for r in w3[:a.top]:
        print(line(book, r))

    if show:
        r = show[0]
        print("\n== 4. EVERY TRADE under the top rule: %s" % r["label"])
        for i, t in enumerate(book.tr):
            v = r["open"][i]
            print("   %s %s %-8s %6.3f SOL  real %+6.1f%% (%s)  rule %s" % (
                rh.day(t.t), "h1" if i < book.half else "h2", t.mint[:8], t.cost, book.booked[i], t.exit,
                "%+6.1f%%" % v if v is not None else "can't be priced"))
    dst = os.path.join(a.dir, "riderules-report.json")
    with open(dst + ".tmp", "w") as fh:
        json.dump({"t": time.time(), "out": out, "winners": [r["label"] for r in show[:50]]}, fh)
    os.replace(dst + ".tmp", dst)
    return 0


if __name__ == "__main__":
    sys.exit(main())
