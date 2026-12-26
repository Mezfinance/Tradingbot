#!/usr/bin/env python3
"""12-26 Jerome: 'do me a study for all of our live completion trades for every hold with SL30 and see which hold
would have been ev+'.

Every REAL landed ride trade (garm_trade ride rows with a bag; no paper, no bundle trader) replayed at every hold with
the stop loss at --sl % from +--sl-delay s (live: 30 from +2 s), no trail, no TP. Read-only: never sends a tx.

Hold = GRAD_RIDE_HOLD_S as live counts it: seconds from when the sniper SAW the bot's migration.

Price path per trade, best source first:
  path   the sniper's own pool reads while it held the bag (tp.path, ~0.15 s apart, % of real buy cost after pool fee)
  sell   what we really booked, at the landing slot of our sell (the anchor)
  chain  `fetch`: every pool state from our sell on, our own sell undone (PAID, needs --go)
  after  hold-after rows (+5/15/30/60/120/300 s after our sell, our sell undone): free, but a stop between two points
         is missed, so a trade resting on these is COARSE
  mark   gradmarks rows before the sell, for early trades that have no path
Exit at hold T: the first read at or past -SL% (from +delay, up to T) sells, else T sells; the fill is the price --lag
seconds later (default = the median decision -> landing time of our own sells). A stop on the last read before our
real sell = our real result. Net includes the sell tips / fees and everything already in the real buy cost.
Trades that ended curve_not_complete / self_crank never had a hold: the same net at every hold, shown apart.

    report  FREE. Coverage, check vs booked P&L, hold table (like for like: same trades in every row), each half, the
            hold picked on one half scored on the other, every trade, and what `fetch` would cost.
    fetch   PAID. Prints pools + credit estimate and spends nothing without --go. Stops a pool as soon as the stop has
            tripped. Key from env --key-env (default HELIUS_BACKUP_KEY). Saved per pool, reruns skip saved pools.
    early   PAID (12-26 Jerome: 'do we have the real 2s prices or do we have to fetch them?'). Only the trades whose
            first --early-to s (default 5) are not covered by the sniper's own reads: every pool state from the
            migration to that point -> ridehold-early.jsonl. Estimate only without --go; then `riderules.py --short`.

usage (box, /root/ls/prev2): ridehold.py report|fetch|early [--dir .] [--to 300] [--sl 30] [--sl-delay 2] [--lag X]
                             [--early-to 5] [--go] [--max-credits 5000]
"""
import argparse
import bisect
import glob
import json
import os
import random
import statistics as st
import sys
import time
import urllib.error
import urllib.request

HOLDS = (2, 5, 10, 15, 20, 25, 30, 40, 50, 60, 75, 90, 105, 120, 150, 180, 210, 240, 270, 300, 420, 600)
WSOL = "So11111111111111111111111111111111111111112"
SAVE = "ridehold-paths.jsonl"
EARLY = "ridehold-early.jsonl"
EARLY_PAGES = 15        # most pages (100 txs each) `early` reads on one pool
EARLY_PAD_S = 1.5       # read this far past the last hold, so a slow sell can be priced too
CREDITS_PER_100TX = 12.0
DENSE = ("path", "chain")
DUST_SOL = 0.05
KINDS = ("garm_trade", "garm_ride_after", "garm_ride_hold", "garm_ride_marks")


def num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def cp_out(tok, base, quote):
    return quote * tok / (base + tok) if base + tok > 0 else 0.0


