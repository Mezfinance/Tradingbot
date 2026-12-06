"""Shortbook expansion follow-up (12-06): run on s1x from /tmp/s1x after s1_expand.sh finished.
Part 1 (drift): the old core backtest (data/s1_trades.json.gz, 11-08 rebuild, +14.4% on 239 Bybit/Gate trades, embedded
below) vs the expansion run's core trades (cex/s1_trades_all.json): which trades moved, appeared or vanished.
Part 2 (overlap): for every non-core group, how many of its Bybit/Gate-shortable trades are the same coin as a live
(core) trade within +-7 days, and the stats of the NEW trades only, alone and added to core.
Usage: python scripts/s1_compare.py [cex/s1_trades_all.json]"""
import json, sys, time, zlib, base64, collections
import numpy as np
OLD = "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"
CORE = {"B upbit", "B coinbase", "B binance", "A upbit"}
LIVE = {"bybit", "gate"}
WIN = 7 * 86400
def norm(b):
    for p in ("1000000", "100000", "10000", "1000", "1M"):
        if b.startswith(p) and len(b) > len(p) + 1: return b[len(p):]
    return b
def base(k): return norm(k.split(":")[2])
def half(ts):
    t = time.gmtime(ts); return f"{t.tm_year}H{1 if t.tm_mon <= 6 else 2}"
def day(ts): return time.strftime("%Y-%m-%d", time.gmtime(ts))
rng = np.random.default_rng(0)
def ci(x):
    x = np.asarray(x)
    if len(x) < 2: return (float("nan"), float("nan"))
    m = x[rng.integers(0, len(x), (2000, len(x)))].mean(1)
    return tuple(np.percentile(m, [5, 95]))
def pct(v): return f"{v*100:+.1f}%"
def mean_s(x): return pct(np.mean(x)) if len(x) else "-"
def stats(x, yrs):
    if not x: return "n 0"
    lo, hi = ci(x)
    return (f"n {len(x):4d} {len(x)/yrs:5.0f}/yr mean {pct(np.mean(x)):>7} med {pct(np.median(x)):>7} "
            f"win {np.mean(np.array(x) > 0)*100:3.0f}% CI [{lo*100:+.1f}, {hi*100:+.1f}]")
def halves(ts_net):
    d = collections.defaultdict(list)
    for ts, n in ts_net: d[half(ts)].append(n)
    hs = sorted(d); pos = sum(np.mean(d[h]) > 0 for h in hs)
    return pos, len(hs), " ".join(f"{h} {np.mean(d[h])*100:+.1f}({len(d[h])})" for h in hs)

new = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "cex/s1_trades_all.json"))
old = [dict(zip(("key", "group", "ts", "venues", "short", "funding", "funding_est"), r))
       for r in json.loads(zlib.decompress(base64.b64decode(OLD)))]
for t in old: t["net"] = t["short"] + t["funding"]
sh = lambda t: bool(set(t["venues"]) & LIVE)
yrs = (max(t["ts"] for t in new) - min(t["ts"] for t in new)) / (365.25 * 86400)
oldmax = max(t["ts"] for t in old)
oyrs = (oldmax - min(t["ts"] for t in old)) / (365.25 * 86400)
print(f"new trades {len(new)}, span {yrs:.2f} yr ({day(min(t['ts'] for t in new))} .. {day(max(t['ts'] for t in new))}); "
      f"old core file {day(min(t['ts'] for t in old))} .. {day(oldmax)}")

