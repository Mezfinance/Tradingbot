"""CEX wash-bot study: re-price the rhythm.py $/day screen with LIVE order-book spreads (read only).

The screen's cost uses the scan-time ticker spread, or, where a venue has no bulk bid/ask (Upbit, Bithumb, Coinbase,
KuCoin perp), the tape spread (median buy/sell print gap within 2 s), which reads ~0 when buys and sells print at
the same price. This takes every symbol that passed the screen (a rule net positive in both tape halves at the
screen hold), reads the top of its live order book --samples times (--gap s apart), and recomputes:
  net = mean mid move - median live spread - 2 x taker fee   (per half too)
  $/day at the median bot leg, and the top-of-book depth in USD vs that leg.
buy% = share of the rule's fires that were buys: near 0 or 100 with a positive move = the tape caught a trend.

    python recheck.py /tmp/cw/rows.jsonl [--hold 5] [--samples 5] [--gap 10]
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import time

from tapes import get, f, krw_usd

KRW_HOSTS = {"upbit_spot": "https://api.upbit.com", "bithumb_spot": "https://api.bithumb.com"}


def _ba(bids, asks, pi=0, si=1):
    try:
        b, a = bids[0], asks[0]
        if isinstance(b, dict):
            return f(b["p"]), f(a["p"]), f(b.get("s")), f(a.get("s"))
        return f(b[pi]), f(a[pi]), f(b[si]), f(a[si])
    except Exception:  # noqa: BLE001
        return None


def top(v, s):
    """(bid, ask, bid size, ask size) in quote/base units, or None."""
    if v in KRW_HOSTS:
        d = get(KRW_HOSTS[v] + "/v1/orderbook", {"markets": s}, tag=v) or []
        try:
            u = d[0]["orderbook_units"][0]
            return f(u["bid_price"]), f(u["ask_price"]), f(u["bid_size"]), f(u["ask_size"])
        except Exception:  # noqa: BLE001
            return None
    if v == "gate_spot":
        d = get("https://api.gateio.ws/api/v4/spot/order_book", {"currency_pair": s, "limit": 1}, tag=v) or {}
        return _ba(d.get("bids"), d.get("asks"))
    if v == "gate_perp":
        d = get("https://api.gateio.ws/api/v4/futures/usdt/order_book", {"contract": s, "limit": 1}, tag=v) or {}
        return _ba(d.get("bids"), d.get("asks"))   # sizes in contracts
    if v in ("okx_spot", "okx_perp"):
        d = get("https://www.okx.com/api/v5/market/books", {"instId": s, "sz": 1}, tag=v) or {}
        x = (d.get("data") or [{}])[0]
        return _ba(x.get("bids"), x.get("asks"))
    if v in ("bybit_spot", "bybit_perp"):
        d = get("https://api.bybit.com/v5/market/orderbook", {"category": "spot" if v == "bybit_spot" else "linear", "symbol": s, "limit": 1}, tag=v) or {}
        x = d.get("result") or {}
        return _ba(x.get("b"), x.get("a"))
    if v in ("binance_spot", "mexc_spot", "binance_perp"):
        host = {"binance_spot": "https://api.binance.com/api/v3", "mexc_spot": "https://api.mexc.com/api/v3", "binance_perp": "https://fapi.binance.com/fapi/v1"}[v]
        d = get(host + "/depth", {"symbol": s, "limit": 5}, tag=v) or {}
        return _ba(d.get("bids"), d.get("asks"))
    if v == "mexc_perp":
        d = get(f"https://contract.mexc.com/api/v1/contract/depth/{s}", tag=v) or {}
        x = d.get("data") or {}
        return _ba(x.get("bids"), x.get("asks"))
    if v == "htx_spot":
        d = get("https://api.huobi.pro/market/depth", {"symbol": s, "type": "step0"}, tag=v) or {}
        x = d.get("tick") or {}
        return _ba(x.get("bids"), x.get("asks"))
    if v == "kraken_spot":
        d = get("https://api.kraken.com/0/public/Depth", {"pair": s, "count": 1}, tag=v) or {}
        x = next(iter((d.get("result") or {}).values()), {})
        return _ba(x.get("bids"), x.get("asks"))
    if v == "coinbase_spot":
        d = get(f"https://api.exchange.coinbase.com/products/{s}/book", {"level": 1}, tag=v) or {}
        return _ba(d.get("bids"), d.get("asks"))
    if v == "kucoin_spot":
        d = get("https://api.kucoin.com/api/v1/market/orderbook/level1", {"symbol": s}, tag=v) or {}
        x = d.get("data") or {}
        return f(x.get("bestBid")), f(x.get("bestAsk")), f(x.get("bestBidSize")), f(x.get("bestAskSize"))
    if v == "kucoin_perp":
        d = get("https://api-futures.kucoin.com/api/v1/ticker", {"symbol": s}, tag=v) or {}
        x = d.get("data") or {}
        return f(x.get("bestBidPrice")), f(x.get("bestAskPrice")), f(x.get("bestBidSize")), f(x.get("bestAskSize"))
    if v in ("bitget_spot", "bitget_perp"):
        if v == "bitget_spot":
            d = get("https://api.bitget.com/api/v2/spot/market/orderbook", {"symbol": s, "limit": 1}, tag=v) or {}
        else:
            d = get("https://api.bitget.com/api/v2/mix/market/merge-depth", {"symbol": s, "productType": "USDT-FUTURES"}, tag=v) or {}
        x = d.get("data") or {}
        return _ba(x.get("bids"), x.get("asks"))
    return None


def screen_rows(rows, hold):
    """The rhythm.py $/DAY SCREEN pick: per symbol the best rule with >= 5 fires, net positive in both halves."""
    hk = str(hold)
    out = []
    for r in rows:
        best = None
        for rname, x in (r.get("rules") or {}).items():
            if x.get("n", 0) < 5 or hk not in x.get("net_h", {}):
                continue
            h1, n1, h2, n2 = x["net_h"][hk]
            if h1 is None or h2 is None or h1 <= 0 or h2 <= 0:
                continue
            usd = x["per_day"] * x["net"][hk][0] / 1e4 * x["leg_usd"]
            if best is None or usd > best[2]:
                best = (rname, x, usd)
        if best:
            out.append((r, *best))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("rows")
    ap.add_argument("--hold", type=int, default=5)
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--gap", type=float, default=10.0)
    a = ap.parse_args()
    rows = [json.loads(ln) for ln in open(a.rows) if ln.strip()]
    picks = screen_rows(rows, a.hold)
    print(f"{len(rows)} symbols in rows, {len(picks)} pass the screen at hold {a.hold}s; reading live books {a.samples}x, {a.gap:.0f}s apart")
    spr = {i: [] for i in range(len(picks))}
    depth = {i: [] for i in range(len(picks))}
    for k in range(a.samples):
        for i, (r, *_rest) in enumerate(picks):
            t = top(r["v"], r["s"])
            if t and t[0] and t[1] and t[1] > t[0]:
                mid = (t[0] + t[1]) / 2
                spr[i].append((t[1] - t[0]) / mid * 1e4)
                if t[2] is not None and t[3] is not None:
                    depth[i].append(min(t[2], t[3]) * mid)   # base units x price (contracts on gate_perp: approx)
            time.sleep(0.12)
        print(f"  sample {k + 1}/{a.samples} done", flush=True)
        if k + 1 < a.samples:
            time.sleep(a.gap)
    hk = str(a.hold)
    krw = krw_usd() if any(r["s"].startswith("KRW-") for r, *_ in picks) else None
    tot_old = tot_new = 0.0
    by_v = {}
    print(f"\n{'market':13s} {'symbol':16s} {'rule':11s} {'fires/d':>7s} {'buy%':>4s} {'hit%':>4s} {'leg$':>6s} {'mv':>6s} {'spr old':>7s} {'spr live':>8s} "
          f"{'net old':>7s} {'net live':>8s} {'h1/h2 live':>12s} {'$/d old':>7s} {'$/d live':>8s} {'top$':>7s}")
    for i, (r, rname, x, usd_old) in sorted(enumerate(picks), key=lambda z: -z[1][3]):
        u = krw if r["s"].startswith("KRW-") else 1.0
        old_spr = r.get("spread_bps") or 0.0
        live = st.median(spr[i]) if spr[i] else None
        mv = x["mv"][hk][0]
        fee2 = 2 * r.get("fee", 0.001) * 1e4
        h1, _, h2, _ = x["net_h"][hk]
        if live is None:
            net_new = h1n = h2n = None; usd_new = 0.0
        else:
            net_new = mv - live - fee2
            h1n, h2n = h1 + old_spr - live, h2 + old_spr - live
            usd_new = x["per_day"] * net_new / 1e4 * x["leg_usd"] if (h1n > 0 and h2n > 0) else 0.0
        dep = st.median(depth[i]) * u if depth[i] else None
        tot_old += usd_old; tot_new += max(0.0, usd_new)
        ov = by_v.setdefault(r["v"], [0, 0.0, 0.0, 0]); ov[0] += 1; ov[1] += usd_old; ov[2] += max(0.0, usd_new); ov[3] += 1 if usd_new > 0 else 0

        def g(z, nd=1):
            return "-" if z is None else f"{z:.{nd}f}"
        print(f"{r['v']:13s} {r['s'][:16]:16s} {rname:11s} {x['per_day']:7.0f} {x.get('buy_frac', 0) * 100:4.0f} {x['hit'] * 100:4.0f} {x['leg_usd']:6.0f} {mv:6.1f} "
              f"{old_spr:7.1f} {g(live):>8s} {x['net'][hk][0]:7.1f} {g(net_new):>8s} {g(h1n, 0):>5s}/{g(h2n, 0):<6s} {usd_old:7.1f} {usd_new:8.1f} {g(dep, 0):>7s}")
    print("\nBY MARKET: symbols, $/day screen (old spread) -> $/day with live spread (still positive both halves)")
    for v, (n, o, nw, keep) in sorted(by_v.items(), key=lambda z: -z[1][1]):
        print(f"  {v:14s} {n:4d} symbols  ${o:8.1f} -> ${nw:8.1f}   ({keep} still pass)")
    print(f"  ALL            {len(picks):4d} symbols  ${tot_old:8.1f} -> ${tot_new:8.1f}")


if __name__ == "__main__":
    main()
