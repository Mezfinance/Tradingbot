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
                if v is not None and s + self.lag < self.t.t_sell:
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

    def __init__(self, held, nohold, lag, cut):
        rows = [(t.t, t, Sim(t, lag, cut)) for t in held] + [(t.t, t, None) for t in nohold]
        rows.sort(key=lambda r: r[0])
        self.tr, self.sim = [r[1] for r in rows], [r[2] for r in rows]
        self.n, self.half = len(rows), len(rows) // 2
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


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    p.add_argument("--draws", type=int, default=400)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--min-half", type=int, default=6)
    p.add_argument("--lag", type=float, default=None)
    p.add_argument("--short", action="store_true")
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

    print("\n== 1. PLAIN HOLD, no stop, every second that matters first")
    print(HEAD)
    for h in (HOLDS[:5] if a.short else HOLDS):
        r = evaluate(book, [(name((h, None, None, None, None)), (h, None, None, None, None), None)], a.min_half)
        if r:
            print(line(book, r[0]) + ("   <- both halves +" if both(r[0]["so"]) else
                                      "   <- both halves + on held only" if both(r[0]["sh"]) else ""))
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
