"""Step 2 of the SECOND listing study (annrun2): listing times + prices on the pre-existing venue.

Same output shape as research/annrun/prices.py (one JSON line per event, resumable), for the venues the second
study could fetch notices for: KuCoin, Kraken, and Gate / MEXC when their notices come from the Mac run.
Imports the main study's candle fetchers and DEX reference unchanged (copy research/annrun/fetch_ann.py,
research/annrun/prices.py and this file into one folder on the machine). No orders, no keys.

  python prices2.py --probe
  python prices2.py --ann /tmp/ann2 --out /tmp/ann2/events.jsonl [--max-lead-d 30] [--limit N] [--resume]

Listing time: KuCoin / MEXC / Gate = first candle on the announcing venue's USDT market after the notice
(prices.first_trade; Gate is hourly only, list_res says so). Kraken = first trade on the XXXUSD pair from the
public Trades API (exact to the second; Kraken's OHLC endpoint only keeps the latest 720 candles).
pre_listed = the market already traded in the 3 days before the notice. stated_ts = the earliest trading-start
time written in the notice (KuCoin 'Trading: 09:00 on December 3, 2026 (UTC)').
Reference = the deepest USD CEX market among prices.USD_REFS other than the announcing venue (24 h quote volume
before the notice) whose price at the listing moment is within prices.RATIO_BAND of the new market's (same-moment
check, as in prices.py), else the DexScreener/GeckoTerminal pair. pre_listed events are kept without prices.
Events where the notice comes at or after the listing are kept with status notice_after_listing (dropped later).
"""
import argparse, json, os, sys, time, datetime as dt
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "annrun")]
import prices as P  # noqa: E402
from fetch_ann import iso  # noqa: E402

M, H, DAY = 60, 3600, 86400
VENUE_REF = {"kucoin": "kucoin", "mexc": "mexc", "gate": "gate", "kraken": None}   # announcing venue's USD_REFS key
SKIP_SYMS = {"USDT", "USDC", "USD", "BTC", "ETH", "EUR", "USD1", "FDUSD"}


# ---------------------------------------------------------------- Kraken first trade (public Trades API)
def kraken_trades(sym, since_s, count=1000):
    """Trades on <SYM>USD from since_s: [(ts, price, vol)], or None if the pair doesn't exist."""
    for pair in (f"{sym}USD", f"{sym}USDT"):
        d = P._get("https://api.kraken.com/0/public/Trades", {"pair": pair, "since": int(since_s * 1e9), "count": count})
        if not d or d.get("error"):
            continue
        res = d.get("result") or {}
        rows = next((v for k, v in res.items() if k != "last"), None)
        if rows is not None:
            return [(float(r[2]), float(r[0]), float(r[1])) for r in rows], pair
    return None, None