print("\n=== PART 1: live four, old backtest vs this run (Bybit/Gate shortable, net of 0.2% + funding) ===")
oc = [t for t in old if sh(t)]; nc = [t for t in new if t["group"] in CORE and sh(t)]
ncw = [t for t in nc if t["ts"] <= oldmax + 3600]; ncl = [t for t in nc if t["ts"] > oldmax + 3600]
print("old  all       ", stats([t["net"] for t in oc], oyrs))
print("new  all       ", stats([t["net"] for t in nc], yrs))
print("new  old span  ", stats([t["net"] for t in ncw], oyrs))
print("new  after it  ", stats([t["net"] for t in ncl], max(yrs - oyrs, 0.01)))
for g in sorted(CORE):
    a = [t["net"] for t in oc if t["group"] == g]; b_ = [t["net"] for t in ncw if t["group"] == g]
    print(f"  {g:11} old {len(a):3d} {mean_s(a):>7}   new (old span) {len(b_):3d} {mean_s(b_):>7}")
ok = {t["key"]: t for t in old}; nk = {t["key"]: t for t in new if t["group"] in CORE}
pairs, used_o, used_n = [], set(), set()
for k in ok:
    if k in nk: pairs.append((ok[k], nk[k], "exact")); used_o.add(k); used_n.add(k)
byb = collections.defaultdict(list)
for k, t in nk.items():
    if k not in used_n: byb[(t["group"], base(k))].append(t)
for k, t in ok.items():
    if k in used_o: continue
    c = [x for x in byb.get((t["group"], base(k)), []) if abs(x["ts"] - t["ts"]) <= 2 * 86400 and x["key"] not in used_n]
    if c:
        x = min(c, key=lambda x: abs(x["ts"] - t["ts"])); pairs.append((t, x, "fuzzy")); used_o.add(k); used_n.add(x["key"])
n_new_only = sum(1 for k, t in nk.items() if k not in used_n and t["ts"] <= oldmax + 3600)
print(f"\nmatched {len(pairs)} ({sum(p[2] == 'fuzzy' for p in pairs)} by coin within 2 d); old-only {len(ok) - len(used_o)}; "
      f"new-only in old span {n_new_only}")
mp = [(o, n) for o, n, _ in pairs if sh(o) or sh(n)]
both = [(o, n) for o, n in mp if sh(o) and sh(n)]
print(f"matched & shortable both times: {len(both)}  old mean {mean_s([o['net'] for o, n in both])}  new mean {mean_s([n['net'] for o, n in both])}")
if both:
    print(f"  change from the short leg {pct(np.mean([n['short'] - o['short'] for o, n in both]))}, from funding "
          f"{pct(np.mean([n['funding'] - o['funding'] for o, n in both]))}; entry hour moved on "
          f"{sum(1 for o, n in both if abs(n['ts'] - o['ts']) >= 3600)}; funding estimated old "
          f"{sum(bool(o['funding_est']) for o, n in both)} / new {sum(bool(n.get('funding_est')) for o, n in both)}")
lost = [(o, n) for o, n in mp if sh(o) and not sh(n)]; gain = [(o, n) for o, n in mp if sh(n) and not sh(o)]
print(f"shortable before, not now: {len(lost)} (old mean {mean_s([o['net'] for o, n in lost])}); "
      f"now, not before: {len(gain)} (new mean {mean_s([n['net'] for o, n in gain])})")
oo = [t for k, t in ok.items() if k not in used_o and sh(t)]
print(f"old-only shortable: {len(oo)} mean {mean_s([t['net'] for t in oo])}; e.g. "
      + ", ".join(f"{t['key']} {pct(t['net'])}" for t in sorted(oo, key=lambda t: -abs(t['net']))[:6]))
no = [t for k, t in nk.items() if k not in used_n and sh(t) and t["ts"] <= oldmax + 3600]
print(f"new-only shortable (old span): {len(no)} mean {mean_s([t['net'] for t in no])}; e.g. "
      + ", ".join(f"{t['key']} {pct(t['net'])}" for t in sorted(no, key=lambda t: -abs(t['net']))[:6]))
print("biggest moves on matched trades (old net -> new net | short old/new | funding old/new | venues new):")
for o, n in sorted(both, key=lambda p: -abs(p[1]["net"] - p[0]["net"]))[:12]:
    print(f"  {n['key']:32} {pct(o['net']):>8} -> {pct(n['net']):>8} | {pct(o['short']):>8} {pct(n['short']):>8} | "
          f"{pct(o['funding']):>7} {pct(n['funding']):>7} | {','.join(n['venues'])}")

