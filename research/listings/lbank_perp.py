"""A LBank first listings as LONGS, repriced on a perp (12-06, Jerome). The expansion run priced A LBank on LBank's own
1h candles, and the long looked huge (+50% median, h1 median +13%), which smells like a stale first LBank print.
Here every A LBank trade is entered on a PERP at the same hour instead (close of the perp's candle that opens at the
trade's entry hour, i.e. the same moment the LBank entry used), on each venue that had the perp trading then, and held
1h .. 7d on that perp's own hourly closes. Long net = move - 0.2% round trip - funding x h/168 (the trade's 7-day
funding estimate, positive = longs pay). Read-only on s1x: `cd /tmp/s1x && python -u scripts/lbank_perp.py`.
Prints per venue and 'first venue' (bybit > gate > binance > okx > hyperliquid > mexc > kucoin) next to LBank's own
price on the same trades."""
import json, sys, time, collections, numpy as np
sys.path.insert(0, "scripts")
import xvenues as X

GROUP = sys.argv[1] if len(sys.argv) > 1 else "A lbank"
HOLDS = [1, 4, 12, 24, 48, 72, 120, 168]
H = 3600
ORDER = ["bybit", "gate", "binance", "okx", "hyperliquid", "mexc", "kucoin"]
ADAPT = {"bybit": X.BybitPerp(), "gate": X.GatePerp(), "binance": X.BinancePerp(), "okx": X.OKXPerp(),
         "hyperliquid": X.HyperliquidPerp(), "mexc": X.MEXCPerp(), "kucoin": X.KuCoinPerp()}
def syms(v, b):
    for p in ("", "1000"):
        yield {"bybit": f"{p}{b}USDT", "binance": f"{p}{b}USDT", "gate": f"{p}{b}_USDT", "mexc": f"{p}{b}_USDT",
               "okx": f"{p}{b}-USDT-SWAP", "hyperliquid": f"k{b}" if p else b, "kucoin": f"{p}{b}USDTM"}[v]
def base(k): return k.split(":")[2]
def half(ts): t = time.gmtime(ts); return f"{t.tm_year}H{1 if t.tm_mon <= 6 else 2}"
def at(rows, t):  # last close with candle open <= t (hourly rows)
    best = None
    for ts, p in rows:
        if ts <= t: best = p
        else: break
    return best
def ci(x):
    x = np.asarray(x); rng = np.random.default_rng(0)
    return tuple(np.percentile(x[rng.integers(0, len(x), (2000, len(x)))].mean(1), [5, 95]))

def perp_path(v, b, t0):
    """(entry close, {h: close}) on venue v for an entry at hour t0, or None if the perp had no candle at t0."""
    for s in syms(v, b):
        rows = ADAPT[v].candles(s, "1h", t0 - 2 * H, t0 + 170 * H)
        rows = sorted(r for r in rows if r[1])
        if not rows: continue
        e = [p for ts, p in rows if ts == t0]
        if not e:   # perp exists but no 1h candle opening at the entry hour
            first = min(ts for ts, _ in rows)
            return ("coarse", 0) if first < t0 else ("late", first - t0)   # coarse = only 4h bars that far back
        return (e[0], {h: at(rows, t0 + h * H) for h in HOLDS})
    return None

def main():
    trades = [t for t in json.load(open("cex/s1_trades_all.json")) if t["group"] == GROUP]
    print(f"{GROUP}: {len(trades)} trades; entry = perp close of the candle opening at the LBank entry hour", flush=True)
    res = collections.defaultdict(dict)   # key -> venue -> {h: long net}
    why = collections.Counter()
    for i, t in enumerate(trades):
        b, t0 = base(t["key"]), int(t["ts"]) // H * H
        f = t.get("funding") or 0.0
        for v in ORDER:
            r = perp_path(v, b, t0)
            if r is None: why[f"{v}: no perp"] += 1; continue
            if r[0] == "late": why[f"{v}: perp started {'<24h' if r[1] < 24 * H else '>=24h'} after entry"] += 1; continue
            if r[0] == "coarse": why[f"{v}: no 1h candle at entry (4h bars only)"] += 1; continue
            p0, cl = r
            res[t["key"]][v] = {h: (cl[h] / p0 - 1) - 0.002 - f * h / 168 for h in HOLDS if cl.get(h)}
        if i % 5 == 0: print(f"  {i + 1}/{len(trades)} done", flush=True)
    lb = {t["key"]: {h: next((r for hh, r in reversed(t["path"]) if hh <= h), None) for h in HOLDS} for t in trades}
    fund = {t["key"]: t.get("funding") or 0.0 for t in trades}
    ts_ = {t["key"]: t["ts"] for t in trades}
    print("\nperp coverage:", {v: sum(v in res[k] for k in res) for v in ORDER})
    print("skips:", dict(why.most_common(12)))
    def table(label, rows):  # rows: key -> {h: net}
        print(f"\n  {label} (n {len(rows)})")
        if not rows: return
        for h in HOLDS:
            x = [r[h] for r in rows.values() if r.get(h) is not None]
            if len(x) < 3: continue
            lo, hi = ci(x)
            d = collections.defaultdict(list)
            for k, r in rows.items():
                if r.get(h) is not None: d[half(ts_[k])].append(r[h])
            pos = sum(np.mean(v) > 0 for v in d.values())
            print(f"    {h:4d}h  n {len(x):3d}  mean {np.mean(x) * 100:+7.1f}%  med {np.median(x) * 100:+7.1f}%  win {np.mean(np.array(x) > 0) * 100:3.0f}%"
                  f"  CI [{lo * 100:+6.1f}, {hi * 100:+6.1f}]  {pos}/{len(d)} halves+")
    first = {}
    for k, vs in res.items():
        v = next((v for v in ORDER if v in vs), None)
        if v: first[k] = vs[v]
    table("FIRST VENUE (bybit > gate > binance > okx > hyperliquid > mexc > kucoin) as LONG", first)
    table("LBank's own price, SAME trades as LONG", {k: {h: (lb[k][h] - 0.002 - fund[k] * h / 168) if lb[k][h] is not None else None for h in HOLDS} for k in first})
    table("LBank's own price, ALL trades as LONG", {k: {h: (lb[k][h] - 0.002 - fund[k] * h / 168) if lb[k][h] is not None else None for h in HOLDS} for k in lb})
    for v in ORDER:
        sub = {k: vs[v] for k, vs in res.items() if v in vs}
        if len(sub) >= 5: table(f"{v} perp as LONG", sub)
    print("\nper trade (7d long: LBank vs first perp venue; 1h too):")
    for k in sorted(first, key=lambda k: -(lb[k][168] or 0))[:20]:
        v = next(v for v in ORDER if v in res[k])
        print(f"  {k:32} LBank 1h {(lb[k][1] or 0) * 100:+7.1f}% 7d {(lb[k][168] or 0) * 100:+8.1f}% | {v:11} 1h {(first[k].get(1) or 0) * 100:+7.1f}% 7d {(first[k].get(168) or 0) * 100:+8.1f}%")
    print("read: if the perp rows lose the LBank first-hour jump, the LBank long was a stale first print, not a tradeable move.\ndone")

if __name__ == "__main__":
    main()