def read_rows(paths):
    for p in paths:
        try:
            fh = open(p, errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if not any(k in line for k in KINDS):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("kind") in KINDS:
                    yield r


def load(d):
    trades, after, hold, marks, saved = {}, {}, {}, {}, {}
    files = sorted(set(glob.glob(os.path.join(d, "grad-ride*.jsonl")) + [os.path.join(d, "grad-marks.jsonl")]))
    for r in read_rows(files):
        k, sig = r["kind"], r.get("sell_sig")
        if k == "garm_trade":
            if r.get("ride") and not r.get("crew") and r.get("tokens"):
                trades[r.get("landed_sig") or (r.get("curve"), r.get("t"))] = r
        elif sig and k == "garm_ride_after":
            after[sig] = r
        elif sig and k == "garm_ride_hold" and (r.get("v") or 1) >= 3 and (r.get("hold") or sig not in hold):
            hold[sig] = r
        elif sig and k == "garm_ride_marks" and not (r.get("error") and sig in marks):
            marks[sig] = r
    early = {}
    for f, dst in ((SAVE, saved), (EARLY, early)):
        try:
            with open(os.path.join(d, f)) as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                        dst[r["sell_sig"]] = r
                    except (ValueError, KeyError):
                        continue
        except OSError:
            pass
    return sorted(trades.values(), key=lambda r: r.get("t") or 0), after, hold, marks, saved, files, early


class Trade:
    """One live trade: cost, booked net, and pts = [(t s after migration seen, NET % of cost, source)]."""

    def __init__(self, r, after, hold, marks, saved, early=None):
        s = r.get("sell") or {}
        self.r, self.sig = r, s.get("sell_sig")
        self.t, self.mint, self.exit = r.get("t") or 0, r.get("mint") or "", r.get("exit")
        self.after, self.h = after.get(self.sig) or {}, hold.get(self.sig) or {}
        self.m, self.saved = marks.get(self.sig) or {}, saved.get(self.sig)
        self.tp = r.get("tp") if isinstance(r.get("tp"), dict) else {}
        self.path = [p for p in self.tp.get("path") or [] if num(p[0]) and num(p[2])]
        cl = r.get("cost_lam")
        self.cost = cl / 1e9 if num(cl) and cl > 0 else self.m.get("cost_sol")
        self.net = r.get("true_net_sol")
        self.why, self.note, self.t_sell, self.pts, self.own_lag = None, "", None, [], None
        self.stopped_live = None
        self.early, self.gap, self.early_diff = (early or {}).get(self.sig), None, []
        self.nohold = bool(s.get("on_curve")) or self.exit in ("curve_not_complete", "self_crank")
        if not num(self.net):
            self.why = "no booked net"
        elif not self.cost:
            self.why = "buy cost unknown"
        elif self.nohold:
            pass
        elif not self.sig:
            self.why = "no landed sell on the row (sold by hand / bag left)"
        if self.why or self.nohold:
            return
        # wallet top-ups moved some early booked nets: trust what the sell tx paid when the two disagree
        got = self.h.get("sold_sol")
        if num(got) and abs((got - self.cost) - self.net) > max(0.05, 0.05 * self.cost):
            self.note = "booked %+.3f, sell tx says %+.3f: used the tx" % (self.net, got - self.cost)
            self.net = got - self.cost
        self.netp = 100.0 * self.net / self.cost
        self.ov = 100.0 * (self.h["tips_sol"] + 1e-5 if num(self.h.get("tips_sol")) else 0.0035) / self.cost
        self.gross = self.h.get("bag_gross_sol") or (self.saved or self.early or {}).get("gross_sol")

    def sell_slot(self):
        return self.h.get("sell_slot") or (self.r.get("sell") or {}).get("sell_slot") or self.after.get("sell_slot")

    def mig_slot(self):
        a, ss = self.after, self.sell_slot()
        if a.get("mig_slot") or self.m.get("mig_slot"):
            return a.get("mig_slot") or self.m.get("mig_slot")
        if ss and num(a.get("sell_after_mig_slots")):
            return ss - a["sell_after_mig_slots"]
        return (self.r.get("mig_seen") or {}).get("slot")

    def slot0(self, slot_med, see):
        """Slot the hold clock starts at: from our own first read, else migration + the usual slots until we see it."""
        if self.path and self.path[0][1]:
            return self.path[0][1] - self.path[0][0] / slot_med
        m = self.mig_slot()
        return m + see if m else None

    def slot_s(self):
        """Seconds per slot measured on this trade's own reads."""
        q = [p for p in self.path if p[1]]
        if len(q) > 5 and q[-1][1] - q[0][1] >= 10:
            return (q[-1][0] - q[0][0]) / (q[-1][1] - q[0][1])
        return None

    def place_sell(self, slot_med):
        """When our sell landed, on the hold clock."""
        ss = self.sell_slot()
        if self.path and ss and self.path[-1][1]:
            gap = (ss - self.path[-1][1]) * (self.slot_s() or slot_med)
            self.own_lag = max(0.0, gap)
            self.t_sell = self.path[-1][0] + self.own_lag
        elif self.path:
            self.t_sell = self.path[-1][0] + 1.0
        elif num(self.m.get("hold_s")):
            self.t_sell = float(self.m["hold_s"])
        elif num(self.after.get("sell_after_mig_slots")):
            self.t_sell = self.after["sell_after_mig_slots"] * slot_med
        else:
            self.why = "no migration -> sell time"

    def add_early(self, pts, slot_med, see):
        """`early` states on the hold clock. Before our own sell only where we logged no read (else they are the
        check against our reads). Returns the time the prices are known to, when that is past our sell."""
        e, s0, ss = self.early, self.slot0(slot_med, see), self.sell_slot()
        if not e or not self.gross or not e.get("val0") or s0 is None or not ss:
            return None
        net = [(sl, self.netp + 100.0 * self.gross * (v / e["val0"] - 1) / self.cost) for sl, v in e["states"]]
        if not net:
            return None
        hi = e["to_slot"]
        if self.path:                                     # our reads end at our sell: only what follows is new
            k = [x[0] for x in net]
            for t, sl, p in self.path:
                i = bisect.bisect_right(k, sl) - 1 if sl else -1
                if i >= 0 and sl < ss:
                    self.early_diff.append(net[i][1] - (p - self.ov))
        else:
            pts += [((sl - s0) * slot_med, v, "chain") for sl, v in net if sl < ss and (sl - s0) * slot_med < self.t_sell]
        pts += [(self.t_sell + (sl - ss) * slot_med, v, "chain") for sl, v in net if sl > ss]
        if hi >= ss:
            return self.t_sell + (hi - ss) * slot_med
        if pts and not self.path:                         # nothing is known from the read's end to our own sell
            t = (hi - s0) * slot_med
            pts.append((t, max(pts)[1], "chain"))
            self.gap = (t, self.t_sell)
        return None

    def build(self, sl, sl_delay, slot_med=0.22, see=0):
        pts = [(p[0], p[2] - self.ov, "path") for p in self.path]
        ts = self.t_sell
        if not pts:
            pts = [(x["s"], 100.0 * x["net_sol"] / self.cost, "mark") for x in self.m.get("marks") or []
                   if num(x.get("net_sol")) and num(x.get("s")) and x["s"] < ts]
        pts = [p for p in pts if p[0] < ts]
        end = ts
        if self.early and not self.saved:
            if not self.path:
                pts = []
            cov = self.add_early(pts, slot_med, see)
            if cov and cov > ts:
                end = cov
                last = max(pts)
                pts.append((cov, last[1] if last[0] > ts else self.netp, "chain"))
        pts.append((ts, self.netp, "sell"))
        if self.saved and self.gross and self.saved.get("val0"):
            for t, val in self.saved["states"]:
                if t > 0:
                    pts.append((ts + t, self.netp + 100.0 * self.gross * (val / self.saved["val0"] - 1) / self.cost,
                                "chain"))
            end = max(end, ts + (self.saved.get("covered_s") or 0))
            pts.sort(key=lambda p: p[0])
            if pts[-1][0] < end:                          # quiet pool: the last state holds until the read's end
                pts.append((end, pts[-1][1], "chain"))
        pts += [(ts + x["d"], self.netp + 100.0 * x["gain_sol"] / self.cost, "after")
                for x in self.h.get("hold") or [] if num(x.get("gain_sol")) and ts + x["d"] > end]
        self.pts = sorted(pts, key=lambda p: p[0])
        self.ts = [p[0] for p in self.pts]
        self.stopped_live = bool(self.path and self.path[-1][0] >= sl_delay and self.path[-1][2] <= -sl)

    def at(self, t):
        """Net % at time t, or None past the last point: step between dense reads, straight line otherwise."""
        if self.gap and self.gap[0] < t < self.gap[1]:
            return None
        i = bisect.bisect_right(self.ts, t) - 1
        if i < 0:                                         # before the first price: the first read only if it is near
            return self.pts[0][1] if self.pts[0][0] - t <= 1.5 else None
        a = self.pts[i]
        if a[0] == t:
            return a[1]
        if i + 1 >= len(self.pts):
            return a[1] if t - a[0] <= 3.0 else None
        b = self.pts[i + 1]
        if a[2] in DENSE and b[2] in DENSE:
            return a[1]
        return a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0])

    def run(self, T, sl, sl_delay, lag):
        """(net %, 'sl' / 'hold', exit s) or None when the prices don't reach T."""
        last_path = self.path[-1][0] if self.path else None
        if sl:
            for t, p, src in self.pts:
                if t > T:
                    break
                if t >= sl_delay and p + self.ov <= -sl:
                    if src == "path" and t == last_path:
                        return self.netp, "sl", t          # live sold on this very read
                    f = self.at(t + lag)
                    return (p if f is None else f), "sl", t
        v = self.at(T + lag)
        return None if v is None else (v, "hold", T)

    def dense_to(self):
        e = self.pts[0][0] if self.pts[0][2] in DENSE else 0.0
        for t, _, src in self.pts:
            if src not in DENSE + ("sell",):
                break
            e = t
        return e