print("\n=== PART 2: overlap with the live four (same coin, a live trade within +-7 days), Bybit/Gate shortable ===")
live = collections.defaultdict(list)
for t in nc: live[base(t["key"])].append(t["ts"])
def overl(t): return any(abs(t["ts"] - s) <= WIN for s in live.get(base(t["key"]), []))
corenet = [t["net"] for t in nc]
print("core alone        ", stats(corenet, yrs))
rows = []
for g in sorted({t["group"] for t in new} - CORE):
    s = [t for t in new if t["group"] == g and sh(t)]
    if len(s) >= 5: rows.append((g, s, [t for t in s if overl(t)], [t for t in s if not overl(t)]))
print(f"{'group':18}{'short':>6}{'dup':>5}{'new':>5}  new-only trades (PASS = n >= 20, CI low > 0, every half positive)")
for g, s, ov, nw in rows:
    x = [t["net"] for t in nw]
    pos, nh, _ = halves([(t["ts"], t["net"]) for t in nw]) if nw else (0, 0, "")
    flag = "PASS" if len(x) >= 20 and ci(x)[0] > 0 and pos == nh else ""
    print(f"{g:18}{len(s):6d}{len(ov):5d}{len(nw):5d}  {stats(x, yrs)}  {pos}/{nh}  dup mean {mean_s([t['net'] for t in ov]):>7}  {flag}")
CANDS = ["A bithumb", "B bithumb", "B bitstamp", "A okx_perp", "B kraken", "B whitebit", "A binance", "A okx", "A kraken", "B bitvavo", "A binance_perp", "A hyperliquid_perp"]
print("\nnew-only half-years for the candidates:")
for g, s, ov, nw in rows:
    if g in CANDS and nw:
        pos, nh, txt = halves([(t["ts"], t["net"]) for t in nw]); print(f"  {g:12} {pos}/{nh}  {txt}")
def combo(names):
    seen = [(base(t["key"]), t["ts"]) for t in nc]; add = []
    for t in sorted([t for t in new if t["group"] in names and sh(t)], key=lambda t: t["ts"]):
        b_ = base(t["key"])
        if any(bb == b_ and abs(ts - t["ts"]) <= WIN for bb, ts in seen): continue
        seen.append((b_, t["ts"])); add.append(t)
    return add
print("\ncore + new-only trades of (deduped against core and each other):")
for names in (["A bithumb"], ["B bithumb"], ["B bitstamp"], ["A bithumb", "B bithumb"],
              ["A binance", "A okx", "A bithumb", "A kraken"], ["A binance", "A okx", "A bithumb", "A kraken", "B bithumb"],
              ["A okx_perp", "A binance_perp", "A hyperliquid_perp"],
              ["A bithumb", "B bithumb", "B bitstamp"], ["A bithumb", "B bithumb", "B bitstamp", "A okx_perp", "B kraken", "B whitebit"]):
    add = combo(set(names)); allx = corenet + [t["net"] for t in add]
    print(f"  + {'+'.join(names):52} adds {len(add):3d} ({len(add)/yrs:4.0f}/yr, mean {mean_s([t['net'] for t in add]):>7})  total {stats(allx, yrs)}")
ncx = [t for t in nc if t["group"] != "B coinbase"]
seen = [(base(t["key"]), t["ts"]) for t in ncx]; add = []
for t in sorted([t for t in new if t["group"] in {"A binance", "A okx", "A bithumb", "A kraken"} and sh(t)], key=lambda t: t["ts"]):
    if any(bb == base(t["key"]) and abs(ts - t["ts"]) <= WIN for bb, ts in seen): continue
    seen.append((base(t["key"]), t["ts"])); add.append(t)
