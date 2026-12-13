"""Bybit-only capacity of the live shortbook for the MZF strategy vault (12-08, Jerome: 'max capacity for the vault =
the full edge number for bybit only'). Runs offline on data/s1_trades.json.gz (the live four groups' backtest trades,
11-02 data) with s1_capacity.replay unchanged: 1x isolated, fixed size, notional = min(10% NAV, 2% x Binance OI x m),
impact 0.10 sqrt(size / (vol24 x m)) capped 5%, 0.2% fees, 7-day funding, liquidation on hourly close + 5% wick.
Only trades with a Bybit perp at the listing hour are kept (Bybit only, no Gate fallback).
m = Bybit depth vs Binance: 0.3 on the paper book's entries, 0.56 on oi_spread's established-perp sample (12-05).
Also prints the share of time by number of open shorts (margin deployed = 10% x count below the OI cap), which sets
how much capital is idle for on-demand withdrawals.
Run: python research/listings/vault_capacity.py
     --gate (12-13, investor deck): every live-four trade shortable on Bybit OR Gate, depth m 0.5 (oi_spread.py: Bybit +
     Gate vs Binance, median on the paper book's entries) beside 0.3 (Bybit share only, as a floor)."""
import collections, gzip, json, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import s1_capacity as C
from s1_sizing import sets

def main():
    new = json.load(gzip.open(os.path.join(HERE, "data", "s1_trades.json.gz")))
    live = sets(new)["live four (now)"]
    gate = "--gate" in sys.argv
    by = list(live) if gate else [t for t in live if "bybit" in t["venues"]]
    yrs = (max(t["ts"] for t in by) - min(t["ts"] for t in by)) / (365 * 86400)
    print(f"live four (Bybit/Gate shortable) {len(live)}, {'Bybit or Gate' if gate else 'Bybit'} shortable {len(by)}, {yrs:.2f} y, {len(by) / yrs:.0f}/yr")
    ev = sorted([(t["ts"], 1) for t in by] + [(t["ts"] + 7 * 86400, -1) for t in by])
    hist, c, last = collections.Counter(), 0, ev[0][0]
    for ts, d in ev:
        hist[c] += ts - last; last = ts; c += d
    tot, acc = sum(hist.values()), 0
    print("open shorts: share of time (cumulative)")
    for k in sorted(hist):
        acc += hist[k]; print(f"  {k:2d}  {hist[k] / tot * 100:4.0f}%  ({acc / tot * 100:.0f}%)")
    P = C.prep(by)
    for m in ((0.3, 0.5) if gate else (0.3, 0.56)):
        print(f"\nm={m}, 1x isolated, fixed size")
        print(f"{'NAV':>9} {'capped':>7} {'impact':>7} {'$/yr':>11} {'%/yr':>6} {'maxDD':>6} {'worst mo':>8} {'liq':>4}")
        for nav in (1e5, 3e5, 1e6, 2e6, 3e6, 5e6, 7.5e6, 1e7, 1.5e7, 2e7, 3e7):
            r = C.replay(by, P, nav, 1, None, m, False)
            print(f"{nav:9.0f} {r['capped'] / max(r['n'], 1) * 100:6.0f}% {r['imp'] * 100:6.2f}% {r['yr_usd']:11.0f} "
                  f"{r['yr_usd'] / nav * 100:+5.0f}% {r['dd'] * 100:+5.0f}% {r['wm'] * 100:+7.0f}% {r['liq']:4d}")

if __name__ == "__main__":
    main()