def boot(xs, n=4000, seed=11):
    if len(xs) < 3:
        return float("nan"), float("nan")
    rnd, k = random.Random(seed), len(xs)
    ms = sorted(sum(rnd.choices(xs, k=k)) / k for _ in range(n))
    return ms[int(0.05 * n)], ms[int(0.95 * n) - 1]


def prep(a):
    raw, after, hold, marks, saved, files, early = load(a.dir)
    tr = [Trade(r, after, hold, marks, saved, early) for r in raw]
    ok = [t for t in tr if not t.why and not t.nohold]
    sm = [x for x in (t.slot_s() for t in ok) if x]
    slot_med = st.median(sm) if sm else 0.22
    # slots from the migration to the pool state of our first read at hold 0 (where the trade logged both)
    see = [t.path[0][1] - t.path[0][0] / slot_med - t.mig_slot() for t in ok if t.path and t.path[0][1] and t.mig_slot()]
    see = [x for x in see if 0 <= x <= 40]
    a.see_slots = st.median(see) if see else 2.0
    for t in ok:
        t.place_sell(slot_med)
        if not t.why:
            t.build(a.sl, a.sl_delay, slot_med, a.see_slots)
    lags = [t.own_lag for t in ok if t.own_lag is not None and t.own_lag < 10]
    a.lag_used = a.lag if a.lag is not None else (st.median(lags) if lags else 1.0)
    return tr, slot_med, files


