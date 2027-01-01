#!/usr/bin/env python3
"""01-01 Jerome: 'check what SL would have triggered before the peak', 'I want to tighten the SL'.

TP x SL together on every landed live ride trade. FREE and read-only: sniper log only, no RPC, no tx, no settings.
Needs ridehold.py and riderules.py beside it (same trades, booked net, luck check).

Rule        first read at or past +TP (any time) or at or past -SL (from +2 s into the hold) sells. No trail, no hold
            limit. Levels are % of real buy cost as the sniper reads them (tp.path, ~0.15 s apart).
Fill        the price --lag s AFTER the trigger (default = median decision -> landing of our own sells), never the
            trigger price; 1 and 2 reads later are shown beside it. A trigger on the very read our real sell was
            decided on = what we really got. Sell tips are taken off.
NOT REACHED the log stops at our real exit. A trade that reached neither level before that is not scored: it is counted
            apart, never guessed. 'rest as booked' adds those trades at what they really made.
            Finished trades alone mislead when many are missing: where live stopped at -25, an SL 30 rule only ever
            finishes its winners. So rules with under 85% finished are marked * and not ranked on that count.
Open curves (curve_not_complete / self_crank) never had a hold: same loss under every rule, added in the last column.
Luck        every rule is shifted to exactly zero in each half, trades are redrawn and the whole grid searched again.

usage (box, /root/ls/prev2): ridetpsl.py [--dir .] [--draws 1000] [--lag X] [--min-sol 0.5] [--show MINT,MINT]
"""
import argparse
import os
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ridehold as rh  # noqa: E402
import riderules as rr  # noqa: E402

TPS = (3, 5, 8, 10, 13, 15, 20, 25, 30, 40, 50, None)
SLS = (5, 8, 10, 12, 15, 20, 25, 30)
DONE = 0.85        # a rule is only ranked on its finished trades when this share of all trades finished (see NOT REACHED)
REACH = (3, 5, 8, 10, 13, 15, 20, 25, 30)


def reads(t):
    """[(s, %)] of one trade. The best / worst read is put back where a long path was thinned."""
    p = {round(x[0], 3): x[2] for x in t.path}
    last = t.path[-1][0]
    for k in ("best", "worst"):
        v, s = t.tp.get(k + "_pct"), t.tp.get(k + "_s")
        if rh.num(v) and rh.num(s) and s <= last and v not in p.values():
            p[round(s, 3)] = v
    return sorted(p.items())


class Sim:
    def __init__(self, t, lag, delay=2.0):
        self.t, self.lag, self.delay, self.p = t, lag, delay, reads(t)

    def trigger(self, tp, sl):
        for i, (s, v) in enumerate(self.p):
            if sl and s >= self.delay and v <= -sl:
                return i, "sl"
            if tp and v >= tp:
                return i, "tp"
        return None

    def fill(self, i, mode):
        """Net % of cost: mode = seconds after the trigger, or 'r1' / 'r2' = that many reads later."""
        n = len(self.p) - 1
        if i == n:
            return self.t.netp
        if isinstance(mode, str):
            j = i + int(mode[1:])
            return self.t.netp if j > n else self.p[j][1] - self.t.ov
        at = self.p[i][0] + mode
        if at >= self.t.t_sell:
            return self.t.netp
        return [v for s, v in self.p if s <= at][-1] - self.t.ov

    def run(self, tp, sl, mode=None):
        x = self.trigger(tp, sl)
        return None if x is None else (self.fill(x[0], self.lag if mode is None else mode), x[1], self.p[x[0]][0])

    def dip_before(self, s, delay=True):
        """Lowest read before second s (from the stop's start)."""
        v = [p for q, p in self.p if q < s and (q >= self.delay or not delay)]
        return min(v) if v else None


class Book:
    def __init__(self, sims, half):
        self.s, self.half, self.n = sims, half, len(sims)
        self.cost = [s.t.cost for s in sims]

    def split(self, v):
        return [x for x in v[:self.half] if x is not None], [x for x in v[self.half:] if x is not None]


def label(tp, sl):
    return "TP %-4s SL %-2d" % (tp or "none", sl)


def cells(book, min_half, mode=None):
    out = []
    for tp in TPS:
        for sl in SLS:
            x = [s.run(tp, sl, mode) for s in book.s]
            r = {"tp": tp, "sl": sl, "label": label(tp, sl), "x": x, "hit": [y[0] if y else None for y in x],
                 "all": [y[0] if y else s.t.netp for y, s in zip(x, book.s)]}
            r["ok"] = bool(tp) and sum(y is not None for y in x) >= DONE * book.n    # no TP: only losers ever finish
            r["sh"] = rr.score(book, r["hit"], min_half) if r["ok"] else None
            r["sa"] = rr.score(book, r["all"], min_half)
            out.append(r)
    return out


def m(v, f="%+6.1f"):
    return f % st.mean(v) if v else "     -"


