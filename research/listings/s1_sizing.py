"""Position-size risk/reward for the go-live sets (12-06, Jerome: 'what happens to risk/reward if we size trades at up to
30% of the portfolio'). Replays each set's real trade sequence (cex/s1_trades_all.json, Bybit/Gate-shortable, deduped
like s1_compare.py) as one compounding book, marked to market every hour on each trade's hourly path:
  size = min(w x NAV at entry, gross room = gross cap x NAV - open shorts); skipped when room < 1% of NAV
  short P&L at hour h = -(move) x size, funding accrues pro rata (the trade's 7-day funding), 0.2% round trip
  loss modes: '1x isolated' (the live book, shortbook/live.py: liquidated at +97.5% adverse on an hourly close, loses
  the margin = the position and any later reversal), 'stop +50%' (cover at the first hourly close at or above +50%,
  filled at +50%), 'uncapped' (the backtest's own maths, for reference: a +282% move costs 282% of the position).
  Hourly closes miss intrahour wicks, so live liquidations / stops fire somewhat more often than here.
Prints CAGR, final multiple, max drawdown (hourly MTM), worst calendar month, worst single trade as % of NAV,
trades losing > 10% / > 20% of NAV, skipped trades, monthly Sharpe and CAGR / max DD.
Read-only on s1x: cd /tmp/s1x && python -u scripts/s1_sizing.py"""
import json, sys, time, collections, math
import numpy as np
CORE = {"B upbit", "B coinbase", "B binance", "A upbit"}
LIVE = {"bybit", "gate"}
WIN = 7 * 86400
H = 3600
def norm(b):
    for p in ("1000000", "100000", "10000", "1000", "1M"):
        if b.startswith(p) and len(b) > len(p) + 1: return b[len(p):]
    return b
def base(k): return norm(k.split(":")[2])
def month(ts): return time.strftime("%Y-%m", time.gmtime(ts))

def sets(new):
    sh = lambda t: bool(set(t["venues"]) & LIVE)
    nc = [t for t in new if t["group"] in CORE and sh(t)]
    def build(groups):
        b0 = [t for t in nc if t["group"] != "B coinbase"]
        seen = [(base(t["key"]), t["ts"]) for t in b0]; extra = []
        for t in sorted([t for t in new if t["group"] in groups and sh(t)], key=lambda t: t["ts"]):
            if any(bb == base(t["key"]) and abs(ts - t["ts"]) <= WIN for bb, ts in seen): continue
            seen.append((base(t["key"]), t["ts"])); extra.append(t)
        return sorted(b0 + extra, key=lambda t: t["ts"])
    t1 = {"A binance", "A okx", "A bithumb", "A kraken"}
    return {"live four (now)": sorted(nc, key=lambda t: t["ts"]), "R2 (base + B bithumb)": build({"B bithumb"}),
            "R3 (R2 + A tier-1)": build({"B bithumb"} | t1), "R4 (R3 + B bitstamp)": build({"B bithumb", "B bitstamp"} | t1)}