r1 = ncx + add
pos, nh, txt = halves([(t["ts"], t["net"]) for t in r1])
print(f"\nR1 (live four minus B coinbase + A binance/okx/bithumb/kraken, deduped): {stats([t['net'] for t in r1], yrs)}  {pos}/{nh} halves+  {txt}")
# 12-06 23:15 (Jerome: which set to go live with): base = live four minus B coinbase, then add groups deduped, with halves.
def build(groups, drop_cb=True):
    b0 = [t for t in nc if not (drop_cb and t["group"] == "B coinbase")]
    seen_ = [(base(t["key"]), t["ts"]) for t in b0]; extra = []
    for t in sorted([t for t in new if t["group"] in groups and sh(t)], key=lambda t: t["ts"]):
        if any(bb == base(t["key"]) and abs(ts - t["ts"]) <= WIN for bb, ts in seen_): continue
        seen_.append((base(t["key"]), t["ts"])); extra.append(t)
    return b0, extra
print("\nsets for going live (base = live four minus B coinbase; adds deduped against base and each other):")
SETS = {}
for label, gs in (("base (live four - B coinbase)", set()), ("R2 = base + B bithumb", {"B bithumb"}),
                  ("R3 = base + B bithumb + A tier-1", {"B bithumb", "A binance", "A okx", "A bithumb", "A kraken"}),
                  ("R4 = R3 + B bitstamp", {"B bithumb", "A binance", "A okx", "A bithumb", "A kraken", "B bitstamp"})):
    b0, extra = build(gs); allt = b0 + extra; SETS[label] = allt
    p_, n_, t_ = halves([(t["ts"], t["net"]) for t in allt])
    print(f"  {label:34} {stats([t['net'] for t in allt], yrs)}  {p_}/{n_} halves+  {t_}")
    if extra:
        p_, n_, t_ = halves([(t["ts"], t["net"]) for t in extra])
        print(f"    adds only: {stats([t['net'] for t in extra], yrs)}  {p_}/{n_} halves+  {t_}")
_, a1 = build({"A binance", "A okx", "A bithumb", "A kraken"} )
p_, n_, t_ = halves([(t["ts"], t["net"]) for t in a1])
print(f"  A tier-1 adds vs base alone: {stats([t['net'] for t in a1], yrs)}  {p_}/{n_} halves+  {t_}")
cb = [t for t in nc if t["group"] == "B coinbase"]
p_, n_, t_ = halves([(t["ts"], t["net"]) for t in cb])
print(f"  B coinbase (dropped):        {stats([t['net'] for t in cb], yrs)}  {p_}/{n_} halves+  {t_}")
# PART 3 (12-06 19:45, Jerome: do the losing short groups work as LONGS?). Long on the same 7-day window under the same
# cost model: long = -(short net) - 0.4% (0.2% round trip each way of the short's cost, funding sign flips).
# Prints median / win / tails (ex-top-3, top-3 share of P&L) and the early path (hour 1 / hour 24) to spot a stale
# first print (a jump in hour 1 = the entry price was not really available).
print("\n=== PART 3: groups as LONGS (7-day long from the same entry, -0.4% vs the short's net), Bybit/Gate-listed coins ===")
def at_h(path, h):
    v = [r for hh, r in path if hh <= h]
    return v[-1] if v else None