HEAD = ("   rule            | finished  win%%   mean%%  avg win  avg loss  half1%% (n)   half2%% (n)     SOL  | not reached"
        " | rest as booked: mean%%  half1%%  half2%%     SOL | +open curves SOL").replace("%%", "%")


def line(book, r, open_sol):
    v = [x for x in r["hit"] if x is not None]
    a, b = book.split(r["hit"])
    a2, b2 = book.split(r["all"])
    w, l = [x for x in v if x > 0], [x for x in v if x <= 0]
    s_all = sum(rr.sol(book, r["all"]))
    return "   %-15s |   %4d   %4s  %s  %s    %s   %s (%2d)   %s (%2d)  %+7.2f |    %4d     |        %s       %s  %s  %+7.2f |  %+7.2f" % (
        r["label"] + ("" if r["ok"] else " *"), len(v), "%.0f" % (100 * len(w) / len(v)) if v else "-", m(v), m(w), m(l), m(a), len(a), m(b), len(b),
        sum(rr.sol(book, r["hit"])), book.n - len(v), m(r["all"]), m(a2), m(b2), s_all, s_all + open_sol)


def both(s):
    return bool(s) and s[1] > 0 and s[2] > 0


def verdict(book, res, a):
    """Luck check on the finished trades and with the rest as booked. True when a rule beats luck on both."""
    ok = []
    for which, sk, lab in (("hit", "sh", "finished trades only"), ("all", "sa", "rest as booked")):
        rs = [r for r in res if r[sk]]
        if not rs:
            print("   %s: no rule has enough finished trades in both halves to rank" % lab)
            ok.append(False)
            continue
        win, best = [r for r in rs if both(r[sk])], max(rs, key=lambda r: r[sk][0])
        b = rr.luck(book, rs, which, sk, a.draws)
        p = sum(x >= best[sk][0] for x in b) / len(b)
        print("   %s: %d of %d rules positive in both halves; best %s (half 1 %+.1f%%, half 2 %+.1f%%). "
              "A no-edge sniper does as well in %.0f%% of tries" % (
                  lab, len(win), len(rs), " ".join(best["label"].split()), best[sk][1], best[sk][2], 100 * p))
        for h, i, j in (("half 1", 1, 2), ("half 2", 2, 1)):
            k = max(rs, key=lambda r: r[sk][i] / r[sk][i + 2])
            print("      picked on %s alone: %s (%+.1f%%) -> other half %+.1f%%" % (
                h, " ".join(k["label"].split()), k[sk][i], k[sk][j]))
        ok.append(bool(win) and both(best[sk]) and p <= 0.05)
    return all(ok)


def reach_table(book):
    print("   reached  trades | stopped out FIRST at SL " + " ".join("%5d" % s for s in SLS))
    for tp in REACH:
        hit = [s for s in book.s if any(v >= tp for _, v in s.p)]
        row = [sum(1 for s in hit if s.trigger(tp, sl)[1] == "sl") for sl in SLS]
        print("   +%-3d%%     %4d  |                         %s" % (tp, len(hit), " ".join("%5d" % x for x in row)))


