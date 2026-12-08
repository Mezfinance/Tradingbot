"""CEX wash-bot study, step 2: find rhythmic prints in the tapes from tapes.py and measure how predictable they are.

    python rhythm.py /tmp/cw/tapes.jsonl.gz [--lat 0.2] [--holds 1,5,30] [--top 40] [--json rows.jsonl]

Per symbol the tape is cut into EVENTS: consecutive trades with the same ms timestamp and taker side are one taker
order walking the book (qty summed, first/last price kept).

Descriptive rhythm stats (no trading): events/h, $/h, gap CV, best period share (largest share of gaps within
+-5% / 0.1 s of one value), modal size share (events with exactly the most common size), alternation rate vs the
2p(1-p) a random side sequence gives, and wash pairs (a buy and a sell of the same size, +-0.5%, within 3 s:
both sides from one operator).

CLOCK RULE (the CEX twin of the on-chain 4-leg clock buys): at a taker event, the last K events on that side
(K = 3 or 4) are evenly spaced (every gap within +-max(10% of the mean, 0.15 s) of the mean gap), mean gap >= 0.5 s.
Prediction: the next same-side event lands at t + mean gap (same tolerance). 'size' variant: the series is one
(side, size to 3 significant digits) group, so a fixed-size bot is followed even when other takers print on the same
side in between (the CEX stand-in for a wallet id); the next print predicted is the next one of that size. A fire is only tradeable if we can act before the window opens: t + lat < t_pred - tol.
  hit%      next same-side event inside the window
  base%     chance level: share of ALL gaps in that series that fall inside the fire's window (a fixed-period bot
            scores high on both; hit% well above base% means the clock condition itself carries information)
  move      mid-to-mid bps in the fire's direction, from t + lat (our entry) to the predicted print + hold
            (mid = average of the last buy and last sell print within 300 s, else the last print)
  net       move - spread - 2 x taker fee (spread = the scan-time ticker's bid/ask if known, else the tape's
            median buy/sell price gap within 2 s); every fire counts, hit or miss
  $/day     fires/day x mean net x size, size = the median predicted-leg notional (we trade about one bot print)
Halves: fires split at the middle of the tape's time span; both halves must be positive to count in the total.
This is a SCREEN from one snapshot per symbol (tapes are minutes to hours long). It picks symbols for the
websocket capture + book-depth backtest (step 3); it is not a backtest.
"""
from __future__ import annotations

import argparse
import bisect
import gzip
import json
import random
import statistics as st
from collections import Counter, defaultdict

REL_TOL, ABS_TOL, MIN_GAP = 0.10, 0.15, 0.5


def events(rec):
    t, sd, p, q = rec["t"], rec["side"], rec["p"], rec["q"]
    ev = []
    for i in range(len(t)):
        if ev and ev[-1][0] == t[i] and ev[-1][1] == sd[i]:
            e = ev[-1]
            e[3] = p[i]; e[4] += q[i]; e[5] += q[i] * p[i]
        else:
            ev.append([t[i], sd[i], p[i], p[i], q[i], q[i] * p[i]])
    return ev   # [ts_ms, side, first_p, last_p, qty, quote]


