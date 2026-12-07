"""Wash-bot rhythm study (12-04, Jerome: "see if you can pick washbot rhythm for these pools, that was the original
idea"). Read only, no Helius. Same flows files, dedup, trim, pull guard and artifact drop as `absmove_lead`.

Question: do the bots that trade hand-made pumpswap pools run on a rhythm (fixed slot spacing, alternating buy/sell
legs, fixed leg sizes, a wallet buying on a clock) that predicts the NEXT leg well enough to buy ahead of a buy leg
at the front of N+1 and sell 2-3 slots later (hold 3 is the max) after the 1% round trip and size impact?

What the files carry (checked 12-04):
  * capture merges (ourflows-ABC-cov / -lut / ourflows / -full): per slot, the Helius end-of-slot reserves (price,
    SOL), Helius per-slot buy/sell SOL sums (`amt`, 12-01+ merges only), and from our shred decode the BUYER wallet
    of each buy (fee payer) but sells only as a count (no wallet) and no per-swap size.
  * flows-cache (watch_flurry, Helius launch_record): one row per swap with fee payer, signed token and SOL size;
    first 180 s from creation only.
So the slot-level rhythm (net leg direction = sign of the price change, net leg size = SOL reserve change) is read
on every pool; per-wallet cadence + size is read on the per-swap recs, and buyer-wallet cadence on both.

Part 1 DETECT (per pool with >= MIN_EVENTS price-changing slots, each against the same pool shuffled SHUFFLES times,
so a stat only counts as rhythm where it beats its own shuffle):
  alternation   share of consecutive legs with opposite direction (wash: B S B S)
  gap repeat    share of consecutive inter-leg gaps within 1 slot of each other (a clock)
  size repeat   share of consecutive legs whose |SOL change| is within 10% (fixed-size legs)
  pair match    share of B->S pairs whose sizes are within 10% (a round trip that nets to zero)
  wallets       per-swap recs: payers with >= 4 legs in a pool, their gap CV / size CV / alternation; buyer wallets
                (both kinds) with >= 4 buy slots and their gap CV.
Part 2 TRADE (causal: each rule reads only slots <= the decision slot N; entry front of N+1, holds 2 and 3):
  ctrl all       every leg (decide on the leg's slot)
  ctrl sell      every SELL leg (the baseline any "buy after the sell leg" rule must beat)
  alt4 / alt6    last 4 / 6 legs alternate and the last is a sell (next leg should be a buy)
  alt4 size      alt4 and the last 4 legs' sizes within 15% of their median (a fixed-size wash pair)
  clock pair     last 4 legs evenly spaced (gaps within 1), alternating, last a sell -> next buy predicted at
                 last + gap; decide at that slot - 1 (land just before it), only if no leg came in between
  clock buys     last 4 legs evenly spaced and all buys (a buy bot on a clock) -> next buy at last + gap
  clock buys 3 / clock buys 2   the same with the last 3 / 2 up legs (predicted leg = median of those legs)
  wallet clock   a buyer wallet whose last 3 buys are evenly spaced -> its next buy at last + gap
Clock rules are also split by the predicted gap (1, 2-3, 4-10, 11+ slots). hit% = an up leg lands in (N, N+h]
before any down leg (did the predicted buy come?). Returns: mid-to-mid and with a buy of 0.2/0.5/1/2% of the pool's
SOL (constant-product impact on both legs, same formula as the dip size sweep), split halves A/B, per file.
Mid-to-mid on untouched pools: a hypothesis only (CLAUDE.md conventions).

python -m tradingbot.wash_rhythm --flows a.jsonl [b.jsonl ...] [--min-sol-res 20] [--holds 2,3] [--cost-pct 1.0]
"""
from __future__ import annotations

import argparse
import bisect
import math
import random
import statistics
import time
from collections import defaultdict

from . import absmove_lead as al
from .absmove_lead import _band_label
from . import flurry_study as fl

MIN_EVENTS = 8
SHUFFLES = 10
SIZE_TOL = math.log(1.10)            # sizes "equal" within 10%
SIZE_TOL_RULE = 0.15                 # alt4 size: within 15% of the median
MIN_LEGS_WALLET = 4
CLOCK_CV = 0.25                      # gap CV at or under this = clockwork
FIXED_CV = 0.05                      # size CV at or under this = fixed size
FRACS = (0.002, 0.005, 0.01, 0.02)
GAP_BUCKETS = ((1, 1, "g1"), (2, 3, "g2-3"), (4, 10, "g4-10"), (11, 10 ** 9, "g11+"))
EPS = 1e-7


class Series:
    """One pool's slot path with O(log n) carry-forward lookups and its legs (price-changing slots)."""

    def __init__(self, flow):
        slots = flow["slots"]
        self.pull = flow["pull_slot"]
        self.s = [x["slot"] for x in slots]
        self.p = [x["price"] for x in slots]
        sol, last = [], None
        for x in slots:
            if x.get("sol") is not None:
                last = x["sol"]
            sol.append(last)
        self.sol = sol
        self.legs = []                                   # (slot, sign, |rel|, dsol)
        for i in range(1, len(slots)):
            rel = self.p[i] / self.p[i - 1] - 1.0
            if abs(rel) < EPS:
                continue
            ds = (sol[i] - sol[i - 1]) if sol[i] is not None and sol[i - 1] is not None else None
            self.legs.append((self.s[i], 1 if rel > 0 else -1, abs(rel), ds))
        self.leg_slots = [lg[0] for lg in self.legs]

    def _i(self, slot):
        return bisect.bisect_right(self.s, slot) - 1

    def price(self, slot):
        i = self._i(slot)
        return self.p[i] if i >= 0 else None

    def sol_at(self, slot):
        i = self._i(slot)
        return self.sol[i] if i >= 0 else None

    def trade(self, n, h, cost):
        """fl._scalp at decision slot n (entry front of n+1, exit end of n+h) with the same pull guard.
        Returns (ret, leg) with leg = (gross, SOL at entry, SOL at exit) or None on a rug; None if untradable."""
        entry = self.price(n)
        if not entry:
            return None
        if self.pull is not None and n < self.pull <= n + h:
            return (-1.0, None)
        if fl.PULL_GUARD:
            s0 = self.sol_at(n)
            if s0 is not None:
                if s0 < fl.MIN_SOL_RES:
                    return None
                floor = (1.0 - fl.PULL_DROP_FRAC) * s0
                j = bisect.bisect_right(self.s, n)
                while j < len(self.s) and self.s[j] <= n + h:
                    if self.sol[j] is not None and self.sol[j] <= floor:
                        return (-1.0, None)
                    j += 1
        px = self.price(n + h)
        if not px:
            return None
        r = max(-1.0, min(px / entry - 1.0 - cost, fl.RET_CAP))
        se, sx = self.sol_at(n), self.sol_at(n + h)
        return (r, (px / entry, se, sx) if se and sx else None)

    def hit(self, n, h):
        """True if the first leg in (n, n+h] is an up leg; False if it is down or none comes."""
        j = bisect.bisect_right(self.leg_slots, n)
        return j < len(self.legs) and self.legs[j][0] <= n + h and self.legs[j][1] > 0