def kraken_first_trade(sym, ann, max_lead_d):
    rows, pair = kraken_trades(sym, ann - 3 * DAY, count=50)
    if rows is None:
        return None
    pre = [r for r in rows if r[0] < ann - 60]
    if pre:   # already trading before the notice: take the first trade after it instead
        rows, _ = kraken_trades(sym, ann - 60, count=50)
    rows = [r for r in rows or [] if r[0] <= ann + max_lead_d * DAY]
    if not rows:
        return None
    first5 = sorted(r[1] for r in rows if r[0] <= rows[0][0] + 5 * M)
    return {"list_ts": rows[0][0], "list_open": rows[0][1], "list_px": first5[len(first5) // 2],
            "pre_listed": bool(pre), "list_res": "trade", "list_market": f"kraken:{pair}"}


# ---------------------------------------------------------------- events
def events_from2(ann_dir):
    ev, skipped = {}, Counter()
    for v in VENUE_REF:
        p = os.path.join(ann_dir, f"ann_{v}.json")
        if not os.path.exists(p):
            continue
        for r in json.load(open(p)):
            if r.get("kind") != "spot":
                skipped[(v, r.get("kind"))] += 1
                continue
            stated = None
            for x in r.get("raw_times") or []:
                try:
                    ts = dt.datetime.strptime(x[:16], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
                except ValueError:
                    continue
                if ts >= r["ts"] - 60 and (stated is None or ts < stated):
                    stated = ts
            for s in r.get("syms") or []:
                if s in SKIP_SYMS:
                    continue
                k = (v, s)
                if k not in ev or r["ts"] < ev[k]["ann_ts"]:
                    ev[k] = {"key": f"{v}:spot:{s}:{int(r['ts'])}", "venue": v, "market": "spot", "sym": s,
                             "ann_ts": r["ts"], "title": r["title"][:200], "stated_ts": stated,
                             "src": r.get("handle") or "site"}
    return sorted(ev.values(), key=lambda e: e["ann_ts"]), skipped


def pick_ref2(e, lst):
    """prices.pick_ref with the announcing venue skipped: deepest 24 h USD market whose price at the listing
    moment matches the new market within prices.RATIO_BAND (same-moment check, robust to wild opening prints)."""
    ann, out, seen = e["ann_ts"], None, []
    skip = VENUE_REF.get(e["venue"])
    for name, f in P.USD_REFS.items():
        if name == skip:
            continue
        h = f(e["sym"], ann - DAY, ann - 1, "1h")
        if not h or h[-1][0] < ann - 3 * H:
            continue
        seen.append({"name": name, "vol24_usd": round(sum(r[5] for r in h)), "px_ann": h[-1][4]})
    for s in sorted(seen, key=lambda s: -s["vol24_usd"]):
        s["ratio"] = P.same_moment_ratio(P.USD_REFS[s["name"]], e["sym"], lst)
        if s["ratio"] is not None and 1 / P.RATIO_BAND <= s["ratio"] <= P.RATIO_BAND:
            out = dict(s, kind="cex")
            break
    return out, seen


def build2(e, max_lead_d):
    if e["venue"] == "kraken":
        lst = kraken_first_trade(e["sym"], e["ann_ts"], max_lead_d)
    else:
        lst = P.first_trade(VENUE_REF[e["venue"]], e["sym"], e["ann_ts"], max_lead_d)
    if not lst:
        return dict(e, status="no_listing_found")
    lst["list_open_usd"], lst["list_px_usd"] = lst["list_open"], lst.get("list_px", lst["list_open"])
    e = dict(e, **lst)
    if e["list_ts"] <= e["ann_ts"]:
        return dict(e, status="notice_after_listing")
    if e["pre_listed"]:
        return dict(e, status="pre_listed")
    ref, seen = pick_ref2(e, lst)
    e["refs_seen"] = seen
    a0, l0 = e["ann_ts"], e["list_ts"]
    if ref:
        f = P.USD_REFS[ref["name"]]
        e["ref"] = ref
        e["h1"] = f(e["sym"], a0 - DAY, l0 + 2 * H, "1h")
        e["m1_ann"] = f(e["sym"], a0 - 30 * M, min(l0, a0 + 2 * H) + 5 * M, "1m")
        e["m1_list"] = f(e["sym"], max(a0, l0 - 60 * M), l0 + 60 * M, "1m")
        if ref["name"] == "binance_spot":
            e["s1_ann"] = P.binance_spot(e["sym"], a0 - 30, a0 + 600, "1s")
            e["s1_list"] = P.binance_spot(e["sym"], l0 - 60, l0 + 300, "1s")
    else:
        meta, rows = P.dex_ref(e["sym"], a0 - DAY, l0 + 60 * M)
        if meta and rows:
            at = sorted(r[4] for r in rows if l0 - M <= r[0] <= l0 + 5 * M)
            ratio = (lst["list_px_usd"] / at[len(at) // 2]) if at and lst.get("list_px_usd") else None
            if ratio is not None and 1 / P.RATIO_BAND <= ratio <= P.RATIO_BAND:
                e["ref"] = dict(meta, kind="dex", ratio=ratio)
                e["m1_ann"] = [r for r in rows if a0 - 30 * M <= r[0] <= min(l0, a0 + 2 * H) + 5 * M]
                e["m1_list"] = [r for r in rows if max(a0, l0 - 60 * M) <= r[0] <= l0 + 60 * M]
                e["h1"] = []
            else:
                e["dex_rejected"] = dict(meta, ratio=ratio)
    e["status"] = "ok" if e.get("ref") else "no_ref"
    return e


def probe():
    ts = 1796266620   # KuCoin PWT notice 2026-12-03 02:57 UTC, trading stated 09:00
    print("  kucoin first_trade PWT:", P.first_trade("kucoin", "PWT", ts, 2))
    print("  kraken trades XTEN since 2026-11-29:", (kraken_trades("XTEN", 1796083200, count=3) or [None])[0])
    print("  kraken first_trade XTEN (notice 11-30 00:00):", kraken_first_trade("XTEN", 1796083200 + DAY, 2))
    for name in ("kucoin", "mexc", "gate"):
        h = P.FETCH[name]("FET", ts - 2 * DAY, ts, "1h")
        m = P.FETCH[name]("FET", ts - 2 * H, ts, "1m")
        print(f"  {name:7} FET 1h {len(h)} rows, 1m {len(m)} rows")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--ann", default="/tmp/ann2")
    ap.add_argument("--out", default="/tmp/ann2/events.jsonl")
    ap.add_argument("--max-lead-d", type=float, default=30)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action="store_true")
    a = ap.parse_args(argv)
    if a.probe:
        probe()
        print("done")
        return
    evs, skipped = events_from2(a.ann)
    done = set()
    if a.resume and os.path.exists(a.out):
        done = {json.loads(l)["key"] for l in open(a.out) if l.strip()}
    elif os.path.exists(a.out):
        raise SystemExit(f"{a.out} exists: pass --resume or delete it")
    print("events", len(evs), dict(Counter(e["venue"] for e in evs)), "skipped notices", dict(skipped),
          "already done", len(done), flush=True)
    st = Counter()
    with open(a.out, "a") as fo:
        for i, e in enumerate(evs):
            if a.limit and i >= a.limit:
                break
            if e["key"] in done:
                continue
            try:
                r = build2(e, a.max_lead_d)
            except Exception as ex:  # noqa: BLE001
                r = dict(e, status=f"error {type(ex).__name__}: {str(ex)[:120]}")
            fo.write(json.dumps(r) + "\n")
            fo.flush()
            st[(e["venue"], r["status"].split(":")[0])] += 1
            if i % 10 == 0:
                print(f"  {i}/{len(evs)} {iso(e['ann_ts'])} {e['venue']}:{e['sym']} -> {r['status']}"
                      f" ref {(r.get('ref') or {}).get('name')}", flush=True)
    for k, n in sorted(st.items()):
        print(f"  {k[0]:7} {k[1]:22} {n}")
    print("done", flush=True)


if __name__ == "__main__":
    sys.exit(main())
