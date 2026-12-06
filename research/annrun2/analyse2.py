"""Step 3 of the second listing study: returns from buying at the notice and selling at the listing.

Reads events.jsonl from prices2.py (same row shape as research/annrun/prices.py, so it reads either file) and
prints, per venue and per ref kind (cex / dex):
  n, mean / median / win% of the trade, the share where the price at the listing is >= the price just before the
  notice (Jerome's 'listing never below announcement' claim), and the run-up peak between entry and listing (only over the stored candles: notice..+2 h and
listing-60 m..+60 m, so a long-lead event's middle is not in the peak).
Prices are the reference venue's 1-minute candles (USD): no historical order books exist, so cost is a flat
round trip (--cost-pct, default 0.3 = fees ~0.2 + spread/impact ~0.1 on a small ticket) taken off every trade.

  python analyse2.py /tmp/ann2/events.jsonl [--cost-pct 0.3] [--lags 1,2,5,15] [--exits 0,1,5,15,60] [--csv out.csv]

Entry 'lag L' = open of the first ref candle starting >= notice + L minutes (lag 1 = the next full minute, the
earliest realistic fill for a bot reading the feed). 'pre' = close of the last candle before the notice minute.
Exit 'listing +X' = open of the first ref candle starting >= listing + X minutes. An entry or exit with no candle
within 10 minutes of its target is skipped (counted as 'no_px'). Events with lead < lag are skipped (the listing
came before the entry). Lead buckets: < 1 h, 1-6 h, 6-24 h, 1-7 d, > 7 d.
"""
import argparse, json, statistics as stx, sys, datetime as dt
from collections import defaultdict

M = 60
LEADS = [(0, 3600, "<1h"), (3600, 6 * 3600, "1-6h"), (6 * 3600, 86400, "6-24h"), (86400, 7 * 86400, "1-7d"),
         (7 * 86400, 1e12, ">7d")]


def candles(e):
    rows = {}
    for k in ("m1_ann", "m1_list"):
        for r in e.get(k) or []:
            rows[int(r[0])] = r
    return [rows[t] for t in sorted(rows)]


def open_at(cs, t, slack=10 * M):
    for r in cs:
        if r[0] >= t:
            return r[1] if r[0] - t <= slack else None
    return None


def close_before(cs, t, slack=10 * M):
    prev = None
    for r in cs:
        if r[0] + M > t:
            break
        prev = r
    return prev[4] if prev and t - (prev[0] + M) <= slack else None


def lead_bucket(lead):
    return next(name for lo, hi, name in LEADS if lo <= lead < hi)


def trades(events, lags, exits, cost):
    out, skipped = [], defaultdict(int)
    for e in events:
        if e.get("status") != "ok":
            skipped[e.get("status", "?").split(":")[0]] += 1
            continue
        cs = candles(e)
        a0, l0 = e["ann_ts"], e["list_ts"]
        a_min = int(a0 // M * M)
        pre = close_before(cs, a_min)   # close of the last candle that ended before the notice minute
        for lag in lags:
            if l0 - a0 < lag * M:
                skipped["listing_before_entry"] += 1
                continue
            ent = open_at(cs, a_min + lag * M)
            for x in exits:
                ex = open_at(cs, l0 + x * M)
                if not ent or not ex:
                    skipped["no_px"] += 1
                    continue
                path = [r for r in cs if a_min + lag * M <= r[0] < l0 + x * M]
                peak = max((r[2] for r in path), default=ent)
                out.append({"venue": e["venue"], "sym": e["sym"], "ref": (e.get("ref") or {}).get("kind", "?"),
                            "ref_name": (e.get("ref") or {}).get("name"), "lag": lag, "exit": x,
                            "lead": l0 - a0, "lead_b": lead_bucket(l0 - a0), "ann_ts": a0,
                            "ret": (ex / ent - 1) * 100 - cost, "gross": (ex / ent - 1) * 100,
                            "peak": (peak / ent - 1) * 100,
                            "list_ge_pre": (ex >= pre) if (pre and x == 0) else None})
    return out, skipped


def row(label, rs):
    if not rs:
        return None
    r = [t["ret"] for t in rs]
    ge = [t["list_ge_pre"] for t in rs if t["list_ge_pre"] is not None]
    return (f"  {label:34} n {len(r):4}  mean {stx.mean(r):+6.2f}%  med {stx.median(r):+6.2f}%  "
            f"win {sum(x > 0 for x in r) / len(r) * 100:3.0f}%  peak med {stx.median(t['peak'] for t in rs):+6.1f}%"
            + (f"  listing>=pre {sum(ge) / len(ge) * 100:3.0f}%" if ge else ""))


def report(ts, lags, exits):
    def show(title, key):
        print(title)
        groups = defaultdict(list)
        for t in ts:
            groups[key(t)].append(t)
        for k in sorted(groups):
            line = row(" ".join(str(x) for x in k), groups[k])
            if line:
                print(line)

    main = [t for t in ts if t["exit"] == 0]
    print("== sell at the listing open, by entry lag (minutes after the notice), all venues")
    show("", lambda t: ("lag", t["lag"]))
    lag = 1 if 1 in lags else lags[0]
    base = [t for t in main if t["lag"] == lag]
    print(f"\n== lag {lag}, sell at listing open: by venue and ref kind")
    show("", lambda t: (t["venue"], t["ref"]))
    print(f"\n== lag {lag}, sell at listing open: by lead time (notice -> listing)")
    show("", lambda t: (t["venue"], t["lead_b"]))
    print(f"\n== lag {lag}: exit at listing + X minutes, all venues")
    show("", lambda t: ("exit+", t["exit"]))
    print(f"\n== lag {lag}, sell at listing open: halves by notice time (stability)")
    if base:
        cut = stx.median(t["ann_ts"] for t in base)
        for name, part in (("early half", [t for t in base if t["ann_ts"] < cut]),
                           ("late half", [t for t in base if t["ann_ts"] >= cut])):
            line = row(name, part)
            if line:
                print(line)
        top = sorted(base, key=lambda t: -t["ret"])
        print(f"  best 5: " + ", ".join(f"{t['venue']}:{t['sym']} {t['ret']:+.1f}%" for t in top[:5]))
        print(f"  worst 5: " + ", ".join(f"{t['venue']}:{t['sym']} {t['ret']:+.1f}%" for t in top[-5:]))
        ex = top[3:]
        if ex:
            print(row("without the best 3", ex))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("events")
    ap.add_argument("--cost-pct", type=float, default=0.3)
    ap.add_argument("--lags", default="1,2,5,15")
    ap.add_argument("--exits", default="0,1,5,15,60")
    ap.add_argument("--csv")
    a = ap.parse_args(argv)
    lags = [int(x) for x in a.lags.split(",")]
    exits = [int(x) for x in a.exits.split(",")]
    evs = [json.loads(l) for l in open(a.events) if l.strip()]
    ts, skipped = trades(evs, lags, exits, a.cost_pct)
    print(f"events {len(evs)}, priced trades {len(ts)} (cost {a.cost_pct}% round trip), skipped {dict(skipped)}")
    if ts:
        report(ts, lags, exits)
    if a.csv and ts:
        keys = list(ts[0])
        with open(a.csv, "w") as f:
            f.write(",".join(keys) + "\n")
            for t in ts:
                f.write(",".join(str(t[k]) for k in keys) + "\n")
        print("csv ->", a.csv)
    print("done")


if __name__ == "__main__":
    sys.exit(main())
