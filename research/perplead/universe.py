"""Which Solana memecoins have liquid perps, and where their on-chain flow trades.

Read-only, public endpoints, stdlib only (runs on macOS python3.9 too). Every venue fails soft.
    python3 research/perplead/universe.py [--out universe.json]

Per coin: Binance / Bybit / Hyperliquid perp (24 h volume, open interest, spread, USD depth within
10/25/50/100 bps of mid), and the token's Solana pools from DexScreener (dex, pool address, liquidity,
24 h volume, txns). The last column, dex/perp, is on-chain 24 h volume over total perp 24 h volume.
"""
import argparse
import json
import sys
import time
import urllib.request

COINS = {  # symbol -> Solana mint; the DexScreener check prints the base symbol it finds, so a wrong mint shows
    "WIF": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",
    "BONK": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
    "POPCAT": "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr",
    "FARTCOIN": "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump",
    "PENGU": "2zMMhcVQEXDtdE6vsFS7S7D5oUodfJHE8vd1gnBouauv",
    "TRUMP": "6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN",
    "MEW": "MEW1gQWJ3nEXg2qgERiKu7FAFj79PHvQVREQUzScPP5",
    "BOME": "ukHH6c7mMyiWCf1b9pnWe25TSpkDDt3H5pQZgZ74J82",
    "GOAT": "CzLSujWBLFsSjncfkh59rUFqvafWcY5tzedWJSuypump",
    "PNUT": "2qEHjDLDLbuBgRYvsxhc5D6uDWAivNFZGan56P1tpump",
    "MOODENG": "ED5nyyWEzpPPiWimP8vYm7sD7TD3LAt3Q3gRTWHzPJBY",
    "AI16Z": "HeLp6NuQkmYB4pYWo2zYs22mESHXPQYzXbB8n4V98jwC",
    "ACT": "GJAFwWjJ3vnTsrQVabjBVK2TYB1YtRCQXRDfDgUnpump",
    "CHILLGUY": "Df6yfrKC8kZE3KNkrHERKzAetSxbrWeniQfyJY4Jpump",
    "SLERF": "7BgBvyjrZX1YKz4oh9mjb8ZScatkkwb8DzFx7LoiVkM3",
    "FWOG": "A8C3xuqscfmyLrte3VmTqrAq8kgMASius9AFNANwpump",
    "ZEREBRO": "8x5VqbHA8D7NkD52uNuS5nnt3PwA8pLD34ymskeSo2Wn",
    "GRIFFAIN": "KENJSUYLASHUMfHyy5o4Hp2FdNqZg1AsUPhfH2kYvEP",
    "MYRO": "HhJpBhRRn4g56VsyLuT8DL5Bv31HkXqsrahTTUCZeZg4",
    "PONKE": "5z3EqYQo9HiCEs3R84RCDMu2n7anpDMxRhdK8PSWmrRC",
    "MELANIA": "FUAfBo2jgks6gB4Z4LfZkqSZgzNucisEHqnNebaRxM1P",
    "VINE": "6AJcP7wuLwmRYLBNbi825wgguaPsWzPBEHcHndpRpump",
    "PUMP": "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn",
    "USELESS": "Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk",
}
PREFIXES = ("1000000", "1000", "k")  # 1000BONKUSDT, kBONK
BANDS = (10, 25, 50, 100)