# ---------------------------------------------------------------- per-swap / buyer extraction

def swap_legs(rec):
    """Per-swap legs [(slot, payer, +1 buy / -1 sell, SOL size)] when the rec carries real sizes (a Helius
    launch_record), else []. Capture rows carry +-1e-9 placeholders and anonymous sells, so they give []."""
    out = []
    for r in rec.get("txs") or []:
        if len(r) > fl._FAILED and r[fl._FAILED]:
            continue
        slot, payer, td, sd = r[fl._SLOT], r[fl._PAYER], r[fl._TOKD] or 0.0, r[fl._SOLD] or 0.0
        if slot is None or payer is None or abs(sd) < 1e-6:
            continue
        k = fl.classify(td, sd)
        if k in ("buy", "sell"):
            out.append((slot, payer, 1 if k == "buy" else -1, abs(sd)))
    return out


def buyer_slots(rec):
    """{wallet: sorted buy slots} from every row that is a buy with a payer (capture buyers and Helius buys)."""
    by = defaultdict(set)
    for r in rec.get("txs") or []:
        if len(r) > fl._FAILED and r[fl._FAILED]:
            continue
        if r[fl._SLOT] is None or r[fl._PAYER] is None:
            continue
        if fl.classify(r[fl._TOKD] or 0.0, r[fl._SOLD] or 0.0) == "buy":
            by[r[fl._PAYER]].add(r[fl._SLOT])
    return {w: sorted(v) for w, v in by.items()}


# ---------------------------------------------------------------- part 1: detection

def _alt(signs):
    return sum(a != b for a, b in zip(signs, signs[1:])) / (len(signs) - 1)


def _gap_rep(gaps):
    return sum(abs(a - b) <= 1 for a, b in zip(gaps, gaps[1:])) / (len(gaps) - 1) if len(gaps) > 1 else None


def _size_rep(sizes):
    pairs = [(a, b) for a, b in zip(sizes, sizes[1:]) if a and b]
    return sum(abs(math.log(b / a)) <= SIZE_TOL for a, b in pairs) / len(pairs) if pairs else None


def _pair_match(signs, sizes):
    pairs = [(a, b) for (sa, a), (sb, b) in zip(zip(signs, sizes), zip(signs[1:], sizes[1:]))
             if sa > 0 > sb and a and b]
    return sum(abs(math.log(b / a)) <= SIZE_TOL for a, b in pairs) / len(pairs) if pairs else None


def pool_stats(ser, seed):
    """{stat: (observed, shuffled mean)} for one pool, or None if too few legs."""
    if len(ser.legs) < MIN_EVENTS:
        return None
    signs = [lg[1] for lg in ser.legs]
    gaps = [b - a for a, b in zip(ser.leg_slots, ser.leg_slots[1:])]
    sizes = [abs(lg[3]) if lg[3] else None for lg in ser.legs]
    rng = random.Random(seed)
    out = {}
    for name, fn, arg in (("alternation", _alt, signs), ("gap repeat", _gap_rep, gaps),
                          ("size repeat", _size_rep, sizes)):
        obs = fn(arg)
        if obs is None:
            continue
        null = []
        for _ in range(SHUFFLES):
            sh = list(arg)
            rng.shuffle(sh)
            v = fn(sh)
            if v is not None:
                null.append(v)
        out[name] = (obs, statistics.fmean(null) if null else obs)
    obs = _pair_match(signs, sizes)
    if obs is not None:
        null = []
        for _ in range(SHUFFLES):
            sh = list(zip(signs, sizes))
            rng.shuffle(sh)
            v = _pair_match([a for a, _ in sh], [b for _, b in sh])
            if v is not None:
                null.append(v)
        out["pair match"] = (obs, statistics.fmean(null) if null else obs)
    return out


def _cv(xs):
    if len(xs) < 2:
        return None
    m = statistics.fmean(xs)
    return statistics.pstdev(xs) / m if m > 0 else None


def wallet_stats(legs):
    """Per payer with >= MIN_LEGS_WALLET legs: (n legs, gap CV, size CV, alternation)."""
    by = defaultdict(list)
    for slot, payer, side, size in legs:
        by[payer].append((slot, side, size))
    out = {}
    for w, xs in by.items():
        if len(xs) < MIN_LEGS_WALLET:
            continue
        xs.sort()
        gaps = [b[0] - a[0] for a, b in zip(xs, xs[1:])]
        out[w] = (len(xs), _cv(gaps), _cv([x[2] for x in xs]), _alt([x[1] for x in xs]))
    return out


