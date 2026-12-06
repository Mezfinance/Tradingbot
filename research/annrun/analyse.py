"""Step 3 of the announcement -> listing run-up study: returns, splits and the 'never below' check.

  python analyse.py /tmp/ann/events.jsonl [--sizes 1000,10000,50000] [--fee 0.1] [--spread 0.05] [--k 0.1]

Reads prices.py output (status 'ok' rows). Prices are the reference (pre-existing) venue's, in USD(T).
  p0      = price at the notice: last 1 s close before it when the ref has 1 s data, else the close of the
            minute before the notice minute (what Jerome calls 'the announcement price').
  entry L = price L seconds after the notice. 1 s data: close of the 1 s candle at notice+L. 1 m data: close of
            the minute that contains notice+L (so a 1 m entry is up to 59 s later than L; marked '~').
  exit    = close of the ref minute just before the listing minute ('at listing'), and +1 / +5 / +15 / +60 min after.
Net return = exit / entry - 1 - 2 x (fee + half-spread) - impact on both legs, impact per side =
k x sqrt(size / quote volume in the 5 minutes after the entry or before the exit) (a square-root rule; no
historical order books exist). A side where size > 20% of that 5-minute volume is counted as unfillable.
Splits: venue, market (spot / perp / krw), ref kind (cex / dex-only), lead time, half-year.
stdlib only.
"""
import argparse, json, math, random, sys, time, collections

M = 60
LAGS = [0, 5, 15, 30, 60, 120, 300]
EXITS = [("at listing", 0), ("listing +1m", 1), ("listing +5m", 5), ("listing +15m", 15), ("listing +60m", 60)]
LEAD_BUCKETS = [(0, 1, "<1h"), (1, 6, "1-6h"), (6, 24, "6-24h"), (24, 72, "1-3d"), (72, 1e9, ">3d")]
random.seed(0)


def close_at(rows, t, step):
    """Close of the candle that contains t (rows ascending [t_open, o, h, l, c, qv])."""
    best = None
    for r in rows:
        if r[0] <= t < r[0] + step:
            return r[4]
        if r[0] + step <= t:
            best = r[4]   # last fully closed candle before t, used when the candle at t is missing (no trades)
    return best


def last_close_before(rows, t, step):
    best = None
    for r in rows:
        if r[0] + step <= t:
            best = r[4]
    return best


def vol_between(rows, a, b):
    return sum(r[5] for r in rows if a <= r[0] < b)


