"""Step 1 of the CoinGecko listing study: do hand-made pumpswap tokens ever get a CoinGecko listing?

Free, stdlib, runs on the Mac (the sandbox can't reach CoinGecko). Two parts:

1. Pull CoinGecko's full coin list with contract addresses (GET /coins/list?include_platform=true, one call,
   public API, no key needed) and intersect its Solana addresses with the token mints of the hand-made pools in
   our flows files (every file is hand-made only: mints ending 'pump' are dropped as graduations).
2. For each matched coin, read its CoinGecko price history (/coins/{id}/market_chart?days=365) and take the first
   point as the listing time (CoinGecko only stores prices from when a coin is activated; this is a proxy, the
   exact activated_at is paid-only and covers just the latest 200 listings). Prints pool creation -> listing lag.

CoinGecko (coingecko.com, a curated list that needs an application and review) is NOT GeckoTerminal (which shows
every pool automatically, including all of ours). This script is about CoinGecko only.

Usage:
  python3 research/cglisting/overlap.py --flows ./ourflows-ABC-cov.jsonl ./ourflows-lut.jsonl ./ourflows.jsonl \
      ./ourflows-full.jsonl ./flows-cache.jsonl [--max-charts 60] [--out cg_overlap.json]
Optional: CG_DEMO_KEY in env (free demo key) raises the rate limit; never pass it on the command line.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = "https://api.coingecko.com/api/v3"
MINT_RE = re.compile(r'"token_mint"\s*:\s*"([1-9A-HJ-NP-Za-km-z]{32,44})"')
CT_RE = re.compile(r'"create_ts"\s*:\s*([0-9.]+)')


def get(path, tries=5):
    url = API + path
    hdr = {"accept": "application/json", "user-agent": "research-script"}
    if os.environ.get("CG_DEMO_KEY"):
        hdr["x-cg-demo-api-key"] = os.environ["CG_DEMO_KEY"]
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(30 * (i + 1))
                continue
            if e.code == 404:
                return None
            print(f"  http {e.code} on {path}", flush=True)
            time.sleep(5)
        except Exception as e:  # network blips
            print(f"  error {e!r} on {path}", flush=True)
            time.sleep(5)
    return None


def read_mints(paths):
    """{mint: (create_ts, file)} from the start of each line (no full JSON parse: lines can be MBs)."""
    out, per = {}, []
    for p in paths:
        n = new = 0
        with open(p, "r", errors="replace") as fh:
            for line in fh:
                head = line[:4000]
                m = MINT_RE.search(head) or MINT_RE.search(line)
                if not m:
                    continue
                mint = m.group(1)
                if mint.endswith("pump"):
                    continue
                n += 1
                if mint not in out:
                    c = CT_RE.search(head) or CT_RE.search(line)
                    out[mint] = (float(c.group(1)) if c else 0.0, os.path.basename(p))
                    new += 1
        per.append((p, n, new))
    return out, per


def solana_coins(coins):
    """{solana address: coin} from /coins/list?include_platform=true."""
    out = {}
    for c in coins or []:
        addr = (c.get("platforms") or {}).get("solana")
        if addr:
            out[addr.strip()] = c
    return out


def fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) if ts else "?"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--max-charts", type=int, default=60)
    ap.add_argument("--out", default="cg_overlap.json")
    ap.add_argument("--coins-cache", default="cg_coins.json")
    a = ap.parse_args(argv)

    mints, per = read_mints(a.flows)
    for p, n, new in per:
        print(f"flows {p}: {n} hand-made pools, {new} new mints")
    print(f"hand-made mints total: {len(mints)}")
    cts = [v[0] for v in mints.values() if v[0] > 1.6e9]
    if cts:
        print(f"pool creation range: {fmt_ts(min(cts))} .. {fmt_ts(max(cts))} UTC")

    if os.path.exists(a.coins_cache) and time.time() - os.path.getmtime(a.coins_cache) < 6 * 3600:
        coins = json.load(open(a.coins_cache))
    else:
        coins = get("/coins/list?include_platform=true")
        if not coins:
            print("could not fetch /coins/list (blocked or rate limited); try again in a minute")
            return 1
        json.dump(coins, open(a.coins_cache, "w"))
    sol = solana_coins(coins)
    print(f"CoinGecko coins: {len(coins)}, with a Solana address: {len(sol)}")

    hits = [(m, mints[m], sol[m]) for m in mints if m in sol]
    print(f"\nHAND-MADE MINTS LISTED ON COINGECKO: {len(hits)} of {len(mints)} "
          f"({100.0 * len(hits) / max(1, len(mints)):.3f}%)")
    rows = []
    for i, (mint, (ct, src), coin) in enumerate(sorted(hits, key=lambda h: h[1][0])):
        first = None
        if i < a.max_charts:
            ch = get(f"/coins/{coin['id']}/market_chart?vs_currency=usd&days=365")
            pts = (ch or {}).get("prices") or []
            first = pts[0][0] / 1000.0 if pts else None
            time.sleep(2.5 if os.environ.get("CG_DEMO_KEY") else 13)
        lag_h = (first - ct) / 3600.0 if first and ct > 1.6e9 else None
        rows.append({"mint": mint, "id": coin["id"], "symbol": coin.get("symbol"), "pool_create_ts": ct,
                     "cg_first_price_ts": first, "lag_h": lag_h, "file": src})
        print(f"  {coin.get('symbol','?')[:12]:12s} {coin['id'][:28]:28s} pool {fmt_ts(ct)}  cg first {fmt_ts(first)}"
              f"  lag {'%.1f h' % lag_h if lag_h is not None else '?'}  [{src}]", flush=True)
    lags = sorted(r["lag_h"] for r in rows if r["lag_h"] is not None)
    if lags:
        print(f"\nlag pool creation -> CoinGecko first price: n {len(lags)}, min {lags[0]:.1f} h, "
              f"median {lags[len(lags)//2]:.1f} h, max {lags[-1]:.1f} h")
        print(f"  listed within 1 h: {sum(1 for x in lags if x <= 1)}, 6 h: {sum(1 for x in lags if x <= 6)}, "
              f"24 h: {sum(1 for x in lags if x <= 24)}")
    json.dump(rows, open(a.out, "w"), indent=1)
    print(f"\nwrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
