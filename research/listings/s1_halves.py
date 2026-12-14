"""Half-year table for the shortbook backtest (12-13, Jerome: 4-year full-cycle test from Dec 2022 -- is the
strategy positive in EVERY half-year of a full cycle?). Reads a Strategy 1 trade list (s1_trades.py output, or the
deck's data/s1_trades.json.gz), keeps the live four groups shortable on Bybit/Gate at the listing hour
(s1_sizing.sets 'live four (now)'), and prints one row per half-year:
  trades, mean / median net per trade, win %, worst trade, share of trades whose open interest was estimated
  (no Binance OI archive for that event), and the half's COMPOUNDED return of the book: s1_capacity.replay
  (10% of current NAV, 1x isolated, OI/depth/impact caps) at $300k Bybit + Gate (m 0.5), NAV at the half's end
  over NAV at its start, at full edge (raw backtest) and 3/4 edge (deck 'expected'), plus the half's drawdown.
Writes the table to OUT (atomic) and prints it.
Run: python s1_halves.py [TRADES=cex/s1_trades.json] [--nav 300000] [--stop 0.5] [--out halves.txt]"""
import gzip, json, os, statistics, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import s1_capacity as C
from s1_sizing import sets

H = 3600

def half_of(ts):
    t = time.gmtime(ts); return f"{t.tm_year}H{1 if t.tm_mon <= 6 else 2}"

def load(path):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt") as f: return json.load(f)

def edge_paths(P, k):
    edge = statistics.mean(-p[168] for p in P); sh = (1 - k) * edge
    return P if sh == 0 else [[x + sh * h / 168 for h, x in enumerate(p)] for p in P]

def half_returns(tr, P, nav0, m, stop=None):
    r = C.replay(tr, P, nav0, 1, stop, m, True)
    start = min(int(t["ts"]) // H for t in tr)
    by = {}
    prev = nav0
    for i, v in enumerate(r["navs"]):
        h = half_of((start + i) * H)
        d = by.setdefault(h, {"s": prev, "e": v, "pk": prev, "dd": 0.0})
        d["e"] = v; d["pk"] = max(d["pk"], v); d["dd"] = min(d["dd"], v / d["pk"] - 1); prev = v
    return {h: (d["e"] / d["s"] - 1, d["dd"]) for h, d in by.items()}, r

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = args[0] if args else "cex/s1_trades.json"
    nav = float(sys.argv[sys.argv.index("--nav") + 1]) if "--nav" in sys.argv else 3e5
    out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else "halves.txt"
    stop = float(sys.argv[sys.argv.index("--stop") + 1]) if "--stop" in sys.argv else None  # info only: cover once up this much
    tr = sets(load(path))["live four (now)"]
    P = C.prep(tr)
    full, rf = half_returns(tr, P, nav, 0.5, stop)
    q3, rq = half_returns(tr, edge_paths(P, 0.75), nav, 0.5, stop)
    groups = {}
    for t in tr: groups.setdefault(half_of(t["ts"]), []).append(t)
    L = [f"Shortbook backtest by half-year: live four groups, shortable on Bybit/Gate at the listing hour, 7-day hold, net of 0.2% + funding",
         f"{len(tr)} trades {time.strftime('%Y-%m-%d', time.gmtime(tr[0]['ts']))} .. {time.strftime('%Y-%m-%d', time.gmtime(tr[-1]['ts']))}; "
         f"book = ${nav:,.0f} Bybit + Gate, compounded (10% of NAV, 1x isolated, OI/depth/impact caps)"
         + (f"; WHAT-IF squeeze stop at +{stop*100:.0f}% (not the live rule)" if stop is not None else ""),
         "", f"{'half':7} {'n':>4} {'mean%':>7} {'med%':>6} {'win%':>5} {'worst%':>7} {'OIest%':>7} {'book raw%':>10} {'book 3/4%':>10} {'DD raw%':>8}"]
    neg = []
    for h in sorted(set(groups) | set(full)):
        g = groups.get(h, []); net = [t["net"] * 100 for t in g]
        fr, fdd = full.get(h, (0.0, 0.0)); qr, _ = q3.get(h, (0.0, 0.0))
        if not g:
            L.append(f"{h:7} {0:>4} {'':>7} {'':>6} {'':>5} {'':>7} {'':>7} {fr*100:>+10.1f} {qr*100:>+10.1f} {fdd*100:>8.1f}  (closes only)"); continue
        mean = statistics.mean(net)
        if mean <= 0 or fr <= 0: neg.append(h)
        L.append(f"{h:7} {len(g):>4} {mean:>+7.1f} {statistics.median(net):>+6.1f} {sum(x > 0 for x in net) / len(net) * 100:>5.0f} "
                 f"{min(net):>+7.1f} {sum(bool(t.get('oi_est')) for t in g) / len(g) * 100:>7.0f} {fr*100:>+10.1f} {qr*100:>+10.1f} {fdd*100:>8.1f}"
                 + ("  (thin: < 15 trades)" if len(g) < 15 else ""))
    net = [t["net"] * 100 for t in tr]
    L += ["", f"all     {len(tr):>4} {statistics.mean(net):>+7.1f} {statistics.median(net):>+6.1f} {sum(x > 0 for x in net) / len(net) * 100:>5.0f}"
          f"   CAGR raw {rf['cagr']*100:+.0f}% (DD {rf['dd']*100:.0f}%), 3/4 edge {rq['cagr']*100:+.0f}% (DD {rq['dd']*100:.0f}%) over {rf['yrs']:.2f} y",
          "VERDICT: " + ("positive in every half-year" if not neg else "NOT positive in: " + ", ".join(neg))]
    txt = "\n".join(L) + "\n"
    tmp = out + ".tmp"; open(tmp, "w").write(txt); os.replace(tmp, out)
    print(txt)

if __name__ == "__main__":
    main()
