"""On-chain borrow supply for the carry / spot-rich coins (READ ONLY, public DefiLlama endpoints, no key; Mac).

12-14 Jerome: find every place the carry book's and the spot-rich trade's coins could be borrowed. CEX margin pools
were empty when it mattered (12-08 Binance pool 0 on every winner, 12-12 Bybit ~$160-185/coin, Gate none), so this
asks the on-chain side: which lending markets (Aave, Compound, Euler, Morpho, Silo, Fluid, Dolomite, Venus, Kamino,
MarginFi, Save/Solend, ...) list these tokens at all, and how much is there.

    python research/carry/lendscan.py [--out ~/lendscan] [--coins MEME,VANA,...] [--min-usd 1000]

Sources: yields.llama.fi/pools (every pool: chain, project, symbol, tvlUsd, apyBase) and api.llama.fi/protocols
(category, to keep lending protocols only). yields.llama.fi/lendBorrow (supply, borrow, borrowable flag, borrow
APY) is tried too; DefiLlama has listed it as a paid endpoint, so if it doesn't answer the borrow columns stay '-'.
DefiLlama's meaning of tvlUsd for lending pools (total supplied vs supplied minus borrowed) is not confirmed here:
read it as an upper bound on what could be borrowed. Raw replies saved in OUT (llama_pools.json etc., atomic writes);
a rerun reuses them unless --refresh.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

POOLS = "https://yields.llama.fi/pools"
LENDBORROW = "https://yields.llama.fi/lendBorrow"
PROTOCOLS = "https://api.llama.fi/protocols"
# carry book coins (12-04..12-12 paper trades / passes) + spot-rich gap winners (basisrev 12-08) + 12-12 scan finds
OURS = ("MEME,VANA,ZETA,STABLE,MMT,HNT,MOVE,BARD,EUL,BIGTIME,THE,ERA,BERA,ACE,BLUR,EVAA,INIT,HAEDAL,BTW,SIREN,GUA,"
        "DRIFT,ESPORTS,QNT,ONDO")
LEND_CATS = {"Lending", "CDP", "NFT Lending", "Uncollateralized Lending", "RWA Lending"}


def get(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=90) as r:
            return json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        print(f"  {url} failed: {type(e).__name__} {str(e)[:80]}", flush=True)
        return None


def cached(out, name, url, refresh):
    path = os.path.join(out, name)
    if os.path.exists(path) and not refresh:
        return json.load(open(path))
    j = get(url)
    if j is not None:
        with open(path + ".tmp", "w") as fh:
            json.dump(j, fh)
        os.replace(path + ".tmp", path)
    return j


def sym_match(coin, sym):
    """Exact token symbol, or its wrapped form (WBERA); LP pairs like MEME-WETH don't count."""
    return (sym or "").upper() in (coin, "W" + coin)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--out", default=os.path.expanduser("~/lendscan"))
    p.add_argument("--coins", default=OURS)
    p.add_argument("--min-usd", type=float, default=0)
    p.add_argument("--refresh", action="store_true")
    a = p.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    coins = [c.strip().upper() for c in a.coins.split(",") if c.strip()]

    pools = (cached(a.out, "llama_pools.json", POOLS, a.refresh) or {}).get("data") or []
    protos = cached(a.out, "llama_protocols.json", PROTOCOLS, a.refresh) or []
    lb = cached(a.out, "llama_lendborrow.json", LENDBORROW, a.refresh)
    lb = {x.get("pool"): x for x in lb} if isinstance(lb, list) else {}
    cat = {}
    for x in protos if isinstance(protos, list) else []:
        for k in (x.get("slug"), (x.get("name") or "").lower().replace(" ", "-")):
            if k:
                cat[k] = x.get("category")
    print(f"pools {len(pools)}, protocols {len(cat)}, lendBorrow rows {len(lb)}"
          + ("" if lb else " (no answer: borrow columns '-')"))

    def is_lend(x):
        pj = x.get("project") or ""
        return cat.get(pj) in LEND_CATS or x.get("pool") in lb

    lend = [x for x in pools if is_lend(x)]
    print(f"lending pools {len(lend)} on {len({x.get('chain') for x in lend})} chains\n")
    print(f"{'coin':8s} {'pools':>5s} {'supply $ (tvlUsd)':>18s} {'borrowed $':>12s} {'borrow apy':>10s}  where (chain/project: $)")
    found = {}
    for c in coins:
        hits = [x for x in lend if sym_match(c, x.get("symbol")) and (x.get("tvlUsd") or 0) >= a.min_usd]
        found[c] = hits
        sup = sum(x.get("tvlUsd") or 0 for x in hits)
        bor = [lb[x["pool"]].get("totalBorrowUsd") for x in hits if x.get("pool") in lb]
        bor = sum(b or 0 for b in bor) if bor else None
        apy = [lb[x["pool"]].get("apyBaseBorrow") for x in hits if x.get("pool") in lb and lb[x["pool"]].get("apyBaseBorrow")]
        where = ", ".join(f"{x.get('chain')}/{x.get('project')}: {x.get('tvlUsd') or 0:,.0f}"
                          + ("" if x.get("pool") not in lb or lb[x["pool"]].get("borrowable") is not False else " (not borrowable)")
                          for x in sorted(hits, key=lambda x: -(x.get("tvlUsd") or 0))[:5])
        print(f"{c:8s} {len(hits):5d} {sup:18,.0f} {('-' if bor is None else f'{bor:,.0f}'):>12s} "
              f"{('-' if not apy else f'{max(apy):.1f}%'):>10s}  {where or '-'}")
    with open(os.path.join(a.out, "found.json.tmp"), "w") as fh:
        json.dump(found, fh)
    os.replace(os.path.join(a.out, "found.json.tmp"), os.path.join(a.out, "found.json"))
    print("\nLENDSCAN DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
