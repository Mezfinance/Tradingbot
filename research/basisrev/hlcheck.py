"""Hyperliquid check for the spot-rich gap trade (READ ONLY, public endpoints, no key; run on the Mac).

Questions (12-13, Jerome): could Hyperliquid host the perp-spot gap trade (spot rich: borrow + sell spot, long perp)?
  1. Which of our past spot-rich coins have an HL spot market at all?
  2. On HL's own spot coins that also have an HL perp: how often is spot >= 3% / 5% above (or below) the perp,
     now, over ~200 days of 1h candles and ~17 days of 5m candles, and how much spot volume trades then?
  3. What can be borrowed on HyperEVM lending markets (DefiLlama yields API) for those coins?
HyperCore's own lending only lends USDC/USDT against HYPE/BTC (launched 2026-09-18), so it can't short an alt.

    python research/basisrev/hlcheck.py [--out ~/hlcheck] [--coins EUL,VANA,...]
Checkpoints every candle fetch in OUT/candles/ (a rerun skips them). Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request

API = "https://api.hyperliquid.xyz/info"
LLAMA = "https://yields.llama.fi/pools"
OURS = "EUL,VANA,MEME,BIGTIME,THE,MOVE,ZETA,ERA,BERA,ACE,BLUR,EVAA,QNT,ONDO,INIT,BTW"
HL_CHAINS = {"Hyperliquid L1", "Hyperliquid", "HyperEVM", "Hyperevm"}


def post(body, tries=4):
    data = json.dumps(body).encode()
    for k in range(tries):
        try:
            req = urllib.request.Request(API, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa: BLE001
            if k == tries - 1:
                print(f"  request failed {body.get('type')}: {type(e).__name__}", flush=True)
                return None
            time.sleep(1.5 * (k + 1))


def get(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as r:
            return json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        print(f"  {url} failed: {type(e).__name__}", flush=True)
        return None


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def perp_for(base, perps):
    """spot token name -> (perp name, multiplier) or None. Unit tokens are U-prefixed (UBTC -> BTC)."""
    for cand, mult in ((base, 1), (base[1:] if base.startswith("U") and len(base) > 2 else None, 1), ("k" + base, 1000)):
        if cand and cand in perps:
            return cand, mult
    return None


def pairs_from(spot_meta, spot_ctx, perp_meta, perp_ctx):
    tokens = {t["index"]: t["name"] for t in spot_meta.get("tokens", [])}
    perps = {}
    for u, c in zip(perp_meta.get("universe", []), perp_ctx):
        if not u.get("isDelisted"):
            perps[u["name"]] = c
    out = []
    for u, c in zip(spot_meta.get("universe", []), spot_ctx):
        toks = u.get("tokens") or []
        if len(toks) != 2 or tokens.get(toks[1]) not in ("USDC", "USDT0", "USDH", "USDE"):
            continue
        base = tokens.get(toks[0], "?")
        m = perp_for(base, perps)
        sm = float(c.get("midPx") or c.get("markPx") or 0)
        rec = {"spot": u["name"], "base": base, "quote": tokens.get(toks[1]), "spot_mid": sm,
               "spot_vol": float(c.get("dayNtlVlm") or 0)}
        if m:
            pn, mult = m
            pc = perps[pn]
            pm = float(pc.get("midPx") or pc.get("markPx") or 0) / mult
            rec.update(perp=pn, mult=mult, perp_mid=pm, funding_h=float(pc.get("funding") or 0),
                       perp_vol=float(pc.get("dayNtlVlm") or 0), gap=(sm / pm - 1) if sm and pm else None)
        out.append(rec)
    return out


def candles(coin, interval, start_ms, end_ms, cdir):
    path = os.path.join(cdir, f"{coin.replace('/', '_').replace('@', 'at')}_{interval}.json")
    if os.path.exists(path):
        return json.load(open(path))
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
                                                   "startTime": start_ms, "endTime": end_ms}}) or []
    rows = [[int(r["t"]), float(r["c"]), float(r.get("v") or 0)] for r in rows if isinstance(r, dict)]
    save(path, rows)
    return rows


def gap_stats(sp, pp, mult, interval_min):
    pmap = {t: c / mult for t, c, _ in pp}
    g = []
    for t, c, v in sp:
        p = pmap.get(t)
        if p and c:
            g.append((t, c / p - 1, v * c))
    if not g:
        return None
    gs = sorted(x for _, x, _ in g)
    n = len(gs)
    above3 = [x for x in g if x[1] >= 0.03]
    above5 = [x for x in g if x[1] >= 0.05]
    below3 = [x for x in g if x[1] <= -0.03]
    return {"n": n, "days": n * interval_min / 1440, "p1": gs[int(0.01 * (n - 1))], "med": gs[n // 2],
            "p99": gs[int(0.99 * (n - 1))], "max": gs[-1], "min": gs[0],
            "a3": len(above3), "a5": len(above5), "b3": len(below3),
            "a3_vol_med": sorted(v for *_, v in above3)[len(above3) // 2] if above3 else 0.0,
            "a3_last": max((t for t, *_ in above3), default=None)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.expanduser("~/hlcheck"))
    ap.add_argument("--coins", default=OURS)
    ap.add_argument("--min-spot-vol", type=float, default=10_000, help="history only for spot pairs >= this $/day")
    a = ap.parse_args()
    os.makedirs(os.path.join(a.out, "candles"), exist_ok=True)
    ours = [c.strip().upper() for c in a.coins.split(",") if c.strip()]

    sm = post({"type": "spotMetaAndAssetCtxs"})
    pm = post({"type": "metaAndAssetCtxs"})
    if not sm or not pm:
        sys.exit("Hyperliquid info API unreachable")
    pairs = pairs_from(sm[0], sm[1], pm[0], pm[1])
    save(os.path.join(a.out, "pairs.json"), pairs)
    spot_bases = {p["base"] for p in pairs}
    perp_names = {u["name"] for u in pm[0].get("universe", []) if not u.get("isDelisted")}
    print(f"HL spot pairs vs stablecoins: {len(pairs)}, with an HL perp: {sum(1 for p in pairs if p.get('perp'))}, "
          f"HL perps: {len(perp_names)}")

    print("\n== 1. our past spot-rich coins on Hyperliquid ==")
    print(f"{'coin':8s} {'HL spot':9s} {'HL perp':8s} {'spot $/day':>12s}")
    for c in ours:
        hits = [p for p in pairs if p["base"] in (c, "U" + c)]
        sv = sum(p["spot_vol"] for p in hits)
        print(f"{c:8s} {('yes ' + hits[0]['spot']) if hits else 'no':9s} {'yes' if c in perp_names or 'k' + c in perp_names else 'no':8s} "
              f"{(f'{sv:12,.0f}' if hits else f'{chr(45):>12s}')}")

    print("\n== 2a. HL spot vs HL perp now (spot mid / perp mid - 1), pairs with both ==")
    both = sorted((p for p in pairs if p.get("gap") is not None), key=lambda p: -p["spot_vol"])
    print(f"{'spot':10s} {'base':8s} {'perp':8s} {'gap now':>8s} {'fund/h':>8s} {'spot $/d':>12s} {'perp $/d':>14s}")
    for p in both:
        print(f"{p['spot']:10s} {p['base']:8s} {p['perp']:8s} {p['gap'] * 100:7.2f}% {p['funding_h'] * 100:7.4f}% "
              f"{p['spot_vol']:12,.0f} {p['perp_vol']:14,.0f}")

    now = int(time.time() * 1000)
    print(f"\n== 2b. history: spot close / perp close - 1 (pairs with spot >= ${a.min_spot_vol:,.0f}/day) ==")
    print(f"{'spot':10s} {'base':8s} {'tf':3s} {'days':>5s} {'p1':>7s} {'med':>7s} {'p99':>7s} {'max':>7s} "
          f"{'>=3%':>5s} {'>=5%':>5s} {'<=-3%':>6s} {'spot $ in >=3% bars':>20s} {'last >=3% UTC':>14s}")
    hist = {}
    for p in both:
        if p["spot_vol"] < a.min_spot_vol:
            continue
        for tf, mins, span in (("1h", 60, 200 * 86400_000), ("5m", 5, 17 * 86400_000)):
            sp = candles(p["spot"], tf, now - span, now, os.path.join(a.out, "candles"))
            pp = candles(p["perp"], tf, now - span, now, os.path.join(a.out, "candles"))
            st = gap_stats(sp, pp, p["mult"], mins)
            if not st:
                continue
            hist[f"{p['spot']}|{tf}"] = st
            last = time.strftime("%m-%d %H:%M", time.gmtime(st["a3_last"] / 1000)) if st["a3_last"] else "-"
            print(f"{p['spot']:10s} {p['base']:8s} {tf:3s} {st['days']:5.0f} {st['p1'] * 100:6.2f}% {st['med'] * 100:6.2f}% "
                  f"{st['p99'] * 100:6.2f}% {st['max'] * 100:6.2f}% {st['a3']:5d} {st['a5']:5d} {st['b3']:6d} "
                  f"{st['a3_vol_med']:20,.0f} {last:>14s}", flush=True)
    save(os.path.join(a.out, "hist.json"), hist)

    print("\n== 3. HyperEVM / Hyperliquid lending pools (DefiLlama yields) ==")
    ly = get(LLAMA)
    rows = [x for x in (ly or {}).get("data", []) if x.get("chain") in HL_CHAINS]
    save(os.path.join(a.out, "llama_hl.json"), rows)
    lend = [x for x in rows if (x.get("totalBorrowUsd") is not None) or "lend" in (x.get("project") or "")
            or (x.get("project") or "").split("-")[0] in ("felix", "hypurrfi", "hyperlend", "hyperdrive", "morpho")]
    bases = {}
    for x in lend:
        bases.setdefault(x.get("symbol", "?").upper(), []).append(x)
    print(f"Hyperliquid-chain pools {len(rows)}, lending-like {len(lend)}, assets: "
          f"{', '.join(sorted(bases)[:60])}{' ...' if len(bases) > 60 else ''}")
    print(f"{'coin':8s} {'lending pools':>13s} {'supplied $':>14s} {'borrowed $':>14s}  projects")
    for c in ours:
        hits = [x for s, xs in bases.items() if c in s.replace("-", " ").split() or s in (c, "U" + c) for x in xs]
        sup = sum((x.get("totalSupplyUsd") or x.get("tvlUsd") or 0) for x in hits)
        bor = sum((x.get("totalBorrowUsd") or 0) for x in hits)
        print(f"{c:8s} {len(hits):13d} {sup:14,.0f} {bor:14,.0f}  {', '.join(sorted({x.get('project', '?') for x in hits})) or '-'}")
    print("\nHLCHECK DONE")


if __name__ == "__main__":
    main()