def render_detect(stats_by_pool, file_of, files, wallets, buyers, n_swap_pools):
    out = ["PART 1  DETECT  (per pool with >= %d legs; each stat vs the same pool shuffled %d times)"
           % (MIN_EVENTS, SHUFFLES),
           "stat          pools  obs mean  shuffled  excess   pools obs-shuf>=0.2   per file (pools excess)"]
    for name in ("alternation", "gap repeat", "size repeat", "pair match"):
        rows = [(p, s[name]) for p, s in stats_by_pool.items() if name in s]
        if not rows:
            out.append(f"{name:13} {0:5d}")
            continue
        obs = statistics.fmean(v[0] for _, v in rows)
        nul = statistics.fmean(v[1] for _, v in rows)
        big = sum(1 for _, v in rows if v[0] - v[1] >= 0.2)
        parts = []
        for f in files:
            g = [v for p, v in rows if file_of.get(p) == f]
            if g:
                parts.append(f"{f.rsplit('/', 1)[-1].replace('.jsonl', '')} {len(g)} "
                             f"{statistics.fmean(a - b for a, b in g):+.3f}")
        out.append(f"{name:13} {len(rows):5d}  {obs:8.3f}  {nul:8.3f}  {obs - nul:+.3f}   "
                   f"{big:5d} ({100 * big / len(rows):4.1f}%)   " + " | ".join(parts))
    both = [p for p, s in stats_by_pool.items()
            if s.get("alternation", (0, 0))[0] >= 0.8 and s.get("gap repeat", (0, 0))[0] >= 0.5]
    out.append(f"pools with alternation >= 0.8 AND gap repeat >= 0.5 (wash on a clock): {len(both)} of "
               f"{len(stats_by_pool)}")
    out.append("")
    out.append(f"WALLETS  per-swap recs: {n_swap_pools} pools")
    ws = [v for pool in wallets.values() for v in pool.values()]
    if ws:
        clock = [v for v in ws if v[1] is not None and v[1] <= CLOCK_CV]
        fixed = [v for v in ws if v[2] is not None and v[2] <= FIXED_CV]
        both_w = [v for v in clock if v[2] is not None and v[2] <= FIXED_CV]
        alt = [v for v in ws if v[3] >= 0.8]
        pools_clock = sum(1 for pool in wallets.values()
                          if any(v[1] is not None and v[1] <= CLOCK_CV for v in pool.values()))
        out.append(f"  payers with >= {MIN_LEGS_WALLET} legs: {len(ws)} (median {statistics.median(v[0] for v in ws):g}"
                   f" legs); gap CV <= {CLOCK_CV}: {len(clock)}; size CV <= {FIXED_CV}: {len(fixed)}; both: "
                   f"{len(both_w)}; own legs alternate >= 0.8: {len(alt)}; pools with a clockwork payer: "
                   f"{pools_clock}")
    else:
        out.append("  no per-swap recs (only flows-cache / Helius launch_record recs carry per-swap wallets + sizes)")
    bs = [v for pool in buyers.values() for v in pool]
    if bs:
        clock = sum(1 for v in bs if v is not None and v <= CLOCK_CV)
        out.append(f"  buyer wallets with >= {MIN_LEGS_WALLET} buy slots (all files): {len(bs)}; gap CV <= "
                   f"{CLOCK_CV}: {clock} ({100 * clock / len(bs):.1f}%); pools with one: "
                   f"{sum(1 for pool in buyers.values() if any(v is not None and v <= CLOCK_CV for v in pool))}")
    return out


# ---------------------------------------------------------------- part 2: rules

def _even(gaps):
    return gaps and min(gaps) >= 1 and max(gaps) - min(gaps) <= 1


def _gap_label(g):
    return next(lab for lo, hi, lab in GAP_BUCKETS if lo <= g <= hi)


def pool_fires(ser, rec):
    """{rule: set of decision slots N} for one pool (causal)."""
    fires = defaultdict(set)
    L, ls = ser.legs, ser.leg_slots
    for j, (slot, sign, _rel, _ds) in enumerate(L):
        fires["ctrl all"].add(slot)
        if sign < 0:
            fires["ctrl sell"].add(slot)
        for k in (4, 6):
            if j >= k - 1 and sign < 0:
                sg = [L[x][1] for x in range(j - k + 1, j + 1)]
                if all(a != b for a, b in zip(sg, sg[1:])):
                    fires[f"alt{k}"].add(slot)
                    if k == 4:
                        sz = [abs(L[x][3]) if L[x][3] else 0.0 for x in range(j - 3, j + 1)]
                        med = statistics.median(sz)
                        if med > 0 and all(abs(z / med - 1.0) <= SIZE_TOL_RULE for z in sz):
                            fires["alt4 size"].add(slot)
        if j >= 3:
            sl = ls[j - 3:j + 1]
            gaps = [b - a for a, b in zip(sl, sl[1:])]
            if _even(gaps):
                g = int(statistics.median(gaps))
                n = slot + g - 1                              # land at the front of the predicted leg's slot
                nxt = ls[j + 1] if j + 1 < len(ls) else None
                if nxt is None or nxt > n:                    # nothing new seen by the decision slot
                    sg = [L[x][1] for x in range(j - 3, j + 1)]
                    if sign < 0 and all(a != b for a, b in zip(sg, sg[1:])):
                        fires["clock pair"].add(n)
                        fires[f"clock pair {_gap_label(g)}"].add(n)
                    if all(x > 0 for x in sg):
                        fires["clock buys"].add(n)
                        fires[f"clock buys {_gap_label(g)}"].add(n)
        for k in (2, 3):                                      # shorter clocks (12-07, Jerome): last k legs up, evenly spaced
            if j < k - 1 or sign <= 0:
                continue
            sl = ls[j - k + 1:j + 1]
            gaps = [b - a for a, b in zip(sl, sl[1:])]
            if not _even(gaps) or not all(L[x][1] > 0 for x in range(j - k + 1, j + 1)):
                continue
            g = int(statistics.median(gaps))
            n = slot + g - 1
            nxt = ls[j + 1] if j + 1 < len(ls) else None
            if nxt is None or nxt > n:
                fires[f"clock buys {k}"].add(n)
                fires[f"clock buys {k} {_gap_label(g)}"].add(n)
    for _w, bs in buyer_slots(rec).items():
        for j in range(2, len(bs)):
            gaps = [bs[j - 1] - bs[j - 2], bs[j] - bs[j - 1]]
            if not _even(gaps):
                continue
            g = int(statistics.median(gaps))
            n = bs[j] + g - 1
            if j + 1 < len(bs) and bs[j + 1] <= n:
                continue
            fires["wallet clock"].add(n)
            fires[f"wallet clock {_gap_label(g)}"].add(n)
    return fires


