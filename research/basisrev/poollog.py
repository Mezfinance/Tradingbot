"""Binance margin lend-pool logger vs spot premiums (READ ONLY, Jerome's own key, run on his Mac).

Question (12-08): when Binance spot trades >= 3-5% above the same coin's perp on Bybit / Gate / MEXC, is there
anything in Binance's lendable pool to borrow and sell? binborrow.py found pool 0 on every past winner, but future
spikes on other coins might have supply. Every --every seconds (default 300) this logs, for every Binance margin coin:
  - Binance spot bid/ask (public bookTicker)
  - Bybit / Gate / MEXC USDT perp bid/ask (public bulk tickers; 1000X-style contracts divided back to one coin)
  - executable premium per perp venue = spot bid / perp ask - 1 (sell spot, buy perp)
  - Binance platform lendable pool (available-inventory, one signed call for all coins), borrowable flag (allAssets,
    hourly) and next hourly rate x 24 (only for coins with a premium >= --rate-min)
Rows are written only for coins whose best premium is >= --log-min (default 1%); every round writes a header line.

    read -rs BINANCE_KEY && read -rs BINANCE_SECRET && export BINANCE_KEY BINANCE_SECRET
    python research/basisrev/poollog.py once                      # one round, prints matches + top premiums
    nohup caffeinate -i python research/basisrev/poollog.py run --hours 48 > ~/poollog.log 2>&1 &
    python research/basisrev/poollog.py summary [--log ~/poollog.jsonl] [--trade 2000]

Places no orders and never borrows. Stdlib only (Python 3.9+). Premiums >= --level (25%) are counted apart as LEVEL
(same ticker, different coin or units), never as opportunities.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from binborrow import _OFF, call, fnum  # noqa: E402

VENUES = ("bybit", "gate", "mexc")
PREFIX = re.compile(r"^(1000000|100000|10000|1000|100)([A-Z].*)$")
HDR = {"User-Agent": "Mozilla/5.0"}


def get(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=HDR), timeout=20) as r:
            return json.loads(r.read().decode())
    except Exception:  # noqa: BLE001
        return None


def perp_bybit():
    d = get("https://api.bybit.com/v5/market/tickers?category=linear") or {}
    out = {}
    for x in ((d.get("result") or {}).get("list") or []):
        s = x.get("symbol", "")
        if s.endswith("USDT"):
            out[s[:-4]] = (fnum(x.get("bid1Price")), fnum(x.get("ask1Price")), fnum(x.get("lastPrice")))
    return out


def perp_gate():
    out = {}
    for x in get("https://api.gateio.ws/api/v4/futures/usdt/tickers") or []:
        s = x.get("contract", "")
        if s.endswith("_USDT"):
            out[s[:-5]] = (fnum(x.get("highest_bid")), fnum(x.get("lowest_ask")), fnum(x.get("last")))
    return out


def perp_mexc():
    d = get("https://contract.mexc.com/api/v1/contract/ticker") or {}
    out = {}
    for x in d.get("data") or []:
        s = x.get("symbol", "")
        if s.endswith("_USDT"):
            out[s[:-5]] = (fnum(x.get("bid1")), fnum(x.get("ask1")), fnum(x.get("lastPrice")))
    return out


FETCH = {"bybit": perp_bybit, "gate": perp_gate, "mexc": perp_mexc}


def map_perps(raw, spot_bases):
    """perp base -> (spot base, multiplier). Exact base wins; else strip a 1000-style prefix."""
    out = {}
    for b, (bid, ask, last) in raw.items():
        if b in spot_bases:
            out[b] = (bid, ask, last, 1)
            continue
        m = PREFIX.match(b)
        if m and m.group(2) in spot_bases and m.group(2) not in out:
            out[m.group(2)] = (bid, ask, last, int(m.group(1)))
    return out


def one_round(key, secret, state, a):
    t = int(time.time())
    bt = get("https://api.binance.com/api/v3/ticker/bookTicker") or []
    spot = {}
    for x in bt:
        s = x.get("symbol", "")
        if s.endswith("USDT"):
            b, k = fnum(x.get("bidPrice")), fnum(x.get("askPrice"))
            if b and k:
                spot[s[:-4]] = (b, k)
    if not state.get("assets") or t - state.get("assets_t", 0) > 3600:
        al, err = call("/sapi/v1/margin/allAssets", signed=False, key=key)
        if al:
            state["assets"] = {x.get("assetName"): bool(x.get("isBorrowable")) for x in al if isinstance(x, dict)}
            state["assets_t"] = t
    margin = state.get("assets") or {}
    bases = {c for c in margin if c in spot}
    perps = {v: map_perps(FETCH[v](), bases) for v in VENUES}
    inv, err = call("/sapi/v1/margin/available-inventory", {"type": "MARGIN"}, key=key, secret=secret)
    pool = {c: fnum(v) for c, v in ((inv or {}).get("assets") or {}).items()}
    rows = []
    for c in sorted(bases):
        sb, sa = spot[c]
        prem, px = {}, {}
        for v in VENUES:
            p = perps[v].get(c)
            if not p:
                continue
            bid, ask, last, mult = p
            ask = ask or last
            if not ask:
                continue
            ask /= mult
            px[v] = [round((bid or last or 0) / mult, 10), round(ask, 10)]
            prem[v] = sb / ask - 1
        if not prem:
            continue
        bv = max(prem, key=prem.get)
        if prem[bv] < a.log_min:
            continue
        pl = pool.get(c)
        rows.append({"c": c, "sb": sb, "sa": sa, "p": px, "prem": {v: round(x, 5) for v, x in prem.items()},
                     "best": round(prem[bv], 5), "bv": bv, "pool": pl,
                     "pool_usd": round(pl * sb, 2) if pl is not None else None, "brw": margin.get(c)})
    need = [r["c"] for r in rows if a.rate_min <= r["best"] < a.level]
    rates = {}
    for i in range(0, len(need), 20):
        nh, _ = call("/sapi/v1/margin/next-hourly-interest-rate",
                     {"assets": ",".join(need[i:i + 20]), "isIsolated": "FALSE"}, key=key, secret=secret)
        for x in nh or []:
            if isinstance(x, dict) and fnum(x.get("nextHourlyInterestRate")) is not None:
                rates[x.get("asset")] = fnum(x["nextHourlyInterestRate"]) * 24
    for r in rows:
        if r["c"] in rates:
            r["rate_d"] = rates[r["c"]]
    head = {"t": t, "hdr": 1, "spot": len(spot), "margin": len(margin), "coins": len(bases),
            "perps": {v: len(perps[v]) for v in VENUES}, "pool_ok": bool(pool), "pool_err": err[:60] if err else "",
            "pool_pos": sum(1 for c in bases if (pool.get(c) or 0) > 0), "rows": len(rows)}
    return head, rows


def keys():
    key = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("BINANCE_KEY", ""))
    secret = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("BINANCE_SECRET", ""))
    if not key or not secret:
        sys.exit("set BINANCE_KEY and BINANCE_SECRET in the environment first (read -rs ...), never on the command line")
    ok, err = call("/sapi/v1/margin/allAssets", signed=False, key=key)
    if not ok:
        sys.exit(f"key check failed: {err}. Nothing else was called.")
    st, _ = call("/api/v3/time", signed=False)
    if st:
        _OFF[0] = int(st["serverTime"]) - int(time.time() * 1000)
    return key, secret


def fmt_head(h):
    return (f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(h['t']))} UTC coins {h['coins']} perps "
            + " ".join(f"{v} {n}" for v, n in h["perps"].items())
            + f" pool {'ok' if h['pool_ok'] else 'FAIL ' + h['pool_err']} (>0 on {h['pool_pos']}) rows {h['rows']}")


def cmd_once(a):
    key, secret = keys()
    h, rows = one_round(key, secret, {}, a)
    print(fmt_head(h))
    print(f"\n{'coin':10s} {'best':>8s} {'venue':6s} {'pool':>14s} {'pool $':>12s} {'brw':5s} {'rate/d':>8s}")
    for r in sorted(rows, key=lambda r: -r["best"])[:15]:
        pool = f"{r['pool']:14,.1f}" if r["pool"] is not None else f"{'-':>14s}"
        pusd = f"{r['pool_usd']:12,.0f}" if r["pool_usd"] is not None else f"{'-':>12s}"
        rate = f"{r['rate_d'] * 100:7.3f}%" if "rate_d" in r else f"{'-':>8s}"
        print(f"{r['c']:10s} {r['best'] * 100:7.2f}% {r['bv']:6s} {pool} {pusd} {str(r['brw'])[:5]:5s} {rate}")
    print("ROUND OK" if h["pool_ok"] and all(h["perps"].values()) else "ROUND INCOMPLETE (see counts above)")


def cmd_run(a):
    key, secret = keys()
    out = os.path.expanduser(a.out)
    state, end = {}, time.time() + a.hours * 3600
    print(f"logging to {out} every {a.every}s for {a.hours} h", flush=True)
    while time.time() < end:
        t0 = time.time()
        try:
            h, rows = one_round(key, secret, state, a)
            with open(out, "a") as fh:
                fh.write(json.dumps(h) + "\n")
                for r in rows:
                    r["t"] = h["t"]
                    fh.write(json.dumps(r) + "\n")
            print(fmt_head(h), flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"round error {type(e).__name__}", flush=True)
        time.sleep(max(5.0, a.every - (time.time() - t0)))
    print("RUN DONE", flush=True)


def summarise(path, trade=2000.0, level=0.25, every=300, xs=(0.01, 0.02, 0.03, 0.05, 0.10)):
    heads, rows = [], []
    with open(os.path.expanduser(path)) as fh:
        for ln in fh:
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            (heads if d.get("hdr") else rows).append(d)
    lines = []
    if not heads:
        return "no rounds logged yet"
    span = (heads[-1]["t"] - heads[0]["t"]) / 3600
    lines.append(f"rounds {len(heads)} over {span:.1f} h, pool ok in {sum(h['pool_ok'] for h in heads)}, "
                 f"coins {heads[-1]['coins']}, pool > 0 on {heads[-1]['pool_pos']} coins (last round)")
    lvl = [r for r in rows if r["best"] >= level]
    lines.append(f"LEVEL (premium >= {level:.0%}, same ticker different coin/units, left out): "
                 f"{len(lvl)} rows, coins {', '.join(sorted({r['c'] for r in lvl})[:12]) or '-'}")
    gap = every * 2.5
    lines.append(f"\n{'spot >= X above a perp':24s} {'coin-rounds':>11s} {'coins':>6s} {'episodes':>9s} "
                 f"{'pool>=$' + format(int(trade), ','):>12s} {'at start':>9s} {'any time':>9s} {'not brw':>8s} {'med rate/d':>10s}")
    detail = None
    for x in xs:
        rs = sorted((r for r in rows if x <= r["best"] < level), key=lambda r: (r["c"], r["t"]))
        eps, cur = [], None
        for r in rs:
            if cur and cur[-1]["c"] == r["c"] and r["t"] - cur[-1]["t"] <= gap:
                cur.append(r)
            else:
                cur = [r]
                eps.append(cur)
        ok_rounds = sum(1 for r in rs if (r.get("pool_usd") or 0) >= trade)
        ok_start = sum(1 for e in eps if (e[0].get("pool_usd") or 0) >= trade)
        ok_any = sum(1 for e in eps if any((r.get("pool_usd") or 0) >= trade for r in e))
        nb = sum(1 for e in eps if e[0].get("brw") is False)
        rt = sorted(r["rate_d"] for r in rs if r.get("rate_d") is not None)

        def sh(k, n):
            return f"{k}/{n} {k / n:.0%}" if n else "-"
        lines.append(f"{'>= ' + format(x, '.0%'):24s} {len(rs):11d} {len({r['c'] for r in rs}):6d} {len(eps):9d} "
                     f"{sh(ok_rounds, len(rs)):>12s} {sh(ok_start, len(eps)):>9s} {sh(ok_any, len(eps)):>9s} "
                     f"{nb:8d} {(f'{rt[len(rt) // 2] * 100:.3f}%' if rt else '-'):>10s}")
        if abs(x - 0.03) < 1e-9:
            detail = eps
    if detail:
        lines.append(f"\nepisodes at >= 3% (spot bid over the best perp ask), longest first:")
        lines.append(f"{'coin':10s} {'start UTC':16s} {'min':>5s} {'max prem':>8s} {'venue':6s} {'pool $ start':>12s} "
                     f"{'pool $ max':>11s} {'brw':5s} {'rate/d':>8s}")
        for e in sorted(detail, key=lambda e: -len(e))[:40]:
            mx = max(e, key=lambda r: r["best"])
            pu = [r.get("pool_usd") or 0 for r in e]
            rt = [r["rate_d"] for r in e if r.get("rate_d") is not None]
            lines.append(f"{e[0]['c']:10s} {time.strftime('%m-%d %H:%M', time.gmtime(e[0]['t'])):16s} "
                         f"{(e[-1]['t'] - e[0]['t']) // 60 + every // 60:5d} {mx['best'] * 100:7.2f}% {mx['bv']:6s} "
                         f"{pu[0]:12,.0f} {max(pu):11,.0f} {str(e[0].get('brw'))[:5]:5s} "
                         f"{(f'{max(rt) * 100:.3f}%' if rt else '-'):>8s}")
    lines.append(f"\nANSWER: with spot >= 3% above a Bybit/Gate/MEXC perp, the Binance pool held >= ${trade:,.0f} at the "
                 f"start of the episodes shown in the 'at start' column (any time = at some point during the episode).")
    lines.append("SUMMARY DONE")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    for n in ("once", "run"):
        p = sp.add_parser(n)
        p.add_argument("--log-min", type=float, default=0.01, help="write coins whose best premium >= this")
        p.add_argument("--rate-min", type=float, default=0.02, help="fetch borrow rate for coins with premium >= this")
        p.add_argument("--level", type=float, default=0.25)
        if n == "run":
            p.add_argument("--out", default="~/poollog.jsonl")
            p.add_argument("--every", type=int, default=300)
            p.add_argument("--hours", type=float, default=48)
    p = sp.add_parser("summary")
    p.add_argument("--log", default="~/poollog.jsonl")
    p.add_argument("--trade", type=float, default=2000)
    p.add_argument("--level", type=float, default=0.25)
    p.add_argument("--every", type=int, default=300)
    a = ap.parse_args()
    if a.cmd == "once":
        cmd_once(a)
    elif a.cmd == "run":
        cmd_run(a)
    else:
        print(summarise(a.log, a.trade, a.level, a.every))


if __name__ == "__main__":
    main()