def need_fetch(tr, a):
    """Trades whose result at some hold <= --to still rests on coarse points: [(trade, est credits, how)]."""
    out, known = [], []
    for t in tr:
        if t.why or t.nohold or t.saved or t.cost < DUST_SOL or t.t_sell >= a.to:
            continue
        x = t.run(t.t_sell, a.sl, a.sl_delay, a.lag_used)
        if t.path and x and x[1] == "sl":
            continue
        left, n = a.to - t.t_sell, None
        g = [(0, 0)] + [(h["d"], h["txs_since"]) for h in t.h.get("hold") or [] if num(h.get("txs_since"))]
        if len(g) > 1 and t.h.get("count_complete", True):
            for h in t.h.get("hold") or []:              # a coarse point already past the stop: the read ends there
                if num(h.get("gain_sol")) and t.netp + 100 * h["gain_sol"] / t.cost + t.ov <= -a.sl:
                    left = min(left, h["d"] + 5)
                    break
            lo = [q for q in g if q[0] <= left][-1]
            hi = next((q for q in g if q[0] > left), None)
            n = lo[1] + ((hi[1] - lo[1]) * (left - lo[0]) / (hi[0] - lo[0]) if hi else 0)
            known.append(n)
        out.append([t, n])
    med = st.median(known) if known else 5000
    return [(t, 12 + CREDITS_PER_100TX * ((med if n is None else n) / 100 + 1), n is not None) for t, n in out]


def need_early(tr, a):
    """Trades whose price somewhere in the first --early-to s is not one of our own reads: [(trade, blind)]."""
    return [(t, t.pts[0][0] > 1.5 or not t.path) for t in tr
            if not t.why and not t.nohold and not t.early and not t.saved and t.cost >= DUST_SOL
            and (not t.path or t.dense_to() < a.early_to + a.lag_used)]


def day(t):
    return time.strftime("%m-%d %H:%M", time.gmtime(t))


def table(name, tr, a, holds, fixed=()):
    """Like-for-like rows: only trades with a result at every hold. fixed = net % of the no-hold trades to add."""
    res = {T: [t.run(T, a.sl, a.sl_delay, a.lag_used) for t in tr] for T in holds}
    keep = [i for i in range(len(tr)) if all(res[T][i] for T in holds)]
    n = len(keep) + len(fixed)
    print("\n== %s: n %d%s" % (name, n, " (incl. %d curve_not_complete / self_crank at their booked loss)" % len(fixed)
                               if fixed else ""))
    if n < 3:
        print("   too few trades")
        return None
    items = [(tr[i].t, tr[i].cost, i) for i in keep] + [(t.t, t.cost, 100 * t.net / t.cost) for t in fixed]
    items.sort(key=lambda x: x[0])
    half = len(items) // 2
    base_T = 300 if 300 in holds else holds[-1]

    def pcts(T, sl=True):
        out = []
        for _, _, i in items:
            if isinstance(i, float):
                out.append(i)
            else:
                x = res[T][i] if sl else tr[i].run(T, 0, 0, a.lag_used)
                out.append(x[0] if x else None)
        return out
    base = pcts(base_T)
    print("   hold s   mean%%   [90%% range]      median%%  win%%  ex-best%%  half1%%  half2%%   stops | SOL, real sizes | "
          "vs %d s: mean diff [90%% range] | mean%% no SL" % base_T)
    rows = []
    for T in holds:
        p = pcts(T)
        lo, hi = boot(p)
        sol = sum(c * x / 100 for (_, c, _), x in zip(items, p))
        df = [x - y for x, y in zip(p, base)]
        dl, dh = boot(df)
        ns = [x for x in pcts(T, False) if x is not None]
        stops = sum(1 for i in keep if res[T][i][1] == "sl")
        m, h1, h2 = st.mean(p), st.mean(p[:half]), st.mean(p[half:])
        tag = ("EV+ solid" if lo > 0 and h1 > 0 and h2 > 0 else "EV+ both halves" if m > 0 and h1 > 0 and h2 > 0
               else "EV+ one half only" if m > 0 else "EV-")
        print("   %6d  %+6.1f  [%+6.1f, %+6.1f]  %+7.1f  %4.0f   %+6.1f   %+6.1f  %+6.1f   %5d | %+8.3f        | %+6.1f "
              "[%+5.1f, %+5.1f]            | %+6.1f   %s" % (
                  T, m, lo, hi, st.median(p), 100 * sum(x > 0 for x in p) / n, st.mean(sorted(p)[:-1]), h1, h2, stops,
                  sol, st.mean(df), dl, dh, st.mean(ns) if ns else float("nan"), tag))
        rows.append({"hold": T, "n": n, "mean": m, "lo": lo, "hi": hi, "median": st.median(p), "h1": h1, "h2": h2,
                     "sol": sol, "stops": stops, "tag": tag})
    for lab, k, o in (("half 1", "h1", "h2"), ("half 2", "h2", "h1")):
        b = max(rows, key=lambda r: r[k])
        print("   best hold on %s = %d s (%+.1f%%) -> other half %+.1f%% (%d s there: %+.1f%%)" % (
            lab, b["hold"], b[k], b[o], base_T, next(r for r in rows if r["hold"] == base_T)[o]))
    return rows