class Ev:
    def __init__(self, e):
        self.e = e
        self.a0, self.l0 = e["ann_ts"], e["list_ts"]
        self.m1 = sorted({r[0]: r for r in (e.get("m1_ann") or []) + (e.get("m1_list") or [])}.values())
        self.s1 = e.get("s1_ann") or []
        self.has_s1 = len(self.s1) > 30
        self.lead_h = (self.l0 - self.a0) / 3600

    def p0(self):
        if self.has_s1:
            p = last_close_before(self.s1, self.a0, 1)
            if p:
                return p
        return last_close_before(self.m1, (self.a0 // M) * M, M)

    def entry(self, lag):
        t = self.a0 + lag
        if t >= self.l0:
            return None, None
        if lag == 0:
            return self.p0(), "1s" if self.has_s1 else "1m"
        if self.has_s1 and lag <= 600:
            p = close_at(self.s1, t, 1)
            if p:
                return p, "1s"
        if lag < M:
            return None, None
        return close_at(self.m1, t, M), "1m"

    def exit(self, mins_after):
        if mins_after == 0:
            return last_close_before(self.m1, (self.l0 // M) * M, M)
        return close_at(self.m1, self.l0 + mins_after * M - 1, M)

    def peak(self):
        hi = [r[2] for r in self.m1 if self.a0 <= r[0] < self.l0]
        hi += [r[2] for r in (self.e.get("h1") or []) if self.a0 <= r[0] and r[0] + 3600 <= self.l0]
        return max(hi) if hi else None

    def vol5_after(self, t):
        return vol_between(self.m1, (t // M) * M, (t // M) * M + 5 * M)

    def vol5_before(self, t):
        return vol_between(self.m1, (t // M) * M - 5 * M, (t // M) * M)


def stats(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return "n=  0"
    xs.sort()
    n = len(xs)
    mean = sum(xs) / n
    med = xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2
    boots = sorted(sum(random.choice(xs) for _ in range(n)) / n for _ in range(1000))
    win = sum(x > 0 for x in xs) / n
    return (f"n={n:4} mean {mean*100:+6.2f}% CI[{boots[50]*100:+.1f},{boots[949]*100:+.1f}] med {med*100:+6.2f}% "
            f"win {win*100:3.0f}% worst {xs[0]*100:+6.1f}% best {xs[-1]*100:+6.1f}%")


def lead_bucket(h):
    for a, b, name in LEAD_BUCKETS:
        if a <= h < b:
            return name
    return "?"


def half(ts):
    t = time.gmtime(ts)
    return f"{t.tm_year}H{1 if t.tm_mon <= 6 else 2}"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("events")
    ap.add_argument("--sizes", default="1000,10000,50000")
    ap.add_argument("--fee", type=float, default=0.1, help="taker fee %% per side")
    ap.add_argument("--spread", type=float, default=0.05, help="half-spread %% per side")
    ap.add_argument("--k", type=float, default=0.1, help="impact = k * sqrt(size / 5-min volume) per side")
    ap.add_argument("--max-part", type=float, default=0.2)
    a = ap.parse_args(argv)
    rows = [json.loads(l) for l in open(a.events) if l.strip()]
    st = collections.Counter(r["status"].split(":")[0] for r in rows)
    print("status:", dict(st))
    by = collections.Counter((r["venue"], r["market"], r["status"].split(":")[0]) for r in rows)
    for k in sorted(by):
        print(f"  {k[0]:8} {k[1]:5} {k[2]:22} {by[k]}")
    evs = [Ev(r) for r in rows if r["status"] == "ok"]
    evs = [v for v in evs if v.p0() and v.exit(0)]
    print(f"\nusable events (ref price at notice and at listing): {len(evs)}")
    print("ref kind:", dict(collections.Counter(v.e["ref"]["kind"] for v in evs)),
          " with 1 s data:", sum(v.has_s1 for v in evs))
    leads = sorted(v.lead_h for v in evs)
    if leads:
        print(f"lead notice -> listing hours: p10 {leads[len(leads)//10]:.1f} med {leads[len(leads)//2]:.1f} "
              f"p90 {leads[len(leads)*9//10]:.1f}")
    cost_fixed = 2 * (a.fee + a.spread) / 100

    # ---- 1. the 'never below' claim
    print("\n== 1. Listing price vs announcement price (p0 = ref price just before the notice)")
    below_ref = [v for v in evs if v.exit(0) < v.p0()]
    print(f"ref price at listing below p0: {len(below_ref)} of {len(evs)} ({len(below_ref)/max(1,len(evs))*100:.0f}%)")
    nv = [v for v in evs if v.e.get("list_open_usd")]
    below_new = [v for v in nv if v.e["list_open_usd"] < v.p0()]
    print(f"new market's opening print below p0: {len(below_new)} of {len(nv)} ({len(below_new)/max(1,len(nv))*100:.0f}%)")
    print("gross p0 -> at listing (ref):", stats([v.exit(0) / v.p0() - 1 for v in evs]))
    pk = [v.peak() / v.p0() - 1 for v in evs if v.peak()]
    print("peak between notice and listing vs p0:", stats(pk))

    # ---- 2. how fast the move happens
    print("\n== 2. Share of the notice->listing move already in the price L seconds after the notice")
    print("   (events whose ref price rose from p0 to listing; 1 s rows only below 60 s)")
    up = [v for v in evs if v.exit(0) > v.p0()]
    for lag in LAGS[1:]:
        fr = []
        for v in up:
            p, res = v.entry(lag)
            if p:
                fr.append((p - v.p0()) / (v.exit(0) - v.p0()))
        fr.sort()
        if fr:
            print(f"  +{lag:3}s  n={len(fr):4}  median share {fr[len(fr)//2]*100:5.0f}%  "
                  f"share >= 50%: {sum(f >= 0.5 for f in fr)/len(fr)*100:3.0f}%")

    # ---- 3. trade table by reaction lag (gross and net of fixed costs), exit at listing
    print("\n== 3. Buy at notice + L, sell at listing (ref venue). Net of fee+spread only (sizes in section 4)")
    for lag in LAGS:
        g = []
        for v in evs:
            p, res = v.entry(lag)
            if p:
                g.append(v.exit(0) / p - 1)
        print(f"  L={lag:3}s gross {stats(g)}")
        print(f"         net   {stats([x - cost_fixed for x in g])}")

    s1 = [v for v in evs if v.has_s1]
    print(f"\n   Same table on the 1 s events only (like-for-like across lags; L=0 is the theoretical p0 fill), n={len(s1)}")
    for lag in LAGS:
        g = [v.exit(0) / p - 1 - cost_fixed for v in s1 for p in [v.entry(lag)[0]] if p]
        print(f"  L={lag:3}s net   {stats(g)}")

    print("\n   Exit choice (entry L=60 s, net of fee+spread)")
    for name, mins in EXITS:
        g = []
        for v in evs:
            p, _ = v.entry(60)
            x = v.exit(mins)
            if p and x:
                g.append(x / p - 1 - cost_fixed)
        print(f"  {name:13} {stats(g)}")

    # ---- 4. size
    print("\n== 4. Size (entry L=60 s, exit at listing): impact from 5-minute ref volume, unfillable sides dropped")
    for size in [float(x) for x in a.sizes.split(",")]:
        g, skip = [], 0
        for v in evs:
            p, _ = v.entry(60)
            if not p:
                continue
            va, vb = v.vol5_after(v.a0 + 60), v.vol5_before(v.l0)
            if va <= 0 or vb <= 0 or size > a.max_part * va or size > a.max_part * vb:
                skip += 1
                continue
            imp = a.k * (math.sqrt(size / va) + math.sqrt(size / vb))
            g.append(v.exit(0) / p - 1 - cost_fixed - imp)
        print(f"  ${size:>9,.0f}  {stats(g)}  unfillable {skip}")

    # ---- 5. splits (entry L=60 s, exit at listing, net of fee+spread)
    def r60(v):
        p, _ = v.entry(60)
        return (v.exit(0) / p - 1 - cost_fixed) if p else None

    for title, key in (("venue", lambda v: v.e["venue"]), ("venue x market", lambda v: f"{v.e['venue']}:{v.e['market']}"),
                       ("prior trading", lambda v: v.e["ref"]["kind"]), ("lead time", lambda v: lead_bucket(v.lead_h)),
                       ("half-year", lambda v: half(v.a0))):
        print(f"\n== 5. Split by {title} (entry L=60 s, exit at listing, net of fee+spread)")
        grp = collections.defaultdict(list)
        for v in evs:
            grp[key(v)].append(r60(v))
        for k in sorted(grp):
            print(f"  {k:16} {stats(grp[k])}")

    # ---- 6. examples
    print("\n== 6. Ten biggest and ten worst (L=60 s, at listing, net of fee+spread)")
    ex = sorted(((r60(v), v) for v in evs if r60(v) is not None), key=lambda t: t[0])
    for r, v in ex[:10] + ex[-10:]:
        print(f"  {r*100:+7.1f}%  {v.e['venue']}:{v.e['market']}:{v.e['sym']:10} notice {time.strftime('%Y-%m-%d %H:%M', time.gmtime(v.a0))}"
              f"  lead {v.lead_h:6.1f}h  ref {v.e['ref']['name']}")


if __name__ == "__main__":
    sys.exit(main())