def report(a):
    a.sl, a.sl_delay, a.to = 25.0, 2.0, 300.0
    tr, _, _ = rh.prep(a)
    live = [t for t in tr if t.cost and t.cost >= rh.DUST_SOL]
    held = [t for t in live if not t.why and not t.nohold and t.path]
    blind = [t for t in live if not t.why and not t.nohold and not t.path]
    openc = [t for t in live if t.nohold and not t.why]
    odd = [t for t in live if t.why]
    if len(held) < 2 * a.min_half:
        print("too few trades with logged prices: %d" % len(held))
        return 1
    sims = [Sim(t, a.lag_used) for t in held]
    book = Book(sims, len(sims) // 2)
    split_t = held[book.half].t
    print("LIVE ride trades %s to %s UTC, halves split at %s" % (rh.day(held[0].t), rh.day(held[-1].t), rh.day(split_t)))
    print("  %d with our own price reads (the study), %d without any (left out), %d open-curve sells (no hold), %d not usable%s, "
          "%d dust" % (len(held), len(blind), len(openc), len(odd),
                       " (" + ", ".join("%s: %s" % (t.mint[:6], t.why) for t in odd[:6]) + ")" if odd else "", len(tr) - len(live)))
    ex = {}
    for t in held:
        ex[t.exit] = ex.get(t.exit, 0) + 1
    print("  real exits: " + ", ".join("%s %d" % (k, v) for k, v in sorted(ex.items(), key=lambda q: -q[1])))
    print("  our sells land %.2f s after the decision (median): that is the fill used" % a.lag_used)
    for k in ("sl", "tp"):
        g = [t.netp - (t.path[-1][2] - t.ov) for t in held if t.exit == k]
        if g:
            print("  real %s sells vs the read that triggered them: median %+.1f pts, worst %+.1f, n %d" % (k.upper(), st.median(g), min(g), len(g)))

    print("\n== 1. THE NEWEST TRADES and the SL that would have hit before the peak")
    want = [x for x in (a.show or "").split(",") if x]
    for s in [x for x in sims if any(x.t.mint.startswith(w) for w in want)] + \
            [x for x in sims[-a.newest:] if not any(x.t.mint.startswith(w) for w in want)]:
        pk = max(v for _, v in s.p)
        ps = next(q for q, v in s.p if v == pk)
        d, d0 = s.dip_before(ps), s.dip_before(ps, False)
        kill = [x for x in SLS if d is not None and d <= -x]
        print("   %s %-8s %5.2f SOL real %+6.1f%% (%s)  peak %+.1f%% at %.1f s  lowest before it %s%s  -> %s" % (
            rh.day(s.t.t), s.t.mint[:8], s.t.cost, s.t.netp, s.t.exit, pk, ps,
            "%+.1f%% from +2 s" % d if d is not None else "- (peak before the stop starts)",
            ", %+.1f%% in the first 2 s" % d0 if d0 is not None and (d is None or d0 < d) else "",
            "SL %s would have hit before the peak" % "/".join(map(str, kill)) if kill else "no SL of 5% or more hit before the peak"))
        print("      " + "  ".join("SL %d: %s" % (x, "%+.1f%% at %.1fs" % (r[0], r[2]) if r else "never")
                                 for x, r in ((x, s.run(None, x)) for x in SLS)))

    print("\n== 2. TRADES THAT REACHED EACH TP, and how many a stop would have taken out first")
    reach_table(book)
    print("   (a trade our real exit closed earlier never shows the higher levels, so the far rows are undercounts)")

    res = cells(book, a.min_half)
    osol = sum(t.net for t in openc)
    print("\n== 3. MEAN %% PER TRADE, all %d trades (open curves not in it)" % book.n)
    print("   a) finished trades only (n finished); * = under %.0f%% finished, biased, don't read it as a result" % (100 * DONE))
    print("   TP \\ SL " + "".join("%13d" % x for x in SLS))
    for tp in TPS[:-1]:
        print("   %-8s" % tp + "".join("%13s" % ("%s (%d)%s" % (
            m([x for x in r["hit"] if x is not None]).strip(), sum(x is not None for x in r["hit"]), " " if r["ok"] else "*"))
            for r in res if r["tp"] == tp))
    print("   b) the same with the not-reached trades at what they really made")
    print("   TP \\ SL " + "".join("%13d" % x for x in SLS))
    for tp in TPS:
        print("   %-8s" % (tp or "none") + "".join("%12s " % m(r["all"]).strip() for r in res if r["tp"] == tp))

    print("\n== 4. TIGHTER STOP at the live TP 30, and with no TP")
    print(HEAD)
    for tp in (30, None):
        for r in res:
            if r["tp"] == tp:
                print(line(book, r, osol))
    print("   (TP none: only stopped trades ever finish, so read its 'rest as booked' side only)")
    sc = sorted((r for r in res if r["sa"]), key=lambda r: -r["sa"][0])
    seen, uniq = set(), []
    for r in sc:                                            # the same outcome on every trade is listed once
        k = tuple(round(x, 6) for x in r["all"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    sc = uniq
    print("\n== 5. BEST 10 of the grid (by the worse half, rest as booked)")
    print(HEAD)
    for r in sc[:10]:
        print(line(book, r, osol))
    print("\n   the same rules at other fills, mean % with the rest as booked:")
    cur = [r for r in res if (r["tp"], r["sl"]) == (30, 25)]
    for r in cur + sc[:5]:
        v = [[s.run(r["tp"], r["sl"], q) for s in sims] for q in ("r1", "r2", a.lag_used)]
        v = [[x[0] if x else s.t.netp for x, s in zip(q, sims)] for q in v]
        print("   %-15s next read %s   2 reads %s   our real lag %s   and 2 pts worse %s" % (
            r["label"], m(v[0]), m(v[1]), m(v[2]), m([x - 2 for x in v[2]])))

    print("\n== 6. DOES ANY TP + SL BEAT LUCK?")
    print(" All %d trades:" % book.n)
    good = verdict(book, res, a)
    big = [s for s in sims if s.t.cost >= a.min_sol]
    bb = Book(big, sum(s.t.t < split_t for s in big))
    print(" Only the %d trades of %g SOL or more:" % (bb.n, a.min_sol))
    g2 = verdict(bb, cells(bb, a.min_half), a)
    print("\nANSWER: %s" % ("a TP + SL pair beats luck in every count above." if good and g2 else
                            "one size group beats luck, the other doesn't: not proven." if good or g2 else
                            "NO TP + SL pair beats luck on the live trades (same as the 26 Dec result)."))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    p.add_argument("--draws", type=int, default=1000)
    p.add_argument("--lag", type=float, default=None)
    p.add_argument("--min-half", type=int, default=6)
    p.add_argument("--min-sol", type=float, default=0.5)
    p.add_argument("--newest", type=int, default=8)
    p.add_argument("--show", default="2JLPCdCA,Gjg4Qcf4")
    return report(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