print(f"{'group':18}{'n':>5}{'/yr':>5}{'mean':>8}{'med':>8}{'win':>5}  {'90% CI':>16}  {'ex-top3':>8} {'top3 share':>10}  halves      h1 med  h24 med  top trades")
for g in sorted({t["group"] for t in new}):
    s_ = [t for t in new if t["group"] == g and sh(t)]
    if len(s_) < 15: continue
    L = sorted(s_, key=lambda t: -(-t["net"] - 0.004))
    x = [-t["net"] - 0.004 for t in L]
    lo, hi = ci(x); tot = sum(x); ex3 = np.mean(x[3:]) if len(x) > 3 else float("nan")
    pos, nh, _ = halves([(t["ts"], -t["net"] - 0.004) for t in s_])
    h1 = [at_h(t.get("path") or [], 1) for t in s_]; h24 = [at_h(t.get("path") or [], 24) for t in s_]
    h1 = [v for v in h1 if v is not None]; h24 = [v for v in h24 if v is not None]
    top = ", ".join(f"{t['key'].split(':')[2]} {pct(-t['net'] - 0.004)}" for t in L[:3])
    print(f"{g:18}{len(x):5d}{len(x)/yrs:5.0f}{pct(np.mean(x)):>8}{pct(np.median(x)):>8}{np.mean(np.array(x) > 0)*100:4.0f}%  [{lo*100:+6.1f},{hi*100:+6.1f}]  "
          f"{pct(ex3):>8} {(sum(x[:3]) / tot * 100 if tot > 0 else float('nan')):9.0f}%  {pos}/{nh} halves+  "
          f"{(pct(np.median(h1)) if h1 else '-'):>7} {(pct(np.median(h24)) if h24 else '-'):>8}  {top}")
print("read: a long rule needs median > 0, win > 50%, ex-top3 mean > 0 and every half positive; h1 med far above 0 = suspect entry print.")

# PART 4 (12-06 19:45, Jerome: do shorter holds work as well?). Same entry, exit after h hours on the hourly path;
# short = -r(h) - 0.2% + funding x h/168 (funding is the event's 7-day figure); long = r(h) - 0.2% - funding x h/168.
HOLDS = [1, 4, 12, 24, 48, 72, 120, 168]
def at_hold(t, h):
    v = [r for hh, r in (t.get("path") or []) if hh <= h]
    return v[-1] if v else None
def hold_rows(label, trades_, side):
    print(f"  {label} (n {len(trades_)}, {side})")
    for h in HOLDS:
        x, tsn = [], []
        for t in trades_:
            r = at_hold(t, h)
            if r is None: continue
            f = (t.get("funding") or 0) * h / 168
            v = (-r - 0.002 + f) if side == "short" else (r - 0.002 - f)
            x.append(v); tsn.append((t["ts"], v))
        if not x: continue
        pos, nh, _ = halves(tsn); lo, hi = ci(x)
        print(f"    {h:4d}h  mean {pct(np.mean(x)):>7}  med {pct(np.median(x)):>7}  win {np.mean(np.array(x) > 0)*100:3.0f}%  "
              f"CI [{lo*100:+5.1f}, {hi*100:+5.1f}]  {pos}/{nh} halves+  per day held {pct(np.mean(x) * 24 / h):>7}")
print("\n=== PART 4: hold length (same entry, exit after 1h .. 7d), Bybit/Gate-listed coins ===")
hold_rows("live four", nc, "short")
hold_rows("R1 (no B coinbase, + tier-1 first listings, deduped)", r1, "short")
hold_rows("R2 (base + B bithumb)", SETS["R2 = base + B bithumb"], "short")
hold_rows("R3 (base + B bithumb + A tier-1)", SETS["R3 = base + B bithumb + A tier-1"], "short")
for g in ["B upbit", "B binance", "B coinbase", "A upbit", "A binance", "A okx", "A bithumb", "A kraken", "B bithumb", "B bitstamp", "A okx_perp"]:
    sub = [t for t in new if t["group"] == g and sh(t)]
    if len(sub) >= 10: hold_rows(g, sub, "short")
for g in ["A lbank", "B bingx", "B indodax", "B gate_perp", "B bybit_perp"]:
    sub = [t for t in new if t["group"] == g and sh(t)]
    if len(sub) >= 10: hold_rows(g + " as LONG", sub, "long")
print("read: 'per day held' = mean / days held; a shorter hold frees capital for more trades only if per-day beats 7d AND the book is capital-bound.")
print("\ndone")
