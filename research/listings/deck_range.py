"""Investor deck expected-return range (12-13, Jerome): compounded backtest (profits reinvested, 10% of current NAV,
open-interest/depth/impact caps, 1x isolated; s1_capacity.replay compound=True) at full, 3/4 and half edge.
Edge haircut = s1_leverage.py method: every trade's hourly path drifts up against the short by (1 - k) x the set's
mean 7-day move over the 7 days (k = 1, 0.75, 0.5). After fees (net_c, used in the deck since 12-13 22:51) = 40% at every hourly NAV update above the HWM + 0.25% management each month; net_m = 3%/yr management accrued monthly + 40% of profit
above the high-water mark, charged monthly (also yearly) on the month-end NAV path. Bybit + Gate (all live-four
trades, m 0.5) and Bybit only (m 0.3). Prints JSON rows for $20k..$1M and the month-end curves at $500k (--curve-nav N to move them; --only-curve runs just that Bybit+Gate row).
12-13 (Jerome): --binance = Bybit + Gate + Binance (from $400k, Jerome 23:15) (all live-four trades; no trade is Binance-only, so Binance adds
depth only: m 1.5) at $500k..$1M, $1.5M, $2M, $3M, $5M.
Run: python research/listings/deck_range.py [--binance] [--trades cex/s1_trades.json] [--curve-nav 300000 --only-curve] [--margin 2] > deck_range.json"""
import gzip, json, os, statistics, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import s1_capacity as C
MARGIN = float(sys.argv[sys.argv.index("--margin") + 1]) if "--margin" in sys.argv else 1.0  # 12-14: isolated margin x notional (2 = 200% cover)
C.W = C.W * MARGIN  # replay sizes notional = W x lev x NAV; lev = 1/MARGIN keeps notional at 10% of NAV
from s1_sizing import sets

def fees(months, nav0, every=1):
    vals = list(months.values()); prev = nav0; net = nav0; hwm = nav0; path = {}
    for i, (k, v) in enumerate(months.items(), 1):
        net *= v / prev; prev = v; net -= net * 0.03 / 12
        if (i % every == 0 or i == len(vals)) and net > hwm: net -= 0.4 * (net - hwm); hwm = net
        path[k] = net
    return net, path

def fees_cont(navs, nav0):
    """Jerome 12-13: 40% profit share charged constantly (every hourly NAV update above the high-water mark);
    3%/yr management charged monthly (0.25% of NAV every 730.5 hours)."""
    prev = nav0; net = nav0; hwm = nav0; per = 24 * 365.25 / 12
    for i, v in enumerate(navs, 1):
        if prev <= 0: break
        net *= v / prev; prev = v
        if i % round(per) == 0: net -= net * 0.0025
        if net > hwm: net -= 0.4 * (net - hwm); hwm = net
    return net

def main():
    tp = sys.argv[sys.argv.index("--trades") + 1] if "--trades" in sys.argv else os.path.join(HERE, "data", "s1_trades.json.gz")
    live = sets(json.load((gzip.open if tp.endswith(".gz") else open)(tp, "rt")))["live four (now)"]  # --trades: e.g. the 4-year run's file
    by = [t for t in live if "bybit" in t["venues"]]
    navs = [2e4, 4e4, 6e4, 8e4, 1e5, 2e5, 3e5, 4e5, 5e5, 6e5, 7e5, 8e5, 9e5, 1e6]
    out = {"rows": {}, "curves": {}}
    runs = (("bybit_gate", live, 0.5), ("bybit", by, 0.3))
    cnav = float(sys.argv[sys.argv.index("--curve-nav") + 1]) if "--curve-nav" in sys.argv else 5e5
    if "--only-curve" in sys.argv: navs = [cnav]; runs = runs[:1]
    if "--binance" in sys.argv:
        navs = [4e5, 5e5, 6e5, 7e5, 8e5, 9e5, 1e6, 1.5e6, 2e6, 3e6, 5e6]; runs = (("bybit_gate_binance", live, 1.5),)
    for name, tr, m in runs:
        P = C.prep(tr); edge = statistics.mean(-p[168] for p in P); rows = []
        for nav in navs:
            row = {"nav": nav}
            for lab, k in (("full", 1.0), ("q3", 0.75), ("half", 0.5)):
                sh = (1 - k) * edge
                PP = P if sh == 0 else [[x + sh * h / 168 for h, x in enumerate(p)] for p in P]
                r = C.replay(tr, PP, nav, 1.0 / MARGIN, None, m, True)
                fm, pm = fees(r["months"], nav, 1); fy, _ = fees(r["months"], nav, 12)
                fc = fees_cont(r["navs"], nav)
                row[lab] = dict(gross=round(r["cagr"] * 100), net_m=round(((fm / nav) ** (1 / r["yrs"]) - 1) * 100),
                                net_y=round(((fy / nav) ** (1 / r["yrs"]) - 1) * 100), net_c=round(((fc / nav) ** (1 / r["yrs"]) - 1) * 100), dd=round(r["dd"] * 100, 1), end=round(r["fin"]),
                                yr1=round(nav * r["cagr"]), wm=round(r["wm"] * 100, 1), liq=r["liq"])
                if nav == cnav and name == "bybit_gate":
                    out["curves"][lab] = {"gross": [[k2, round(v)] for k2, v in r["months"].items()], "net": [[k2, round(v)] for k2, v in pm.items()],
                                          "net_end": round(fc), "wm": round(r["wm"] * 100, 1), "end": round(r["fin"])}
            print(name, int(nav), {l: (row[l]["gross"], row[l]["net_c"], row[l]["net_m"], row[l]["dd"]) for l in ("full", "q3", "half")}, file=sys.stderr, flush=True)
            rows.append(row)
        out["rows"][name] = rows
    print(json.dumps(out))

if __name__ == "__main__":
    main()