def report(a):
    tr, slot_med, files = prep(a)
    use = [t for t in tr if not t.why and not t.nohold and t.cost >= DUST_SOL]
    dust = [t for t in tr if not t.why and t.cost < DUST_SOL]
    nh = [t for t in tr if t.nohold and not t.why and t.cost >= DUST_SOL]
    print("files: %s" % ", ".join(os.path.basename(f) for f in files))
    if not tr:
        print("no landed ride trades found")
        return
    print("live ride trades with a bag: %d (%s to %s UTC) = %d with a hold, %d never held (%s), %d dust < %.2f SOL, "
          "%d unusable" % (len(tr), day(tr[0].t), day(tr[-1].t), len(use), len(nh), "curve_not_complete / self_crank",
                           len(dust), DUST_SOL, sum(1 for t in tr if t.why)))
    for t in tr:
        if t.why:
            print("   unusable %s %s exit %s: %s" % (day(t.t), t.mint[:8], t.exit, t.why))
    dense = [t for t in use if t.dense_to() >= a.to or (lambda x: x and x[1] == "sl" and x[2] <= t.dense_to())(
        t.run(a.to, a.sl, a.sl_delay, a.lag_used))]
    print("rule: SL %g%% from +%gs, no trail, no TP; sell lands %.2f s after the decision (%s); slot %.3f s" % (
        a.sl, a.sl_delay, a.lag_used, "--lag" if a.lag is not None else "median of our own sells", slot_med))
    blind = [t for t in use if t.pts[0][0] > 1.5]
    if blind:
        print("no price before our own sell on %d trades (no reads logged while held): left out of the like-for-like tables "
              "(before 12-26 ~01:20 their final result was wrongly shown at every shorter hold): %s" % (
                  len(blind), " ".join(t.mint[:8] for t in blind)))
    print("price path to +%d s: dense on %d of %d trades; the other %d have only a few points after our sell, so a stop "
          "between points is MISSED there (fetch fixes it)" % (a.to, len(dense), len(use), len(use) - len(dense)))

    print("\n== CHECK, our last pool read before selling vs what we booked (real minus read, % of cost)")
    by = {}
    for t in use:
        if t.path:
            by.setdefault(t.exit, []).append(t.netp - (t.path[-1][2] - t.ov))
    for k, v in sorted(by.items(), key=lambda kv: -len(kv[1])):
        print("   %-14s n %3d  median %+5.1f  mean %+5.1f  worst %+6.1f  best %+6.1f" % (
            k, len(v), st.median(v), st.mean(v), min(v), max(v)))
    dd = []
    for t in use:
        if t.saved and t.gross:
            for x in t.h.get("hold") or []:
                if num(x.get("gain_sol")) and t.t_sell + x["d"] <= t.dense_to():
                    dd.append(t.at(t.t_sell + x["d"]) - (t.netp + 100 * x["gain_sol"] / t.cost))
    if dd:
        print("   fetched path vs the sniper's hold-after reads: n %d median diff %+.2f, max %.1f" % (
            len(dd), st.median(dd), max(abs(x) for x in dd)))
    for t in use:
        if t.note:
            print("   %s %s: %s" % (day(t.t), t.mint[:8], t.note))

    holds = [T for T in HOLDS if T <= a.to]
    out = {"main": table("ALL HELD TRADES", use, a, holds),
           "with_nohold": table("ALL LANDED TRADES", use, a, holds, nh) if nh else None}

    def f(t, *ks):
        return next((t.r[k] for k in ks if num(t.r.get(k))), None)
    now = [t for t in use if (f(t, "rem_sol") or t.cost) <= 3.0 and (f(t, "rts") is None or f(t, "rts") <= 0.35)
           and (f(t, "top10") is None or f(t, "top10") < 0.5) and (f(t, "top1") is None or f(t, "top1") <= 0.45)]
    if len(now) != len(use):
        out["today_gates"] = table("HELD TRADES THAT PASS TODAY'S GATES (cap 3, rts 0.35, top10 0.5, top1 0.45)", now,
                                   a, holds)

    show = [T for T in (10, 30, 60, 90, 120, 180, 240, 300) if T <= a.to]
    print("\n== EVERY HELD TRADE, net % of cost at each hold (s = stopped at SL, - = no price that far); D dense C coarse")
    print("   time UTC     mint      cost   booked%  sold at  exit           " + " ".join("%6ds" % T for T in show)
          + "   stop at")
    for t in use:
        rs = [t.run(T, a.sl, a.sl_delay, a.lag_used) for T in show]
        x = next((r for r in rs if r and r[1] == "sl"), None)
        print("   %s %s %-8s %6.3f  %+7.1f  %5.0fs  %-14s %s   %s" % (
            day(t.t), "D" if t in dense else "C", t.mint[:8], t.cost, t.netp, t.t_sell, t.exit,
            " ".join("      -" if r is None else "%+6.1f%s" % (r[0], "s" if r[1] == "sl" else " ") for r in rs),
            "%.1fs" % x[2] if x else ""))
    for t in nh:
        print("   %s   %-8s %6.3f  %+7.1f  %s (no hold)" % (day(t.t), t.mint[:8], t.cost, 100 * t.net / t.cost, t.exit))

    q = need_fetch(tr, a)
    if q:
        print("\nTo price the %d coarse trades properly: `fetch` = ~%d credits (from the tx counts the sniper logged on "
              "%d of them, the median for the rest; less when a stop trips early)" % (
                  len(q), sum(x[1] for x in q), sum(1 for x in q if x[2])))
    dst = os.path.join(a.dir, "ridehold-report.json")
    with open(dst + ".tmp", "w") as fh:
        json.dump({"t": time.time(), "lag": a.lag_used, "tables": out}, fh)
    os.replace(dst + ".tmp", dst)