def replay(trades, w, gross, mode, stop=None):
    """Hourly mark-to-market replay. Returns metrics dict."""
    ev = collections.defaultdict(list)            # hour -> trade indexes entering
    for i, t in enumerate(trades): ev[int(t["ts"]) // H].append(i)
    paths = []
    for t in trades:
        d = {}
        for h, r in t["path"]: d[int(h)] = r
        last, full = 0.0, []
        for h in range(169):
            last = d.get(h, last); full.append(last)
        paths.append(full)
    start = min(ev); end = max(ev) + 170
    cash, open_, nav_path, months = 1.0, {}, [], {}
    worst_trade, big10, big20, skipped, liq, stops, n = 0.0, 0, 0, 0, 0, 0, 0
    for hr in range(start, end):
        # exits / marks for open trades
        unreal = 0.0
        for i in list(open_):
            size, h0, nav0 = open_[i]
            h = hr - h0
            r = paths[i][min(h, 168)]
            f = (trades[i].get("funding") or 0.0) * min(h, 168) / 168
            hit = None
            if mode == "isolated" and r >= 0.975: hit = -1.0 - 0.002; liq += 1
            elif mode == "stop" and r >= stop: hit = -stop - 0.002 + f; stops += 1
            if hit is None and h >= 168: hit = -r + f - 0.002
            if hit is not None:
                pnl = size * hit; cash += pnl
                frac = pnl / nav0
                worst_trade = min(worst_trade, frac); big10 += frac < -0.10; big20 += frac < -0.20
                del open_[i]; continue
            unreal += size * (-r + f)
        nav = cash + unreal
        for i in ev.get(hr, []):
            room = gross * nav - sum(s for s, _, _ in open_.values())
            size = min(w * nav, room)
            if size < 0.01 * nav or nav <= 0: skipped += 1; continue
            open_[i] = (size, hr, nav); n += 1
        nav_path.append(nav); months[month(hr * H)] = nav
        if nav <= 0: break
    nav_path = np.array(nav_path)
    peak = np.maximum.accumulate(nav_path); dd = float(np.min(nav_path / peak - 1))
    yrs = len(nav_path) / (24 * 365.25)
    final = float(nav_path[-1])
    cagr = final ** (1 / yrs) - 1 if final > 0 else -1.0
    mv = list(months.values()); mret = [mv[0] - 1] + [b / a - 1 for a, b in zip(mv, mv[1:]) if a > 0]
    sharpe = float(np.mean(mret) / np.std(mret) * math.sqrt(12)) if np.std(mret) > 0 else 0.0
    return dict(n=n, skipped=skipped, final=final, cagr=cagr, dd=dd, worst_m=min(mret), sharpe=sharpe,
                worst_trade=worst_trade, big10=big10, big20=big20, liq=liq, stops=stops)

def main():
    new = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "cex/s1_trades_all.json"))
    S = sets(new)
    worst = sorted(((t["short"], t["key"]) for t in S["R4 (R3 + B bitstamp)"]))[:5]
    print("worst trades in R4 (short return before funding):", ", ".join(f"{k} {s * 100:+.0f}%" for s, k in worst))
    hdr = f"    {'size':>5} {'gross':>5} {'loss mode':12} {'trades':>6} {'skip':>4} {'x final':>9} {'CAGR':>9} {'max DD':>7} {'worst mo':>8} {'Sharpe':>6} {'CAGR/DD':>7} {'worst tr':>8} {'>10%':>4} {'>20%':>4} {'liq/stop':>8}"
    for name, tr in S.items():
        print(f"\n=== {name}: {len(tr)} trades ===\n{hdr}")
        rows = []
        for w in (0.10, 0.15, 0.20, 0.30):
            for gross in (1.0,):   # 1x isolated: margin = position, so open shorts can never exceed NAV
                for mode, stop in (("isolated", None), ("stop", 0.5), ("uncapped", None)):
                    m = replay(tr, w, gross, mode, stop)
                    label = {"uncapped": "uncapped", "isolated": "1x isolated"}.get(mode) or f"stop +{stop * 100:.0f}%"
                    ratio = m["cagr"] / -m["dd"] if m["dd"] < 0 else float("inf")
                    print(f"    {w * 100:4.0f}% {gross * 100:4.0f}% {label:12} {m['n']:6d} {m['skipped']:4d} {m['final']:9.2f} {m['cagr'] * 100:+8.0f}% {m['dd'] * 100:+6.0f}% "
                          f"{m['worst_m'] * 100:+7.0f}% {m['sharpe']:6.2f} {ratio:7.2f} {m['worst_trade'] * 100:+7.1f}% {m['big10']:4d} {m['big20']:4d} {m['liq'] + m['stops']:8d}", flush=True)
    print("\nread: 'x final' = NAV multiple over the ~2.2 years; CAGR/DD = return per unit of worst drawdown (higher = better risk/reward);"
          "\n'worst tr' = the worst single trade as % of NAV at its entry. No OI cap or impact here, so large books do worse than this.\ndone")

if __name__ == "__main__":
    main()
