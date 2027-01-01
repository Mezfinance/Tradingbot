#!/usr/bin/env python3
"""01-01 Jerome: 'give me the absolute best settings for these trades' (the 66 bundle candidates crewreplay.py saved).
FREE: reads crewreplay/paths.jsonl, same entry / pricing / sell lag / costs as crewreplay.replay. Sweeps hold x SL x
TP x trail x arm on every trade, then rts / top10 cuts. First line = CHECK that the live settings reproduce replay().
A cell that needs prices past where a pool's fetch stopped (crewreplay stops at the exit) is left out, never guessed.
Best-of-thousands is flattering, so it also picks the best cell on one half of the trades and scores it on the other.

    python crewbest.py            (in /root/ls/gradfilter, next to crewreplay.py)
"""
import argparse
import bisect
import itertools
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crewreplay as cr  # noqa: E402

HOLDS = (30, 60, 120, 180, 240, 270, 300, 330, 420, 600, 900)
SLS = (0, 10, 15, 20, 25, 30, 40, 50)
TPS = (0, 20, 30, 40, 50, 60, 75, 90, 100, 110, 130, 150, 175)
TRAILS = (None,) + tuple(itertools.product((10, 15, 25, 35), (10, 30, 50, 80, 110)))
LIVE = (900, 25, 0, (25, 110))


def prep(j, rec, a):
    """Value path of one trade (as crewreplay.replay) + the first index each exit level trips at."""
    res, why = cr.replay(j, rec, a)
    if res is None:
        # replay() also refuses paths cut before the live exit; those never occur at the settings they were cut at
        return None, why
    out = dict(j, nobag=res["nobag"], base=res["net"])
    if res["nobag"]:
        return out, None
    st = [s for s in rec["states"] if s[1] is not None and s[2] and s[3]]
    f, S = a.fee_bps / 1e4, a.size
    tok, boost = res["tok"], res["boost"]
    e = [s for s in st if s[1] <= res["mig"] + a.lag - (1 if a.entry_pos == "front" else 0)][-1]
    post = [s for s in st if s[1] > e[1]]
    dq, db = S * (1 - f), tok
    bt0 = e[0] or (post[0][0] if post else None)
    V, T, L = [], [], []
    for n, s in enumerate([e] + post):
        V.append((s[2] + dq + boost) * tok * (1 - f) / (max(s[3] - db, 1e-9) + tok * (1 - f)))
        T.append(0.0 if n == 0 else (s[0] or bt0) - bt0)
        L.append(s[1])
    N = len(V)
    # SL only on states at least sl_delay s in (per state, as replay: a state with no block time reads t 0)
    sl = {x: (next((i for i in range(N) if T[i] >= a.sl_delay and V[i] <= S * (1 - x / 100.0)), N) if x else N)
          for x in SLS}
    tp = {x: (next((i for i in range(N) if V[i] >= S * (1 + x / 100.0)), N) if x else N) for x in TPS}
    tr = {None: N}
    for w, arm in TRAILS[1:]:
        peak, on, k, lim, need = 0.0, False, N, 1 - w / 100.0, S * (1 + arm / 100.0)
        for i, v in enumerate(V):
            if on and v <= peak * lim:
                k = i
                break
            if v > peak:
                peak = v
                on = on or peak >= need
        tr[(w, arm)] = k
    # index of the last state inside each hold (replay stops at the first state past it)
    last, m = {}, 0
    for h in HOLDS:
        last[h] = next((i for i in range(N) if T[i] > h), N) - 1
    fill = [min(bisect.bisect_left(L, L[i] + a.sell_lag, i), N - 1) for i in range(N)] if N else []
    out.update(V=V, T=T, sl=sl, tp=tp, tr=tr, last=last, fill=fill, L=L, cover=T[-1], cut=bool(rec.get("cut")), N=N)
    return out, None


def run(t, cell, a):
    """-> (net SOL, exit kind, seconds) or None when the saved prices stop too early for this cell."""
    if t["nobag"]:
        return -a.nobag_fee, "no bag", 0
    h, s, p, tr = cell
    i, kind = min((t["sl"][s], "sl"), (t["tr"][tr], "trail"), (t["tp"][p], "tp"))
    if i <= t["last"][h] and i < t["N"]:
        k = t["fill"][i]
        if t["cut"] and t["L"][k] < t["L"][i] + a.sell_lag:
            return None   # the fill state lies past where the saved prices stop
        return t["V"][k] - a.size - a.fixed, kind, t["T"][i]
    if t["cut"] and t["cover"] < h:
        return None
    i = t["last"][h]
    return t["V"][i] - a.size - a.fixed, "hold", min(h, t["T"][i])


def name(c):
    return "hold %3d  SL %-4s TP %-4s trail %s" % (c[0], c[1] or "off", c[2] or "off",
                                                  "%d%% from +%d" % c[3] if c[3] else "off")


def line(lab, net, size):
    n, h, s = len(net), len(net) // 2, sorted(net)
    if not n:
        return "  %-52s n  0" % lab
    return ("  %-52s n %2d win %3.0f%% mean %+6.1f%% total %+6.2f SOL  w/o best 2 %+6.2f  halves %+5.2f / %+5.2f  worst %+4.0f%%"
            % (lab, n, 100.0 * sum(x > 0 for x in net) / n, 100 * sum(net) / n / size, sum(net), sum(s[:-2]),
               sum(net[:h]), sum(net[h:]), 100 * s[0] / size))