# -- fetch ----------------------------------------------------------------------------------------------------------
class OutOfCredits(Exception):
    pass


class RPC:
    def __init__(self, key, cap):
        self.url, self.cap, self.credits = "https://mainnet.helius-rpc.com/?api-key=" + key, cap, 0

    def __call__(self, method, params, cost=1):
        if self.credits + cost > self.cap:
            raise OutOfCredits("--max-credits %d reached" % self.cap)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        why = ""
        for i in range(5):
            try:
                req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=40) as r:
                    o = json.loads(r.read())
                if not o.get("error"):
                    self.credits += cost
                    return o.get("result")
                why = json.dumps(o["error"])[:160]
            except urllib.error.HTTPError as e:
                why = "HTTP %d %s" % (e.code, e.read()[:160].decode(errors="replace"))
            except Exception as e:  # noqa: BLE001 - never print the url, it holds the key
                why = type(e).__name__
            if "max usage" in why.lower():
                raise OutOfCredits("this Helius key is out of credits: " + why)
            time.sleep(1.5 * (i + 1))
        raise RuntimeError("%s failed: %s" % (method, why))


def amounts(meta, side, pool, mint):
    """(base, quote) raw amounts the pool holds in pre / post token balances."""
    b = q = None
    for x in meta.get(side) or []:
        if x.get("owner") == pool and x.get("mint") in (mint, WSOL):
            v = int((x.get("uiTokenAmount") or {}).get("amount") or 0)
            if x["mint"] == WSOL:
                q = max(q or 0, v)
            else:
                b = max(b or 0, v)
    return b, q


def sell_info(t, rpc):
    """Pool, tokens sold, SOL the pool paid, boost, value of the bag at our sell: from the hold-after row or our tx."""
    h = t.h
    if all(num(h.get(k)) for k in ("sold_tokens", "pool_paid_sol", "boost_sol", "val0_sol", "bag_gross_sol",
                                   "sell_slot", "sell_bt")) and h.get("pool"):
        return {"pool": h["pool"], "tok": h["sold_tokens"], "paid": h["pool_paid_sol"] * 1e9,
                "boost": h["boost_sol"] * 1e9, "val0": h["val0_sol"] * 1e9, "gross": h["bag_gross_sol"],
                "slot": h["sell_slot"], "bt": h["sell_bt"]}
    import base64

    import grad_arm as ga                     # beside us on the box; pure helpers only
    tx = rpc("getTransaction", [t.sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                        "commitment": "confirmed"}], 1)
    if not tx or (tx.get("meta") or {}).get("err"):
        raise RuntimeError("sell tx not found / failed")
    k0 = tx["transaction"]["message"]["accountKeys"][0]
    me = k0.get("pubkey") if isinstance(k0, dict) else k0
    pool = ga._sell_pool(tx, t.mint, me)
    if not pool:
        raise RuntimeError("pool not found in the sell tx")
    b0, q0 = amounts(tx["meta"], "preTokenBalances", pool, t.mint)
    b1, q1 = amounts(tx["meta"], "postTokenBalances", pool, t.mint)
    if None in (b0, q0, b1, q1) or b1 <= b0 or q0 <= q1:
        raise RuntimeError("sell tx did not move the pool as a sell")
    acc = rpc("getAccountInfo", [pool, {"encoding": "base64", "commitment": "confirmed"}], 1)
    boost = ga.gc_pool_virtual_quote(base64.b64decode(acc["value"]["data"][0])) or 0
    paid = q0 - q1
    return {"pool": pool, "tok": b1 - b0, "paid": paid, "boost": boost, "val0": cp_out(b1 - b0, b0, q0 + boost),
            "gross": (paid - ga._sell_breakdown(tx, pool, me)["pool_fee"]) / 1e9, "slot": tx["slot"],
            "bt": tx["blockTime"]}


