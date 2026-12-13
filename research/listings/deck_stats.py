"""Numbers for the shortbook investor deck (12-13, Jerome). Offline on data/s1_trades.json.gz (live four groups'
backtest trades, 11-02 data) with s1_capacity.replay unchanged. Prints JSON: per-trade stats of the live set,
the capacity table for Bybit only (Bybit-shortable trades, m 0.3) and Bybit + Gate (all trades, m 0.5), and the
month-end NAV path at fixed sizes for the curve. Writes nothing.
Run: python research/listings/deck_stats.py > deck_stats.json"""
import gzip, json, os, statistics, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import s1_capacity as C
from s1_sizing import sets

def stats(tr):
    net = [t["net"] for t in tr]
    yrs = (max(t["ts"] for t in tr) - min(t["ts"] for t in tr)) / (365 * 86400)
    out = dict(n=len(tr), years=round(yrs, 2), per_year=round(len(tr) / yrs), mean=round(statistics.mean(net) * 100, 1),
               median=round(statistics.median(net) * 100, 1), win=round(sum(x > 0 for x in net) / len(net) * 100),
               worst=round(min(net) * 100, 1), best=round(max(net) * 100, 1))
    hv = {}
    for t in tr: hv.setdefault(t["half"], []).append(t["net"])
    out["halves"] = {h: dict(n=len(v), mean=round(statistics.mean(v) * 100, 1)) for h, v in sorted(hv.items())}
    return out

def main():
    live = sets(json.load(gzip.open(os.path.join(HERE, "data", "s1_trades.json.gz"))))["live four (now)"]
    by = [t for t in live if "bybit" in t["venues"]]
    res = dict(stats_all=stats(live), stats_bybit=stats(by), capacity={}, curves={})
    for name, tr, m in (("bybit", by, 0.3), ("bybit_gate", live, 0.5)):
        P = C.prep(tr); rows = []
        for nav in (1e5, 3e5, 5e5, 7.5e5, 1e6, 1.5e6, 2e6, 3e6, 5e6, 1e7):
            r = C.replay(tr, P, nav, 1, None, m, False)
            rows.append(dict(nav=nav, yr_usd=round(r["yr_usd"]), pct=round(r["yr_usd"] / nav * 100), capped=round(r["capped"] / max(r["n"], 1) * 100),
                             dd=round(r["dd"] * 100), worst_month=round(r["wm"] * 100, 1), liq=r["liq"]))
            if (name, nav) in (("bybit_gate", 1e6), ("bybit", 3e5)):
                res["curves"][f"{name}_{int(nav)}"] = [[k, round(v)] for k, v in r["months"].items()]
        res["capacity"][name] = rows
    print(json.dumps(res, indent=1))

if __name__ == "__main__":
    main()