RULE_ORDER = ["ctrl all", "ctrl sell", "alt4", "alt6", "alt4 size", "clock pair"] \
    + [f"clock pair {lab}" for *_x, lab in GAP_BUCKETS] + ["clock buys"] \
    + [f"clock buys {lab}" for *_x, lab in GAP_BUCKETS] + ["clock buys 3", "clock buys 2"] + ["wallet clock"] \
    + [f"wallet clock {lab}" for *_x, lab in GAP_BUCKETS]


def render_trade(trades, holds, cost, file_of, files):
    """trades[(rule, h)] = [(pool, ret, leg, hit)]."""
    out = [f"PART 2  TRADE  (entry front of N+1; mean/median % after the {cost * 100:g}% round trip; size = % of "
           f"pool SOL at entry, constant-product impact both legs)",
           "A rule is worth a live test only if it beats 'ctrl sell' on hit% AND median, keeps a positive median "
           "at a real size in both halves A/B, and the files agree."]
    for h in holds:
        out.append("")
        out.append(f"== hold {h} ==")
        out.append("rule                    n pools  hit%   mean  median  win%   0.2%    0.5%    1%     2%    "
                   "half A  B med")
        for rule in RULE_ORDER:
            rows = trades.get((rule, h)) or []
            if not rows:
                out.append(f"{rule:20} {0:5d}")
                continue
            rets = [r for _, r, _, _ in rows]
            hit = 100.0 * sum(1 for *_x, ht in rows if ht) / len(rows)
            sized = []
            for fr in FRACS:
                s = al.sized_frac([(p, None, r, lg) for p, r, lg, _ in rows], cost, fr)
                sized.append(f"{statistics.median(s) * 100:+6.1f}" if s else "   -  ")
            ha = [r for p, r, _, _ in rows if al._half(p) == 0]
            hb = [r for p, r, _, _ in rows if al._half(p) == 1]
            ma = statistics.median(ha) * 100 if ha else float("nan")
            mb = statistics.median(hb) * 100 if hb else float("nan")
            out.append(f"{rule:20} {len(rows):5d} {len({p for p, *_x in rows}):5d} {hit:5.1f} "
                       f"{statistics.fmean(rets) * 100:+6.1f}  {statistics.median(rets) * 100:+6.1f} "
                       f"{100 * sum(r > 0 for r in rets) / len(rets):5.0f}  " + "  ".join(sized)
                       + f"   {ma:+6.1f} {mb:+6.1f}")
            if files and len(files) > 1 and not rule.startswith(("clock pair g", "clock buys g", "wallet clock g")):
                parts = []
                for f in files:
                    g = [(r, ht) for p, r, _, ht in rows if file_of.get(p) == f]
                    if g:
                        rr = [r for r, _ in g]
                        parts.append(f"{f.rsplit('/', 1)[-1].replace('.jsonl', '')} n{len(g)} "
                                     f"hit {100 * sum(ht for _, ht in g) / len(g):.0f}% "
                                     f"{statistics.fmean(rr) * 100:+.1f}/{statistics.median(rr) * 100:+.1f}")
                out.append("      per file: " + " | ".join(parts))
    return out


# ---------------------------------------------------------------- driver

def run(comb, holds, cost, files):
    stats_by_pool, wallets, buyers, trades = {}, {}, {}, defaultdict(list)
    n_swap = 0
    for m in comb.metas:
        pool = m["pool"]
        rec = comb.get(pool)
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        ser = Series(flow)
        st = pool_stats(ser, pool)
        if st:
            stats_by_pool[pool] = st
        legs = swap_legs(rec)
        if legs:
            n_swap += 1
            ws = wallet_stats(legs)
            if ws:
                wallets[pool] = ws
        bcv = [_cv([b - a for a, b in zip(v, v[1:])]) for v in buyer_slots(rec).values() if len(v) >= MIN_LEGS_WALLET]
        if bcv:
            buyers[pool] = bcv
        for rule, ns in pool_fires(ser, rec).items():
            for n in ns:
                for h in holds:
                    t = ser.trade(n, h, cost)
                    if t is not None:
                        trades[(rule, h)].append((pool, t[0], t[1], ser.hit(n, h)))
    return (render_detect(stats_by_pool, comb.file_of, files, wallets, buyers, n_swap)
            + [""] + render_trade(trades, holds, cost, comb.file_of, files))


# ---------------------------------------------------------------- --size: two other ways to use the wash legs
# (12-04, after the first run: clock buys hit 72-89% but the median sat at -1.0, so the predicted legs move price
# less than the 1% round trip.) (a) Trade only when the predicted leg is big: bucket each fire by the median |move|
# of the pool's last 4 up legs at the decision slot (causal) and show the realised next up leg. (b) Earn the wash
# volume as an LP instead of taking direction: deposit at a pool's first slot with >= min SOL, hold W slots, return
# = sqrt(price ratio) - 1 (constant-product LP value in SOL) + LP fee share - cost; a SOL-reserve trap in the hold
# (<= 50% of the SOL at entry, the rug guard) = -50% (the 11-10 real LP rug recovered -51%, the SOL half).

IMPACT_BUCKETS = ((0.0, 0.005, "<0.5%"), (0.005, 0.01, "0.5-1%"), (0.01, 0.02, "1-2%"), (0.02, 0.05, "2-5%"),
                  (0.05, float("inf"), "5%+"))
SIZE_RULES = ("ctrl sell", "alt4", "clock pair", "clock buys", "wallet clock")
LP_HOLDS = (75, 150, 300, 450)        # slots (~30 s, 1, 2, 3 min at ~2.5 slots/s)
SLOTS_PER_HOUR = 9000