def get(url, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "research/1.0",
                                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as exc:  # noqa: BLE001
        print(f"  ! {url[:90]}: {exc}", file=sys.stderr)
        return None


def base_of(name):
    for p in PREFIXES:
        if name.startswith(p) and name[len(p):].isupper():
            return name[len(p):], (1_000_000 if p == "1000000" else 1000)
    return name, 1


def book_stats(bids, asks):
    """bids/asks: [(price, qty)] best first. Spread bps and USD depth within each band of mid, per side."""
    if not bids or not asks:
        return None
    bb, ba = bids[0][0], asks[0][0]
    mid = (bb + ba) / 2
    out = {"spread_bps": round((ba - bb) / mid * 1e4, 2)}
    for b in BANDS:
        lo, hi = mid * (1 - b / 1e4), mid * (1 + b / 1e4)
        out[f"bid{b}"] = round(sum(p * q for p, q in bids if p >= lo))
        out[f"ask{b}"] = round(sum(p * q for p, q in asks if p <= hi))
    return out


def binance():
    info = get("https://fapi.binance.com/fapi/v1/exchangeInfo")
    if not info:
        return {}
    tick = {t["symbol"]: t for t in (get("https://fapi.binance.com/fapi/v1/ticker/24hr") or [])}
    out = {}
    for s in info.get("symbols", []):
        if s.get("quoteAsset") != "USDT" or s.get("contractType") != "PERPETUAL" or s.get("status") != "TRADING":
            continue
        base, mult = base_of(s["baseAsset"])
        if base not in COINS:
            continue
        sym = s["symbol"]
        d = get(f"https://fapi.binance.com/fapi/v1/depth?symbol={sym}&limit=1000") or {}
        oi = get(f"https://fapi.binance.com/fapi/v1/openInterest?symbol={sym}") or {}
        t = tick.get(sym, {})
        px = float(t.get("lastPrice") or 0)
        rec = {"symbol": sym, "mult": mult, "vol24": round(float(t.get("quoteVolume") or 0)),
               "oi_usd": round(float(oi.get("openInterest") or 0) * px)}
        rec.update(book_stats([(float(p), float(q)) for p, q in d.get("bids", [])],
                              [(float(p), float(q)) for p, q in d.get("asks", [])]) or {})
        out[base] = rec
        time.sleep(0.1)
    return out


def bybit():
    tick = get("https://api.bybit.com/v5/market/tickers?category=linear")
    if not tick:
        return {}
    out = {}
    for t in tick.get("result", {}).get("list", []):
        sym = t["symbol"]
        if not sym.endswith("USDT"):
            continue
        base, mult = base_of(sym[:-4])
        if base not in COINS:
            continue
        d = (get(f"https://api.bybit.com/v5/market/orderbook?category=linear&symbol={sym}&limit=500") or {}).get(
            "result", {})
        rec = {"symbol": sym, "mult": mult, "vol24": round(float(t.get("turnover24h") or 0)),
               "oi_usd": round(float(t.get("openInterestValue") or 0))}
        rec.update(book_stats([(float(p), float(q)) for p, q in d.get("b", [])],
                              [(float(p), float(q)) for p, q in d.get("a", [])]) or {})
        out[base] = rec
        time.sleep(0.1)
    return out


def hyperliquid():
    meta = get("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
    if not meta:
        return {}
    out = {}
    for asset, ctx in zip(meta[0]["universe"], meta[1]):
        base, mult = base_of(asset["name"])
        if base not in COINS or asset.get("isDelisted"):
            continue
        px = float(ctx.get("markPx") or 0)
        rec = {"symbol": asset["name"], "mult": mult, "vol24": round(float(ctx.get("dayNtlVlm") or 0)),
               "oi_usd": round(float(ctx.get("openInterest") or 0) * px)}
        book = get("https://api.hyperliquid.xyz/info", {"type": "l2Book", "coin": asset["name"]})
        if book:  # 20 levels a side: depth beyond them is not counted
            lv = book["levels"]
            rec.update(book_stats([(float(x["px"]), float(x["sz"])) for x in lv[0]],
                                  [(float(x["px"]), float(x["sz"])) for x in lv[1]]) or {})
        out[base] = rec
        time.sleep(0.1)
    return out


def dex_pools(mint):
    pairs = get(f"https://api.dexscreener.com/token-pairs/v1/solana/{mint}") or []
    pools = []
    for p in pairs:
        if (p.get("baseToken") or {}).get("address") != mint and (p.get("quoteToken") or {}).get("address") != mint:
            continue
        tx = (p.get("txns") or {}).get("h24") or {}
        pools.append({"dex": p.get("dexId"), "labels": p.get("labels"), "pool": p.get("pairAddress"),
                      "base": (p.get("baseToken") or {}).get("symbol"),
                      "quote": (p.get("quoteToken") or {}).get("symbol"),
                      "liq": round((p.get("liquidity") or {}).get("usd") or 0),
                      "vol24": round((p.get("volume") or {}).get("h24") or 0),
                      "txns24": (tx.get("buys") or 0) + (tx.get("sells") or 0)})
    pools.sort(key=lambda x: -x["vol24"])
    return pools


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="universe.json")
    a = ap.parse_args()
    venues = {}
    for name, fn in (("binance", binance), ("bybit", bybit), ("hyperliquid", hyperliquid)):
        print(f"reading {name} ...", file=sys.stderr)
        venues[name] = fn()
    res = {}
    for coin, mint in COINS.items():
        print(f"reading dexscreener {coin} ...", file=sys.stderr)
        res[coin] = {"mint": mint, "perps": {v: venues[v].get(coin) for v in venues if venues[v].get(coin)},
                     "pools": dex_pools(mint)}
        time.sleep(0.25)
    with open(a.out, "w") as f:
        json.dump({"ts": time.time(), "coins": res}, f, indent=1)

    print("\nPERPS (24h vol and OI in $M; spread bps; depth = $k within 25 / 100 bps of mid, bid+ask)")
    print(f"{'coin':9} {'venue':11} {'symbol':15} {'vol24':>8} {'OI':>7} {'sprd':>6} {'d25':>8} {'d100':>8}")
    for coin, r in res.items():
        for v, p in r["perps"].items():
            d25 = (p.get("bid25", 0) + p.get("ask25", 0)) / 1e3
            d100 = (p.get("bid100", 0) + p.get("ask100", 0)) / 1e3
            print(f"{coin:9} {v:11} {p['symbol']:15} {p['vol24']/1e6:8.1f} {p['oi_usd']/1e6:7.1f} "
                  f"{p.get('spread_bps', float('nan')):6.2f} {d25:8.0f} {d100:8.0f}")
    print("\nSOLANA POOLS (top 3 by 24h volume; $M) and dex/perp volume ratio")
    for coin, r in res.items():
        pools = r["pools"]
        dexvol = sum(p["vol24"] for p in pools)
        perpvol = sum(p["vol24"] for p in r["perps"].values())
        sym = pools[0]["base"] if pools else "?"
        ratio = f"{dexvol / perpvol:.3f}" if perpvol else "no perp"
        print(f"{coin:9} found={sym:10} dex24={dexvol/1e6:7.1f} perp24={perpvol/1e6:8.1f} dex/perp={ratio}")
        for p in pools[:3]:
            print(f"    {p['dex']:12} {str(p['labels'] or ''):14} {p['pool']:44} {p['quote']:5} "
                  f"liq={p['liq']/1e6:6.2f} vol={p['vol24']/1e6:6.2f} tx={p['txns24']}")
    print(f"\nwrote {a.out}")


if __name__ == "__main__":
    main()