def fetch_one(t, rpc, a, slot_med):
    i = sell_info(t, rpc)
    t.gross = t.gross or i["gross"]
    left = a.to - t.t_sell + a.lag_used + 3
    states, tok, pages, trip, covered, slot_s = [], None, 0, None, 0.0, slot_med
    while covered < left:
        q = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100, "encoding": "json",
             "maxSupportedTransactionVersion": 1,
             "filters": {"blockTime": {"gte": int(i["bt"]), "lte": int(i["bt"] + left + 2)}, "status": "succeeded"}}
        if tok:
            q["paginationToken"] = tok
        res = rpc("getTransactionsForAddress", [i["pool"], q], int(CREDITS_PER_100TX)) or {}
        pages += 1
        data = res.get("data") or []
        for x in data:
            sl, bt = x.get("slot") or 0, x.get("blockTime")
            if sl <= i["slot"]:
                continue
            if bt and bt - i["bt"] >= 5:
                slot_s = (bt - i["bt"]) / (sl - i["slot"])
            covered = max(covered, (sl - i["slot"]) * slot_s)
            b, qv = amounts(x.get("meta") or {}, "postTokenBalances", i["pool"], t.mint)
            if not b or qv is None or b - i["tok"] <= 0:
                continue
            val = cp_out(i["tok"], b - i["tok"], qv + i["paid"] + i["boost"])
            states.append([sl - i["slot"], val])
            nets = t.netp + 100 * t.gross * (val / i["val0"] - 1) / t.cost + t.ov
            if trip is None and nets <= -a.sl and t.t_sell + covered >= a.sl_delay:
                trip = covered
        tok = res.get("paginationToken")
        if not tok or not data:
            covered = left
            break
        if trip is not None and covered > trip + a.lag_used + 3:
            break
    return {"sell_sig": t.sig, "mint": t.mint, "pool": i["pool"], "val0": i["val0"], "gross_sol": t.gross,
            "covered_s": round(min(covered, left), 2), "slot_s": round(slot_s, 4), "pages": pages, "tripped": trip,
            "states": [[round(n * slot_s, 3), round(v)] for n, v in states]}


def fetch(a):
    tr, slot_med, _ = prep(a)
    q = need_fetch(tr, a)
    est = sum(x[1] for x in q)
    print("%d trades need the pool path after our sell; estimate ~%d credits (%d from logged tx counts); cap %d" % (
        len(q), est, sum(1 for x in q if x[2]), a.max_credits))
    for t, c, known in q:
        print("   %s %s sold at +%.0fs  ~%d credits%s" % (day(t.t), t.mint[:8], t.t_sell, c, "" if known else " (guess)"))
    if not a.go:
        print("nothing spent. Add --go to fetch.")
        return 0
    key = os.environ.get(a.key_env)
    if not key:
        print("%s is not in the environment: run  set -a; . ~/.shredenv; set +a  first" % a.key_env)
        return 1
    rpc = RPC(key, a.max_credits)
    for t, _, _ in q:
        c0 = rpc.credits
        try:
            row = fetch_one(t, rpc, a, slot_med)
        except OutOfCredits as e:
            print("STOPPED: %s. Saved pools are kept, rerun to continue." % e)
            break
        except Exception as e:  # noqa: BLE001 - one bad pool must not lose the rest
            print("   %s ERROR %s" % (t.mint[:8], str(e)[:160]))
            continue
        with open(os.path.join(a.dir, SAVE), "a") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        print("   %s %d states, %s, %d credits (total %d)" % (
            t.mint[:8], len(row["states"]), "stop at +%.0fs after our sell" % row["tripped"]
            if row["tripped"] is not None else "to +%.0fs" % (t.t_sell + row["covered_s"]), rpc.credits - c0,
            rpc.credits), flush=True)
    print("done, ~%d credits" % rpc.credits)
    return 0