def predicted_impact(ser, n, k=4):
    """Median |move| of the last k up legs at or before slot n (None if fewer than 2)."""
    j = bisect.bisect_right(ser.leg_slots, n) - 1
    ups = []
    while j >= 0 and len(ups) < k:
        if ser.legs[j][1] > 0:
            ups.append(ser.legs[j][2])
        j -= 1
    return statistics.median(ups) if len(ups) >= 2 else None


def next_up_leg(ser, n, h):
    """|move| of the first leg in (n, n+h] if it is an up leg, else None."""
    j = bisect.bisect_right(ser.leg_slots, n)
    if j < len(ser.legs) and ser.legs[j][0] <= n + h and ser.legs[j][1] > 0:
        return ser.legs[j][2]
    return None


def next_leg_sign(ser, n, h):
    """+1 / -1 for the first leg in (n, n+h], 0 if no leg comes in the hold (the live trigger counts 0 as a miss)."""
    j = bisect.bisect_right(ser.leg_slots, n)
    if j < len(ser.legs) and ser.legs[j][0] <= n + h:
        return ser.legs[j][1]
    return 0


def _legsplit(xs):
    k = [x.get("nxt") for x in xs if x.get("nxt") is not None]
    if not k:
        return ""
    return (f"next leg up {100 * sum(v > 0 for v in k) / len(k):.0f}% / down {100 * sum(v < 0 for v in k) / len(k):.0f}%"
            f" / none {100 * sum(v == 0 for v in k) / len(k):.0f}%")


def slot_volume(rec, flow):
    """{slot: SOL traded both sides}: per-swap sizes where the rec has them, else the merge's Helius `amt`
    (via slot_flow's buy_sol/sell_sol). None if the rec carries no sizes at all."""
    legs = swap_legs(rec)
    if legs:
        v = defaultdict(float)
        for slot, _p, _s, size in legs:
            v[slot] += size
        return dict(v)
    if rec.get("amt") is None:
        return None
    return {x["slot"]: x["buy_sol"] + x["sell_sol"] for x in flow["slots"] if x["buy_sol"] or x["sell_sol"]}


def lp_trade(ser, vol, w, cost, lp_fee):
    """LP deposit at the end of the first slot with SOL >= MIN_SOL_RES, withdrawn W slots later.
    Returns (ret, fee part, trapped, n0) or None (no eligible slot / no exit price)."""
    n0 = next((s for s, so in zip(ser.s, ser.sol) if so is not None and so >= fl.MIN_SOL_RES), None)
    if n0 is None:
        return None
    s0, p0 = ser.sol_at(n0), ser.price(n0)
    if ser.s[-1] < n0 + w:
        return None                                       # window too short to hold W slots
    fee, trapped = 0.0, False
    j = bisect.bisect_right(ser.s, n0)
    while j < len(ser.s) and ser.s[j] <= n0 + w:
        so = ser.sol[j]
        if so is not None and so <= (1.0 - fl.PULL_DROP_FRAC) * s0:
            trapped = True
            break
        v = vol.get(ser.s[j], 0.0)
        if v and so:
            fee += lp_fee * v / (2.0 * so)
        j += 1
    if ser.pull is not None and n0 < ser.pull <= n0 + w:
        trapped = True
    if trapped:
        return (-0.5, fee, True, n0)
    px = ser.price(n0 + w)
    if not px or not p0:
        return None
    return (math.sqrt(px / p0) - 1.0 + fee - cost, fee, False, n0)


