"""Funding-carry study, step 4: turn basis.jsonl (from basis_check.py) into a portfolio on fixed capital.
Events in time order; each takes size = min(--max-usd, --turn-frac x spot 24 h turnover, --oi-frac x perp OI) if
capital is free (capital used = size x --cap-mult, i.e. margin for both legs), else it is skipped. P&L = size x TOTAL
(funding - fees - borrow + basis). Prints monthly $ and % on capital, and the size taken.
Usage: python portfolio.py [--capital 100000] [--max-usd 20000] [--turn-frac 0.02] [--oi-frac 0.05] [--cap-mult 1.0]
[--min-peak 0] [--side neg|pos|both]"""
import argparse, collections, json, time
ap = argparse.ArgumentParser()
ap.add_argument("--file", default="/data/carry/basis.jsonl")
ap.add_argument("--capital", type=float, default=100000); ap.add_argument("--max-usd", type=float, default=20000)
ap.add_argument("--turn-frac", type=float, default=0.02); ap.add_argument("--oi-frac", type=float, default=0.05)
ap.add_argument("--cap-mult", type=float, default=1.0); ap.add_argument("--side", default="neg")
ap.add_argument("--fee", type=float, default=0.25)
ap.add_argument("--borrow-missing", type=float, default=0.44, help="borrow %%/day for events with no Bybit history (median of the real ones)")
ap.add_argument("--borrow-floor", type=float, default=0.0, help="stress: borrow %%/day is at least this, real or not")
ap.add_argument("--min-peak", type=float, default=0.0, help="only events whose peak trailing 24 h funding reached this %%/day (not causal: a filter for reading)")
a = ap.parse_args()
ev = [json.loads(l) for l in open(a.file)]
ev = [e for e in ev if (a.side == "both" or (e["sgn"] < 0) == (a.side == "neg")) and e["peak"] >= a.min_peak]
for e in ev:
    bd = 0.0 if e["sgn"] > 0 else max(a.borrow_floor, e["borrow_day"] if e.get("borrow_day") is not None else a.borrow_missing)
    e["net"] = e["got"] - a.fee - bd * e["days"] + e["basis"]
import statistics as _st
if ev: print(f"{len(ev)} events: per-event TOTAL mean {_st.mean(e['net'] for e in ev):+.2f}% med {_st.median(e['net'] for e in ev):+.2f}% win {100*sum(e['net']>0 for e in ev)/len(ev):.0f}% (borrow: real where known, else {a.borrow_missing}%/d, floor {a.borrow_floor}%/d)")
ev.sort(key=lambda e: e["t0"])
open_, free, rows, mon = [], a.capital, [], collections.defaultdict(lambda: [0.0, 0, 0])
for e in ev:
    for o in [o for o in open_ if o[0] <= e["t0"]]:
        free += o[1]; open_.remove(o)
    lim = [a.max_usd, a.turn_frac * (e.get("spot_turn24") or 0)]
    if e.get("oi_usd"): lim.append(a.oi_frac * e["oi_usd"])
    size = min(min(lim), free / a.cap_mult)
    m = time.strftime("%Y-%m", time.gmtime(e["t0"]))
    if size < 500:
        mon[m][2] += 1; continue
    free -= size * a.cap_mult; open_.append((e["t1"], size * a.cap_mult))
    pnl = size * e["net"] / 100
    mon[m][0] += pnl; mon[m][1] += 1; rows.append((size, pnl))
print(f"capital ${a.capital:,.0f}, max/event ${a.max_usd:,.0f}, {a.turn_frac:.0%} of spot 24h turnover, {a.oi_frac:.0%} of OI, side {a.side}")
for m in sorted(mon):
    p, n, sk = mon[m]
    print(f"  {m}  taken {n:3}  skipped {sk:3}  P&L ${p:+10,.0f}  {p/a.capital*100:+6.2f}% of capital")
tot = sum(r[1] for r in rows); months = max(1, len(mon))
sz = sorted(r[0] for r in rows)
print(f"total ${tot:+,.0f} over {months} months = {tot/a.capital/months*100:+.2f}%/month avg; size med ${sz[len(sz)//2] if sz else 0:,.0f}, "
      f"{sum(1 for s in sz if s >= a.max_usd*0.99)} of {len(sz)} hit the max")