def one_bag(ts_, cell, a):
    free, out = 0.0, []
    for t in ts_:
        if (t["t"] or 0) < free:
            continue
        r = run(t, cell, a)
        out.append(r[0])
        if not t["nobag"]:
            free = (t["t"] or 0) + r[2] + 5
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", default="/root/ls/prev2/grad-ride.jsonl")
    ap.add_argument("--paths", default="crewreplay/paths.jsonl")
    o = ap.parse_args()
    a = argparse.Namespace(rows=[o.rows], since="2026-12-27T19:42", check="B4pbkQGz,DRxutXhk", missed="", size=0.5,
                           hold=900.0, sl=25.0, sl_delay=2.0, trail=25.0, arm=110.0, lag=1, entry_pos="front",
                           sell_lag=2, fee_bps=125.0, boost=17.6, decimals=6, fixed=0.0015, nobag_fee=0.0005)
    cands, checks, _ = cr.load(a)
    saved = {r["pool"]: r for r in cr.gf.read_jsonl(o.paths) if r.get("states") is not None}
    print("loading %d candidates ..." % len(cands), flush=True)
    tr, left = [], 0
    for r in cands:
        rec = saved.get(r.get("pool"))
        t = prep(cr.job(r), rec, a)[0] if rec else None
        if t:
            tr.append(t)
        else:
            left += 1
    if not tr:
        print("no replayable trades")
        return
    bad = [t["mint"][:8] for t in tr if abs(run(t, LIVE, a)[0] - t["base"]) > 1e-6]
    print("CHECK live settings vs crewreplay: %d of %d trades identical%s | left out %d" % (
        len(tr) - len(bad), len(tr), "  MISMATCH " + " ".join(bad) if bad else "", left))
    if bad:
        print("STOP: do not use the numbers below")
    res, skipped = {}, 0
    for c in itertools.product(HOLDS, SLS, TPS, TRAILS):
        v = [run(t, c, a) for t in tr]
        if any(x is None for x in v):
            skipped += 1
            continue
        res[c] = [x[0] for x in v]
    print("%d exit combinations scored, %d left out (prices not saved that far)" % (len(res), skipped))
    if LIVE not in res:
        print("STOP: the live settings could not be scored on every trade")
        return
    S, h = a.size, len(tr) // 2
    tot = lambda c: sum(res[c])
    half = lambda c: (sum(res[c][:h]), sum(res[c][h:]))

    print("\n== LIVE NOW\n" + line(name(LIVE), res[LIVE], S))
    for i, (lab, opts) in enumerate((("HOLD", HOLDS), ("SL", SLS), ("TP", TPS), ("TRAIL", TRAILS))):
        print("\n== ONLY %s CHANGED" % lab)
        for x in opts:
            c = LIVE[:i] + (x,) + LIVE[i + 1:]
            print(line(name(c), res[c], S) if c in res else "  %-52s prices not saved that far" % name(c))
    b300 = [t for t in tr if not t["nobag"]]
    print("\n== WHEN THE BIG DUMPS HIT (first price <= -80%), seconds after entry")
    print("  " + " ".join("%.0f" % x for x in sorted(
        next((t["T"][i] for i, v in enumerate(t["V"]) if v <= 0.2 * S), -1) for t in b300
        if min(t["V"]) <= 0.2 * S)))

    top = sorted(res, key=tot, reverse=True)
    rob = sorted(res, key=lambda c: min(half(c)), reverse=True)
    print("\n== TOP 12 BY TOTAL")
    for c in top[:12]:
        print(line(name(c), res[c], S))
    print("\n== TOP 12 BY THEIR WORSE HALF (steadier)")
    for c in rob[:12]:
        print(line(name(c), res[c], S))
    print("\n== BEST TOTAL AT EACH HOLD")
    for x in HOLDS:
        q = [c for c in res if c[0] == x]
        if q:
            print(line(name(max(q, key=tot)), res[max(q, key=tot)], S))
    print("\n== LUCK CHECK: picked on one half only, scored on the other (live settings beside it)")
    for lab, p, q in (("picked on 1st half, scored on 2nd", 0, 1), ("picked on 2nd half, scored on 1st", 1, 0)):
        c = max(res, key=lambda c: half(c)[p])
        print("  %s: %s | picked half %+.2f, OTHER HALF %+.2f SOL (live %+.2f, average of all settings %+.2f)" % (
            lab, name(c), half(c)[p], half(c)[q], half(LIVE)[q], sum(half(k)[q] for k in res) / len(res)))

    print("\n== RTS / TOP10 CUTS on live, best total, best worse-half")
    for c in dict.fromkeys((LIVE, top[0], rob[0])):
        print(line(name(c), res[c], S))
        for lab, ok in [("rts <= %.2f" % x, lambda t, x=x: (t["rts"] or 0) <= x) for x in (.05, .12, .2, .25, .3)] + \
                       [("rts > 0.12", lambda t: (t["rts"] or 0) > .12)] + \
                       [("top10 <= %.3f" % x, lambda t, x=x: (t["top10"] or 0) <= x) for x in (.2, .225, .235, .25)]:
            print(line("     " + lab, [n for n, t in zip(res[c], tr) if ok(t)], S))
    print("\n== ONE BAG AT A TIME (as live)")
    for c in dict.fromkeys((LIVE, top[0], rob[0])):
        print(line(name(c), one_bag(tr, c, a), S))
    print("\n== YOUR 2 LIVE WINNERS at those settings (rule entry)")
    for r in checks:
        rec = saved.get(r.get("pool"))
        t = prep(cr.job(r), rec, a)[0] if rec else None
        if t:
            print("  %s  " % r["mint"][:8] + " | ".join("%s: %s" % (lab, "%+.0f%%" % (100 * x[0] / S) if x else "n/a")
                  for lab, x in ((l, run(t, c, a)) for l, c in (("live", LIVE), ("best total", top[0]),
                                                               ("steadier", rob[0])))))


if __name__ == "__main__":
    main()