def early_one(t, rpc, a, slot_med):
    """Every pool state (last one per slot) from the migration to --early-to + pad on the hold clock."""
    i = sell_info(t, rpc)
    t.gross = t.gross or i["gross"]
    mig, s0 = t.mig_slot(), t.slot0(slot_med, a.see_slots)
    if s0 is None:
        raise RuntimeError("no migration slot logged")
    lo = int(min(mig or s0, s0))
    hi = int(s0 + (a.early_to + EARLY_PAD_S) / slot_med) + 2          # exclusive
    states, tok, pages, sold, top = {}, None, 0, False, lo - 1
    while pages < EARLY_PAGES:
        q = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100, "encoding": "json",
             "maxSupportedTransactionVersion": 1, "filters": {"slot": {"gte": lo, "lt": hi}, "status": "succeeded"}}
        if tok:
            q["paginationToken"] = tok
        res = rpc("getTransactionsForAddress", [i["pool"], q], int(CREDITS_PER_100TX)) or {}
        pages += 1
        data = res.get("data") or []
        for x in data:
            sl = x.get("slot") or 0
            sold = sold or sl > i["slot"] or t.sig in ((x.get("transaction") or {}).get("signatures") or [])
            b, qv = amounts(x.get("meta") or {}, "postTokenBalances", i["pool"], t.mint)
            if not b or qv is None:
                continue
            if sold:                                                   # our own sell undone
                b, qv = b - i["tok"], qv + i["paid"]
            if b > 0:
                states[sl] = round(cp_out(i["tok"], b, qv + i["boost"]))
                top = max(top, sl)
        tok = res.get("paginationToken")
        if not tok or not data:
            top = hi - 1
            break
    if not states:
        raise RuntimeError("no pool state in slots %d-%d" % (lo, hi - 1))
    return {"sell_sig": t.sig, "mint": t.mint, "pool": i["pool"], "val0": i["val0"], "gross_sol": t.gross,
            "mig_slot": mig, "from_slot": lo, "to_slot": top, "full": top == hi - 1, "pages": pages,
            "states": sorted(states.items())}


def early(a):
    tr, slot_med, _ = prep(a)
    q = need_early(tr, a)
    nb = sum(1 for x in q if x[1])
    page = int(CREDITS_PER_100TX)
    print("%d trades have no real price somewhere in the first %g s: %d with no read before our own sell, %d sold before then"
          % (len(q), a.early_to, nb, len(q) - nb))
    for t, blind in q:
        print("   %s %s sold at +%.1fs  booked %+.1f%%  %s" % (
            day(t.t), t.mint[:8], t.t_sell, t.netp, "no reads" if blind else "sold early"))
    print("estimate: ~%d credits if a pool has ~500 txs in that window (a guess, %d credits per 100 txs); at most %d "
          "(%d pages per pool, --max-credits %d)" % (
              len(q) * (5 * page + 2), page, min(a.max_credits, len(q) * (EARLY_PAGES * page + 2)), EARLY_PAGES,
              a.max_credits))
    if not a.go:
        print("nothing spent. Add --go to fetch.")
        return 0
    key = os.environ.get(a.key_env)
    if not key:
        print("%s is not in the environment: run  set -a; . ~/.shredenv; set +a  first" % a.key_env)
        return 1
    rpc, bad = RPC(key, a.max_credits), 0
    for t, _ in q:
        c0 = rpc.credits
        try:
            row = early_one(t, rpc, a, slot_med)
        except OutOfCredits as e:
            print("STOPPED: %s. Saved pools are kept, rerun to continue." % e)
            return 1
        except Exception as e:  # noqa: BLE001 - one bad pool must not lose the rest
            bad += 1
            print("   %s ERROR %s" % (t.mint[:8], str(e)[:160]))
            continue
        with open(os.path.join(a.dir, EARLY), "a") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        print("   %s prices in %d slots%s, %d credits (total %d)" % (
            t.mint[:8], len(row["states"]), "" if row["full"] else " (CUT at the page cap)", rpc.credits - c0,
            rpc.credits), flush=True)
    print("done, ~%d credits, %d failed" % (rpc.credits, bad))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=("report", "fetch", "early"))
    p.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    p.add_argument("--to", type=float, default=300.0)
    p.add_argument("--sl", type=float, default=30.0)
    p.add_argument("--sl-delay", type=float, default=2.0)
    p.add_argument("--lag", type=float, default=None)
    p.add_argument("--early-to", type=float, default=5.0)
    p.add_argument("--go", action="store_true")
    p.add_argument("--max-credits", type=int, default=5000)
    p.add_argument("--key-env", default="HELIUS_BACKUP_KEY")
    a = p.parse_args(argv)
    return {"report": report, "fetch": fetch, "early": early}[a.cmd](a) or 0


if __name__ == "__main__":
    sys.exit(main())