def size_report(comb, holds, cost, files, lp_fee):
    fires_by = defaultdict(list)                          # (rule, h) -> [(pool, ret, leg, pred, realised)]
    lp = defaultdict(list)                                # w -> [(pool, ret, fee, trapped)]
    fee_rate, fee_sol_hr, n_vol, n_novol = [], [], 0, 0
    for m in comb.metas:
        pool = m["pool"]
        rec = comb.get(pool)
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        ser = Series(flow)
        fires = pool_fires(ser, rec)
        for rule in SIZE_RULES:
            for n in fires.get(rule, ()):
                pred = predicted_impact(ser, n)
                for h in holds:
                    t = ser.trade(n, h, cost)
                    if t is not None:
                        fires_by[(rule, h)].append((pool, t[0], t[1], pred, next_up_leg(ser, n, h)))
        vol = slot_volume(rec, flow)
        if vol is None:
            n_novol += 1
            continue
        n_vol += 1
        span = max(1, ser.s[-1] - ser.s[0])
        tot, fsum = 0.0, 0.0
        for slot, v in vol.items():
            so = ser.sol_at(slot)
            if so and so >= fl.MIN_SOL_RES:
                fsum += lp_fee * v / (2.0 * so)
                tot += v
        if tot:
            fee_rate.append(fsum / span * SLOTS_PER_HOUR)
            fee_sol_hr.append(lp_fee * tot / span * SLOTS_PER_HOUR)
        for w in LP_HOLDS:
            r = lp_trade(ser, vol, w, cost, lp_fee)
            if r is not None:
                lp[w].append((pool, r[0], r[1], r[2]))

    def q(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")

    out = ["SIZE (a)  TRADE ONLY BIG PREDICTED LEGS  (predicted = median |move| of the pool's last 4 up legs at N, "
           "causal; realised = the next leg if it is up and lands in the hold)"]
    for h in holds:
        out.append("")
        out.append(f"== hold {h} ==")
        for rule in SIZE_RULES:
            rows = fires_by.get((rule, h)) or []
            if not rows:
                continue
            real = [x[4] for x in rows if x[4] is not None]
            out.append(f"-- {rule}: n {len(rows)}; realised up leg in hold: {len(real)} "
                       f"(p50 {q(real, .5) * 100:.2f}%  p90 {q(real, .9) * 100:.2f}%  >=1%: "
                       f"{100 * sum(r >= 0.01 for r in real) / max(1, len(real)):.1f}%  >=2%: "
                       f"{100 * sum(r >= 0.02 for r in real) / max(1, len(real)):.1f}%) --")
            out.append("predicted      n pools  hit%   mean  median  win%   0.5%    1%    half A  B med   per file")
            for lo, hi, lab in IMPACT_BUCKETS:
                g = [x for x in rows if x[3] is not None and lo <= x[3] < hi]
                if not g:
                    out.append(f"{lab:10} {0:5d}")
                    continue
                rets = [x[1] for x in g]
                s5 = al.sized_frac([(p, None, r, lg) for p, r, lg, *_ in g], cost, 0.005)
                s10 = al.sized_frac([(p, None, r, lg) for p, r, lg, *_ in g], cost, 0.01)
                ha = [x[1] for x in g if al._half(x[0]) == 0]
                hb = [x[1] for x in g if al._half(x[0]) == 1]
                parts = []
                for f in files:
                    gf = [x[1] for x in g if comb.file_of.get(x[0]) == f]
                    if gf:
                        parts.append(f"{f.rsplit('/', 1)[-1].replace('.jsonl', '')} {len(gf)} "
                                     f"{statistics.median(gf) * 100:+.1f}")
                out.append(f"{lab:10} {len(g):5d} {len({x[0] for x in g}):5d} "
                           f"{100 * sum(x[4] is not None for x in g) / len(g):5.1f} "
                           f"{statistics.fmean(rets) * 100:+6.1f}  {statistics.median(rets) * 100:+6.1f} "
                           f"{100 * sum(r > 0 for r in rets) / len(rets):5.0f}  "
                           f"{(statistics.median(s5) * 100 if s5 else float('nan')):+6.1f} "
                           f"{(statistics.median(s10) * 100 if s10 else float('nan')):+6.1f}   "
                           f"{(statistics.median(ha) * 100 if ha else float('nan')):+6.1f} "
                           f"{(statistics.median(hb) * 100 if hb else float('nan')):+6.1f}   " + " | ".join(parts))
    out.append("")
    out.append(f"SIZE (b)  LP THE WASH VOLUME  (LP fee {lp_fee * 1e4:g} bps assumed, check the pool's global config; "
               f"deposit at the first slot with >= {fl.MIN_SOL_RES:g} SOL; cost {cost * 100:g}% round trip; "
               f"trap = -50%)")
    out.append(f"pools with sizes: {n_vol}  (no sizes: {n_novol}; pre-12-01 merges carry no amt)")
    if fee_rate:
        out.append(f"fee yield to LPs, % of LP value per hour of trading (pool's own window, extrapolated): "
                   f"p25 {q(fee_rate, .25) * 100:.2f}  p50 {q(fee_rate, .5) * 100:.2f}  p75 {q(fee_rate, .75) * 100:.2f}"
                   f"  p90 {q(fee_rate, .9) * 100:.2f}")
        out.append(f"fees paid to ALL LPs, SOL per pool-hour: p50 {q(fee_sol_hr, .5):.3f}  p90 {q(fee_sol_hr, .9):.3f}  "
                   f"(a pool's whole fee pot; we only get our share of the liquidity)")
    out.append("hold slots    n  trap%   mean  median  win%   fee p50  half A  B med   per file (n median)")
    for w in LP_HOLDS:
        rows = lp.get(w) or []
        if not rows:
            out.append(f"{w:6d}     {0:5d}")
            continue
        rets = [x[1] for x in rows]
        ha = [x[1] for x in rows if al._half(x[0]) == 0]
        hb = [x[1] for x in rows if al._half(x[0]) == 1]
        parts = []
        for f in files:
            gf = [x[1] for x in rows if comb.file_of.get(x[0]) == f]
            if gf:
                parts.append(f"{f.rsplit('/', 1)[-1].replace('.jsonl', '')} {len(gf)} {statistics.median(gf) * 100:+.1f}")
        out.append(f"{w:6d}     {len(rows):5d} {100 * sum(x[3] for x in rows) / len(rows):5.1f} "
                   f"{statistics.fmean(rets) * 100:+6.1f}  {statistics.median(rets) * 100:+6.1f} "
                   f"{100 * sum(r > 0 for r in rets) / len(rets):5.0f}   {q([x[2] for x in rows], .5) * 100:5.2f}%  "
                   f"{(statistics.median(ha) * 100 if ha else float('nan')):+6.1f} "
                   f"{(statistics.median(hb) * 100 if hb else float('nan')):+6.1f}   " + " | ".join(parts))
    return out


# ---------------------------------------------------------------- --drill: robustness of one rule x bucket
# (12-04: clock buys with a predicted leg of 5%+ showed +6.1% median at hold 3 on n 99 / 34 pools, 91 in one file.)

def _seed_half(pool, seed):
    import hashlib
    return hashlib.md5(f"{seed}:{pool}".encode()).digest()[0] & 1


SEG_GAP_S = 2 * 3600


def capture_segments(ts_list, gap=SEG_GAP_S):
    """Split pool first-sight times into capture segments at gaps > `gap`: [(start, end, n pools)]. The capture
    time is the sum of segment lengths, not the file's first-to-last span (captures A/B/C sit days apart)."""
    ts = sorted(t for t in ts_list if t)
    segs = []
    for t in ts:
        if segs and t - segs[-1][1] <= gap:
            segs[-1][1] = t
            segs[-1][2] += 1
        else:
            segs.append([t, t, 1])
    return [tuple(x) for x in segs]


def drill(comb, rule, lo, hi, holds, cost, files, bands=None, fixed_sol=0.0):
    """One rule, one or several predicted-leg bands [(lo, hi)] (collected once at the lowest edge)."""
    bands = bands or [(lo, hi)]
    lo, hi = min(b[0] for b in bands), max(b[1] for b in bands)
    rows = defaultdict(list)                              # h -> [dict]
    span = defaultdict(list)                              # file -> every pool's first-sight time
    meta_ts = {m["pool"]: m.get("create_ts") or 0.0 for m in comb.metas}
    for m in comb.metas:
        f = comb.file_of.get(m["pool"])
        ts = m.get("create_ts") or 0.0
        if ts:
            span[f].append(ts)
        rec = comb.get(m["pool"])
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        ser = Series(flow)
        fires = pool_fires(ser, rec)
        kk = int(rule.split()[-1]) if rule.startswith("clock buys ") and rule.split()[-1] in ("2", "3") else 4
        for n in fires.get(rule, ()):
            pred = predicted_impact(ser, n, kk)
            if pred is None or not lo <= pred < hi:
                continue
            gap = next((lab for *_x, lab in GAP_BUCKETS if n in fires.get(f"{rule} {lab}", ())), "?")
            for h in holds:
                t = ser.trade(n, h, cost)
                if t is not None:
                    rows[h].append({"pool": m["pool"], "n": n, "ret": t[0], "leg": t[1], "gap": gap, "pred": pred,
                                    "sol": ser.sol_at(n), "file": comb.file_of.get(m["pool"]),
                                    "ts": meta_ts.get(m["pool"], 0.0), "real": next_up_leg(ser, n, h),
                                    "nxt": next_leg_sign(ser, n, h)})

    def med(xs):
        return statistics.median(xs) * 100 if xs else float("nan")

    out = []
    for blo, bhi in bands:
        out += [""] if out else []
        out += _drill_band(rule, blo, bhi, {h: [x for x in rows.get(h, []) if blo <= x["pred"] < bhi] for h in holds},
                           span, holds, cost, files, med, fixed_sol)
    return out


def _drill_band(rule, lo, hi, rows, span, holds, cost, files, med, fixed_sol=0.0):
    out = [f"DRILL  rule '{rule}', predicted leg {_band_label(lo, hi)}  (entry front of N+1, {cost * 100:g}% cost)"]
    for h in holds:
        g = rows.get(h) or []
        out.append("")
        out.append(f"== hold {h}: n {len(g)}, pools {len({x['pool'] for x in g})} ==")
        if not g:
            continue
        rets = [x["ret"] for x in g]
        by_pool = defaultdict(list)
        for x in g:
            by_pool[x["pool"]].append(x["ret"])
        contrib = sorted(by_pool, key=lambda p: -sum(by_pool[p]))
        ex = lambda k: [x["ret"] for x in g if x["pool"] not in contrib[:k]]
        out.append(f"median {med(rets):+.1f}  mean {statistics.fmean(rets) * 100:+.1f}  win "
                   f"{100 * sum(r > 0 for r in rets) / len(rets):.0f}%  traps {sum(r <= -0.999 for r in rets)}  "
                   f"ex-top1 pool {med(ex(1)):+.1f}  ex-top3 {med(ex(3)):+.1f}  ex-top5 {med(ex(5)):+.1f}  "
                   f"pool-weighted median {statistics.median(statistics.median(v) for v in by_pool.values()) * 100:+.1f}"
                   f"  pools with a positive median {sum(statistics.median(v) > 0 for v in by_pool.values())}"
                   f"/{len(by_pool)}")
        for fr in (0.002, 0.005, 0.01, 0.02):
            sz = al.sized_frac([(x["pool"], None, x["ret"], x["leg"]) for x in g], cost, fr)
            out.append(f"  size {fr * 100:.1f}% of pool: median {med(sz):+.1f}  mean "
                       f"{(statistics.fmean(sz) * 100 if sz else float('nan')):+.1f}")
            if fixed_sol:
                fx = fixed_cost_rets(g, cost, fr, fixed_sol)
                out.append(f"    + {fixed_sol:g} SOL fixed per trade: median {med([r for r, _ in fx]):+.1f}  mean "
                           f"{(statistics.fmean([r for r, _ in fx]) * 100 if fx else float('nan')):+.1f}  "
                           f"SOL/trade mean {(statistics.fmean([q for _, q in fx]) if fx else float('nan')):+.4f}")
        out += by_week(g, cost, med, fixed_sol)
        out.append("  seed halves (median A / B): " + "  ".join(
            f"s{sd} {med([x['ret'] for x in g if _seed_half(x['pool'], sd) == 0]):+.1f}/"
            f"{med([x['ret'] for x in g if _seed_half(x['pool'], sd) == 1]):+.1f}" for sd in range(5)))
        parts = []
        for f in files:
            gf = [x for x in g if x["file"] == f]
            if not gf:
                continue
            segs = capture_segments(span.get(f, []))
            hours = sum(max(b - a, 360.0) for a, b, _ in segs) / 3600.0
            ts = sorted(x["ts"] for x in gf)
            t1, t2 = ts[len(ts) // 3], ts[2 * len(ts) // 3]
            thirds = [[x["ret"] for x in gf if x["ts"] < t1], [x["ret"] for x in gf if t1 <= x["ts"] < t2],
                      [x["ret"] for x in gf if x["ts"] >= t2]]
            npool = len(span.get(f, []))
            parts.append(f"  {f.rsplit('/', 1)[-1]}: n {len(gf)} pools {len({x['pool'] for x in gf})} median "
                         f"{med([x['ret'] for x in gf]):+.1f}; time thirds "
                         f"{' / '.join(f'{med(t):+.1f} (n{len(t)})' for t in thirds)}")
            parts.append(f"    capture time {hours:.1f} h in {len(segs)} segment(s) (pool first-sights split at gaps "
                         f"> {SEG_GAP_S / 3600:g} h) -> {len(gf) / max(hours, 1e-9) * 24:.1f} fires/day on the "
                         f"{npool} merged pools ({npool / max(hours, 1e-9):.1f} merged pools/h; "
                         f"{1000 * len(gf) / max(npool, 1):.1f} fires per 1000 merged pools)")
            for a, b, k in segs:
                fs = [x for x in gf if a <= x["ts"] <= b]
                parts.append(f"    {time.strftime('%m-%d %H:%M', time.gmtime(a))} -> "
                             f"{time.strftime('%m-%d %H:%M', time.gmtime(b))} UTC  {(b - a) / 3600:5.1f} h  pools {k:5d}"
                             f"  fires {len(fs):4d} in {len({x['pool'] for x in fs})} pools  median "
                             f"{med([x['ret'] for x in fs]):+.1f}")
        out += parts
        out.append("  by predicted gap: " + "  ".join(
            f"{lab} n{len(v)} {med(v):+.1f}" for lab in [b[2] for b in GAP_BUCKETS] + ["?"]
            for v in [[x["ret"] for x in g if x["gap"] == lab]] if v))
        sols = sorted(x["sol"] for x in g if x["sol"])
        if sols:
            out.append(f"  pool SOL at N: p10 {sols[len(sols) // 10]:.0f}  p50 {sols[len(sols) // 2]:.0f}  "
                       f"p90 {sols[9 * len(sols) // 10]:.0f}")
        real = [x["real"] for x in g if x["real"] is not None]
        out.append(f"  realised next up leg: {len(real)} of {len(g)}, p50 {med(real):.1f}%  ({_legsplit(g)})")
        out.append("  top pools by summed return (pool, file, n, median, SOL at N):")
        for p in contrib[:10]:
            xs = [x for x in g if x["pool"] == p]
            out.append(f"    {p[:10]}  {xs[0]['file'].rsplit('/', 1)[-1]:22} n {len(xs):3d}  "
                       f"{med([x['ret'] for x in xs]):+6.1f}  {xs[0]['sol'] or 0:6.0f}")
        per = sorted(len(v) for v in by_pool.values())
        out.append(f"  fires per pool: median {per[len(per) // 2]}  max {per[-1]}")
    return out


def fixed_cost_rets(g, cost, fr, fixed_sol):
    """[(return, SOL P&L)] at fr of the pool's SOL at N, after the 1% cost, impact both legs and a fixed SOL cost per
    trade (the live dip runner lost ~0.15 SOL a trade beyond mid). Traps lose the stake plus the fixed cost."""
    out = []
    for x in g:
        sol = x["sol"]
        if not sol:
            continue
        stake = fr * sol
        if x["ret"] <= -0.999:
            r = -1.0
        elif x["leg"] is not None:
            r = al.sized_frac([(x["pool"], None, x["ret"], x["leg"])], cost, fr)[0]
        else:
            continue
        q = stake * r - fixed_sol
        out.append((q / stake, q))
    return out


def by_week(g, cost, med, fixed_sol=0.0):
    """One row per UTC week of pool creation (Monday start): is the edge stable over time?"""
    wk = defaultdict(list)
    for x in g:
        if x["ts"]:
            wk[int((x["ts"] - 4 * 86400) // (7 * 86400))].append(x)
    if len(wk) < 2:
        return []
    out = ["  by week of pool creation (n, pools, median, mean, traps, 1% of pool median" +
           (f", 1% + {fixed_sol:g} SOL fixed mean SOL/trade" if fixed_sol else "") + "):"]
    for w in sorted(wk):
        xs = wk[w]
        rs = [x["ret"] for x in xs]
        sz = al.sized_frac([(x["pool"], None, x["ret"], x["leg"]) for x in xs], cost, 0.01)
        row = (f"    {time.strftime('%Y-%m-%d', time.gmtime(4 * 86400 + w * 7 * 86400))}  n {len(xs):4d}  pools "
               f"{len({x['pool'] for x in xs}):3d}  median {med(rs):+6.1f}  mean {statistics.fmean(rs) * 100:+6.1f}  "
               f"traps {sum(r <= -0.999 for r in rs):2d}  1%: {med(sz):+6.1f}  {_legsplit(xs)}")
        if fixed_sol:
            fx = fixed_cost_rets(xs, cost, 0.01, fixed_sol)
            row += f"  {(statistics.fmean([q for _, q in fx]) if fx else float('nan')):+.4f}"
        out.append(row)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tradingbot.wash_rhythm", description=__doc__.split("\n")[0])
    ap.add_argument("--flows", nargs="+", required=True, help="flows files (first file wins on a shared pool)")
    ap.add_argument("--holds", default="2,3", help="hold slots (Jerome's max is 3)")
    ap.add_argument("--min-sol-res", type=float, default=20.0)
    ap.add_argument("--cost-pct", type=float, default=fl.DEFAULT_COST_PCT)
    ap.add_argument("--no-pull-guard", action="store_true")
    ap.add_argument("--size", action="store_true",
                    help="size the alternatives: big-predicted-leg buckets and LP fee capture vs IL/rugs")
    ap.add_argument("--lp-fee-bps", type=float, default=20.0, help="LP share of the swap fee (assumed 20 bps)")
    ap.add_argument("--drill", metavar="RULE", help="robustness drill-down of one rule, e.g. 'clock buys'")
    ap.add_argument("--drill-band", default="0.05,inf", help="predicted-leg band lo,hi for --drill")
    ap.add_argument("--drill-bands", help="several bands, e.g. 0.02-0.03,0.03-0.04,0.04-0.05,0.05-inf,0.03-inf,0.04-inf")
    ap.add_argument("--fixed-sol", type=float, default=0.0,
                    help="--drill: also subtract this SOL per trade (live dip trades lost ~0.15 SOL each)")
    a = ap.parse_args(argv)
    holds = al._holds(a.holds)
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = (not a.no_pull_guard), True, a.min_sol_res
        comb = al.Combined(a.flows)
        files = [p for p, _, _ in comb.per_file]
        head = [f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file]
        head.append(f"pools {len(comb.metas)}  guard {'ON' if fl.PULL_GUARD else 'OFF'} (min SOL {fl.MIN_SOL_RES:g})"
                    f"  |  mid-to-mid on untouched pools: hypothesis only")
        if a.drill:
            lo, hi = (float(x) for x in a.drill_band.split(","))
            bands = [tuple(float(x) for x in b.split("-")) for b in a.drill_bands.split(",")] if a.drill_bands \
                else None
            body = drill(comb, a.drill, lo, hi, holds, a.cost_pct / 100.0, files, bands, a.fixed_sol)
        else:
            body = size_report(comb, holds, a.cost_pct / 100.0, files, a.lp_fee_bps / 1e4) if a.size \
                else run(comb, holds, a.cost_pct / 100.0, files)
        text = "\n".join(head + [""] + body)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    print(text, flush=True)
    return text


if __name__ == "__main__":
    main()