def best_period(gaps):
    if len(gaps) < 5: return None, 0.0
    g = sorted(gaps)
    best, share = None, 0.0
    for x in g[:: max(1, len(g) // 200)]:
        lo, hi = x * (1 - 0.05) - 0.1, x * (1 + 0.05) + 0.1
        c = bisect.bisect_right(g, hi) - bisect.bisect_left(g, lo)
        if c / len(g) > share:
            best, share = x, c / len(g)
    return best, share


def wash_pairs(ev, win=3000, rel=0.005):
    n = 0
    j0 = 0
    for i, e in enumerate(ev):
        while ev[j0][0] < e[0] - win: j0 += 1
        for j in range(j0, len(ev)):
            o = ev[j]
            if o[0] > e[0] + win: break
            if j != i and o[1] != e[1] and e[4] > 0 and abs(o[4] - e[4]) <= rel * e[4]:
                n += 1; break
    return n / len(ev) if ev else 0.0


class Mid:
    """mid at time t from the tape: avg of last buy & last sell print within 300 s, else last print."""

    def __init__(self, ev):
        self.ts = [e[0] for e in ev]
        self.lb, self.ls, self.lp = [], [], []
        b = s = None
        for e in ev:
            if e[1] > 0: b = (e[0], e[3])
            else: s = (e[0], e[3])
            self.lb.append(b); self.ls.append(s); self.lp.append(e[3])

    def at(self, t):
        i = bisect.bisect_right(self.ts, t) - 1
        if i < 0: return None
        b, s = self.lb[i], self.ls[i]
        if b and s and t - b[0] <= 300_000 and t - s[0] <= 300_000:
            return (b[1] + s[1]) / 2
        return self.lp[i]


def tape_spread(ev):
    out = []
    for a, b in zip(ev, ev[1:]):
        if a[1] != b[1] and b[0] - a[0] <= 2000 and a[3] > 0 and b[3] > 0:
            hi, lo = (a[3], b[3]) if a[1] > 0 else (b[3], a[3])
            out.append(max(0.0, (hi - lo) / ((hi + lo) / 2)) * 1e4)
    return st.median(out) if out else None


def clock_fires(times, sizes, k, size_match, lat_ms):
    """times: same-side event times (ms), sorted. Returns [(i_fire, t_fire, t_pred, tol, hit, t_next)]."""
    out = []
    for i in range(k - 1, len(times) - 1):
        g = [(times[j] - times[j - 1]) / 1000 for j in range(i - k + 2, i + 1)]
        m = sum(g) / len(g)
        if m < MIN_GAP: continue
        tol = max(REL_TOL * m, ABS_TOL)
        if any(abs(x - m) > tol for x in g): continue
        if size_match:
            ss = sizes[i - k + 1: i + 1]
            if min(ss) <= 0 or (max(ss) - min(ss)) > 0.02 * max(ss): continue
        t = times[i]
        tp = t + m * 1000
        if t + lat_ms >= tp - tol * 1000: continue
        tn = times[i + 1]
        out.append((i, t, tp, tol, abs(tn - tp) <= tol * 1000, tn))
    return out


RULES = [("clock4", 4, False), ("clock3", 3, False), ("clock4 size", 4, True), ("clock3 size", 3, True)]


def size_key(q):
    """3 significant digits: a bot's fixed size (or fixed notional at a near-constant price) lands in one key."""
    if q <= 0: return 0.0
    return float(f"{q:.3g}")


def series(ev, by_size):
    """Same-side event series. by_size: one series per (side, size key) with >= 5 events: the fixed-size bot
    forms its own series even when other takers on the same side print in between (our stand-in for a wallet)."""
    for side in (1, -1):
        se = [e for e in ev if e[1] == side]
        if not by_size:
            yield side, se; continue
        g = defaultdict(list)
        for e in se: g[size_key(e[4])].append(e)
        for k, lst in g.items():
            if len(lst) >= 5 and k > 0: yield side, lst


def analyse(rec, holds, lat, rng):
    if rec.get("t") and 1e9 <= rec["t"][0] < 1e11:   # second-resolution stamps (gate_perp before the 12-07 fix): no timing
        return None
    ev = events(rec)
    if len(ev) < 30: return None
    span_s = (ev[-1][0] - ev[0][0]) / 1000
    if span_s <= 0: return None
    u = rec.get("usd") or 1.0
    gaps = [(b[0] - a[0]) / 1000 for a, b in zip(ev, ev[1:])]
    mg = st.mean(gaps)
    per, pshare = best_period(gaps)
    sizes = [round(e[4], 8) for e in ev]
    mc = Counter(sizes).most_common(1)[0]
    buys = sum(1 for e in ev if e[1] > 0)
    pb = buys / len(ev)
    alt = sum(1 for a, b in zip(ev, ev[1:]) if a[1] != b[1]) / (len(ev) - 1)
    bid, ask = rec.get("bid"), rec.get("ask")
    spr = ((ask - bid) / ((ask + bid) / 2) * 1e4) if bid and ask and ask > bid else tape_spread(ev)
    row = {"v": rec["v"], "s": rec["s"], "n_ev": len(ev), "span_h": span_s / 3600, "ev_h": len(ev) / span_s * 3600,
           "usd_h": sum(e[5] for e in ev) * u / span_s * 3600, "qv_usd": rec.get("qv_usd"), "gap_cv": (st.pstdev(gaps) / mg) if mg > 0 else None,
           "period_s": per, "period_share": pshare, "size_share": mc[1] / len(ev), "size_top": mc[0], "buy_share": pb,
           "alt": alt, "alt_rand": 2 * pb * (1 - pb), "wash_pairs": wash_pairs(ev), "spread_bps": spr, "fee": rec.get("fee", 0.001),
           "t0": ev[0][0], "t1": ev[-1][0], "rules": {}}
    mid = Mid(ev)
    tmid = (ev[0][0] + ev[-1][0]) / 2
    t_end = ev[-1][0]
    cost = (spr or 0) + 2 * row["fee"] * 1e4
    for rname, k, sm in RULES:
        fires = []
        sf = sh = 0.0
        for side, se in series(ev, sm):
            tt = [e[0] for e in se]
            ss = [e[4] for e in se]
            sg = sorted((b - a) / 1000 for a, b in zip(tt, tt[1:]))
            for (i, t, tp, tol, hit, tn) in clock_fires(tt, ss, k, sm, lat * 1000):
                m = (tp - t) / 1000
                sh += (bisect.bisect_right(sg, m + tol) - bisect.bisect_left(sg, m - tol)) / len(sg)
                sf += 1
                m0 = mid.at(t + lat * 1000)
                if not m0: continue
                tb = tn if hit else tp
                if tb + max(holds) * 1000 > t_end: continue   # exit would fall past the tape
                mv = {}
                for h in holds:
                    m1 = mid.at(tb + h * 1000)
                    mv[h] = side * (m1 / m0 - 1) * 1e4 if m1 else 0.0
                leg = st.median(se[j][5] for j in range(i - k + 1, i + 1)) * u
                fires.append({"side": side, "t": t, "hit": hit, "mv": mv, "leg_usd": leg, "h2": t >= tmid})
        if not fires:
            row["rules"][rname] = {"n": 0, "base_n": sf}
            continue
        r = {"n": len(fires), "per_day": len(fires) / span_s * 86400, "hit": sum(x["hit"] for x in fires) / len(fires),
             "base_n": sf, "base_hit": (sh / sf) if sf else None, "leg_usd": st.median(x["leg_usd"] for x in fires),
             "buy_frac": sum(1 for x in fires if x["side"] > 0) / len(fires), "mv": {}, "net": {}, "net_h": {}}
        for h in holds:
            mvs = [x["mv"][h] for x in fires]
            r["mv"][h] = (st.mean(mvs), st.median(mvs))
            nets = [m - cost for m in mvs]
            r["net"][h] = (st.mean(nets), st.median(nets))
            h1 = [x["mv"][h] - cost for x in fires if not x["h2"]]
            h2 = [x["mv"][h] - cost for x in fires if x["h2"]]
            r["net_h"][h] = (st.mean(h1) if h1 else None, len(h1), st.mean(h2) if h2 else None, len(h2))
        row["rules"][rname] = r
    return row


def fmt(x, nd=1):
    return "-" if x is None else f"{x:.{nd}f}"


def report(rows, holds, top):
    by = defaultdict(list)
    for r in rows: by[r["v"]].append(r)
    print("\n== UNIVERSE (symbols with >= 30 taker events in their tape)")
    print(f"{'market':14s} {'syms':>5s} {'med ev/h':>9s} {'med span h':>10s} {'med $/h':>10s} {'per>=50%':>8s} {'size>=50%':>9s} {'wash>=30%':>9s}")
    for v, rs in sorted(by.items()):
        print(f"{v:14s} {len(rs):5d} {st.median(r['ev_h'] for r in rs):9.0f} {st.median(r['span_h'] for r in rs):10.2f} "
              f"{st.median(r['usd_h'] for r in rs):10.0f} {sum(r['period_share'] >= 0.5 for r in rs):8d} "
              f"{sum(r['size_share'] >= 0.5 for r in rs):9d} {sum(r['wash_pairs'] >= 0.3 for r in rs):9d}")

    for rname, _, _ in RULES:
        print(f"\n== RULE {rname}: pooled over every fire (no symbol selection); net = mid move - spread - 2 taker fees")
        print(f"{'market':14s} {'syms':>5s} {'fires':>6s} {'hit%':>5s} {'base%':>5s} " + " ".join(f"{'mv'+str(h)+'s med':>9s} {'net'+str(h)+'s mean':>10s}" for h in holds))
        for v, rs in sorted(by.items()):
            fs = [r["rules"][rname] for r in rs if r["rules"][rname]["n"]]
            if not fs:
                print(f"{v:14s} {0:5d}"); continue
            n = sum(x["n"] for x in fs)
            hit = sum(x["hit"] * x["n"] for x in fs) / n
            sn = sum(r["rules"][rname]["base_n"] for r in rs if r["rules"][rname]["n"] and r["rules"][rname].get("base_hit") is not None)
            shs = [x for x in fs if x.get("base_hit") is not None]
            sh = (sum(x["base_hit"] * x["base_n"] for x in shs) / sn) if sn else None
            cols = []
            for h in holds:
                mvm = st.median(x["mv"][h][1] for x in fs)
                nm = sum(x["net"][h][0] * x["n"] for x in fs) / n
                cols.append(f"{mvm:9.1f} {nm:10.1f}")
            print(f"{v:14s} {len(fs):5d} {n:6d} {hit*100:5.0f} {fmt(sh*100 if sh is not None else None,0):>5s} " + " ".join(cols))

    hb = holds[min(1, len(holds) - 1)]
    cand = []
    for r in rows:
        for rname, _, _ in RULES:
            x = r["rules"][rname]
            if x["n"] >= 10:
                cand.append((r, rname, x, x["per_day"] * x["net"][hb][0] / 1e4 * x["leg_usd"]))
    hdr = (f"{'market':13s} {'symbol':16s} {'rule':11s} {'fires/d':>7s} {'hit%':>4s} {'base':>4s} {'per s':>6s} {'size%':>5s} {'alt':>4s} {'wash':>4s} "
           f"{'spr':>5s} {'leg$':>7s} " + " ".join(f"{'mv'+str(h):>6s}" for h in holds) + " " + " ".join(f"{'net'+str(h):>7s}" for h in holds)
           + f" {'h1/h2 net'+str(hb):>13s} {'$/day':>7s}")
    for title, key in (("MOST PREDICTABLE (hit%, >= 10 fires, best rule per symbol)", lambda c: (-c[2]["hit"], -c[2]["n"])),
                       (f"BEST NET (mean net bps at hold {hb}s, >= 10 fires, best rule per symbol)", lambda c: -c[2]["net"][hb][0])):
        print(f"\n== TOP {top} {title}; mv = mean mid move bps, net = mv - spread - 2 fees")
        print(hdr)
        seen, shown = set(), 0
        for r, rname, x, usd_day in sorted(cand, key=key):
            if (r["v"], r["s"]) in seen: continue
            seen.add((r["v"], r["s"]))
            nh = x["net_h"][hb]
            print(f"{r['v']:13s} {r['s'][:16]:16s} {rname:11s} {x['per_day']:7.0f} {x['hit']*100:4.0f} {fmt((x['base_hit'] or 0)*100,0):>4s} "
                  f"{fmt(r['period_s'],1):>6s} {r['size_share']*100:5.0f} {r['alt']:4.2f} {r['wash_pairs']:4.2f} {fmt(r['spread_bps'],0):>5s} {x['leg_usd']:7.0f} "
                  + " ".join(f"{x['mv'][h][0]:6.1f}" for h in holds) + " " + " ".join(f"{x['net'][h][0]:7.1f}" for h in holds)
                  + f" {fmt(nh[0],0):>6s}/{fmt(nh[2],0):<6s} {usd_day:7.1f}")
            shown += 1
            if shown >= top: break

    print(f"\n== $/DAY SCREEN (hold {hb}s, size = median bot leg): symbols whose rule is net positive in BOTH tape halves")
    tot = defaultdict(float); cnt = defaultdict(int)
    for r in rows:
        bestv = 0.0
        for rname, _, _ in RULES:
            x = r["rules"][rname]
            if x["n"] < 5: continue
            h1, n1, h2, n2 = x["net_h"][hb]
            if h1 is None or h2 is None or h1 <= 0 or h2 <= 0: continue
            bestv = max(bestv, x["per_day"] * x["net"][hb][0] / 1e4 * x["leg_usd"])
        if bestv > 0:
            tot[r["v"]] += bestv; cnt[r["v"]] += 1
    for v in sorted(tot, key=lambda k: -tot[k]):
        print(f"  {v:14s} {cnt[v]:4d} symbols  ${tot[v]:9.0f}/day")
    print(f"  ALL            {sum(cnt.values()):4d} symbols  ${sum(tot.values()):9.0f}/day   (in-sample pick, upper bound; one snapshot per symbol)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tapes", nargs="+", help="one or more tape files; a later file's record replaces an earlier one for the same market+symbol")
    ap.add_argument("--lat", type=float, default=0.2, help="seconds from the fire print to our order")
    ap.add_argument("--holds", default="1,5,30")
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--json", default="")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    holds = [float(x) if "." in x else int(x) for x in a.holds.split(",")]
    rng = random.Random(a.seed)
    rows, n, skipped_s = {}, 0, 0
    for path in a.tapes:
        try:
            with gzip.open(path, "rt") as fh:
                for ln in fh:
                    try:
                        rec = json.loads(ln)
                    except Exception:  # noqa: BLE001
                        continue
                    if not rec.get("t"): continue
                    n += 1
                    if 1e9 <= rec["t"][0] < 1e11: skipped_s += 1
                    r = analyse(rec, holds, a.lat, rng)
                    if r:
                        rows[(r["v"], r["s"])] = r
        except (EOFError, OSError) as e:
            print(f"({path} cut short: {e}; records so far kept)")
    rows = list(rows.values())
    if skipped_s:
        print(f"skipped {skipped_s} records with second-resolution timestamps (rerun those markets with the fixed tapes.py)")
    print(f"records {n}, analysed {len(rows)} (>= 30 events); lat {a.lat}s holds {holds}; tol +-max({REL_TOL:.0%}, {ABS_TOL}s), min gap {MIN_GAP}s")
    if not rows:
        return
    if a.json:
        with open(a.json, "w") as fh:
            for r in rows: fh.write(json.dumps(r, default=str) + "\n")
    report(rows, holds, a.top)


if __name__ == "__main__":
    main()
