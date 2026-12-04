"""Check the live clock-buys MEASURE fires against Helius truth (12-04, Jerome: live next-leg-up is ~41% vs the
study's 72-89%; is that the live detection or the market?).

Input: the box's clock-fires.jsonl (kind=clock fire lines + kind=clock_mid results). For every pool that fired, this
reads the pool's first --span-s seconds from Helius (history_from_start + launch_record, the flows-cache shape the
study uses) and replays the study (`wash_rhythm.Series` / `pool_fires` / `predicted_impact`, rug guard on) on it:

  1. detection: does the study's 'clock buys' fire at the live fire's decision slot N (or N+-1)? are the live legs
     (slots and moves logged with the fire) legs on Helius too?
  2. outcome: the live fires priced on Helius (study's trade(N, hold) and hit) next to the live WS result.
  3. study-only: study fires (pred >= --lo) in the same pools that the live trigger never logged, priced the same.

If the live fires are not study fires, the trigger is measuring something else (fix the trigger). If they are, and
Helius prices them as badly as the WS log, the edge is not there in this period.

Two halves. On Fly (supermeme), the MAIN key from the environment (HELIUS_API_KEY), never the backup key:
    python check_live.py --fires /data/clockcheck/clock-fires.jsonl --recs /data/clockcheck/recs.jsonl --fetch-only
then on the Mac (repo up to date) with the downloaded recs:
    python research/clockcheck/check_live.py --fires clock-fires.jsonl --recs recs.jsonl > clockcheck.out
Cost: <= --max-pages * 10 credits per pool (default 200). Read only on chain.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

# The study modules are imported lazily: the Fly image may predate wash_rhythm, so the Helius fetch
# (--fetch-only, needs only tradingbot.data.helius) runs there and the comparison runs on the Mac.


def load_fires(path):
    fires, mids = [], {}
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "clock":
            fires.append(r)
        elif r.get("kind") == "clock_mid":
            mids[(r["pool"], r["slot"])] = r
    return fires, mids


def fetch_recs(pools, mints, span_s, max_pages, max_credits, log=print):
    from tradingbot.data import helius as he
    key = os.environ.get("HELIUS_API_KEY", "")
    if not key:
        raise SystemExit("HELIUS_API_KEY is not set (main key only)")
    hl = he.Helius(api_key=key)
    recs, credits = {}, 0
    for pool in pools:
        if credits + max_pages * 10 > max_credits:
            log("credit cap reached")
            break
        mint = mints.get(pool)
        if not mint:
            log("no mint for %s, skipped" % pool)
            continue
        before = hl.credits_used
        txs, _reached, ok = hl.history_from_start(pool, span_s, max_pages)
        credits += max(hl.credits_used - before, 10)
        if not ok or not txs:
            log("no history for %s" % pool)
            continue
        recs[pool] = he.launch_record(txs, pool, mint, window_s=span_s)
    log("fetched %d pools, credits ~%d" % (len(recs), credits))
    return recs


def _med(xs):
    return statistics.median(xs) * 100 if xs else float("nan")


def _row(label, rets, hits):
    n = len(rets)
    if not n:
        return "%-44s n 0" % label
    return "%-44s n %4d  median %+6.2f%%  mean %+6.2f%%  win %3.0f%%  next leg up %3.0f%%" % (
        label, n, _med(rets), statistics.mean(rets) * 100, 100 * sum(r > 0 for r in rets) / n,
        100 * sum(hits) / max(1, len(hits)))


def compare(fires, mids, recs, hold=3, cost=0.01, lo=0.02, examples=12):
    """Pure part (tested): returns the report lines."""
    from tradingbot import flurry_study as fl
    from tradingbot import wash_rhythm as wr
    out = []
    by_pool = defaultdict(list)
    for f in fires:
        by_pool[f["pool"]].append(f)
    exact = near = miss = nodata = 0
    live_legs_on_h = live_legs_all = 0
    pr = defaultdict(lambda: ([], []))            # label -> (rets, hits)
    ex = []
    study_only = ([], [])
    for pool, fs in by_pool.items():
        rec = recs.get(pool)
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            nodata += len(fs)
            continue
        ser = wr.Series(flow)
        sfires = {n for n in wr.pool_fires(ser, rec).get("clock buys", ())
                  if (wr.predicted_impact(ser, n) or 0) >= lo}
        last_slot = ser.s[-1] if ser.s else 0
        leg_set = set(ser.leg_slots)
        live_ns = set()
        for f in fs:
            n = f["slot"]
            live_ns.add(n)
            if n + hold > last_slot:                   # past the Helius window: can't price or judge
                nodata += 1
                continue
            kind = "exact" if n in sfires else ("near" if (n - 1) in sfires or (n + 1) in sfires else "miss")
            exact += kind == "exact"
            near += kind == "near"
            miss += kind == "miss"
            ls = [f["leg_slot"]]
            for g in reversed(f.get("gaps") or []):
                ls.insert(0, ls[0] - g)
            live_legs_all += len(ls)
            live_legs_on_h += sum(s in leg_set for s in ls)
            t = ser.trade(n, hold, cost)
            if t is None:
                continue
            hit = ser.hit(n, hold)
            pr["all live fires, Helius-priced"][0].append(t[0])
            pr["all live fires, Helius-priced"][1].append(hit)
            pr["live fires the study also makes (exact)" if kind == "exact" else
               "live fires the study does not make"][0].append(t[0])
            pr["live fires the study also makes (exact)" if kind == "exact" else
               "live fires the study does not make"][1].append(hit)
            m = mids.get((pool, n))
            if m is not None:
                pr["same fires, live WS result"][0].append(m["mid_net"])
                pr["same fires, live WS result"][1].append(bool(m.get("next_leg_up")))
            if len(ex) < examples:
                win = [(s, sg, rel) for s, sg, rel, _d in ser.legs if ls[0] - 3 <= s <= n + hold]
                ex.append("  %s N %d %-5s live legs %s moves %s | Helius legs %s | H ret %+.2f%% live %s" % (
                    pool[:8], n, kind, ls, [round(x * 100, 1) for x in f.get("legs") or []],
                    " ".join("%d%s%.1f" % (s, "+" if sg > 0 else "-", rel * 100) for s, sg, rel in win),
                    t[0] * 100, ("%+.2f%%" % (m["mid_net"] * 100)) if m else "-"))
        first_live = min(f["slot"] for f in fs)
        for n in sorted(sfires - live_ns):
            if n < first_live - 5 or n + hold > last_slot:   # before the live watch began: not a miss
                continue
            t = ser.trade(n, hold, cost)
            if t is not None:
                study_only[0].append(t[0])
                study_only[1].append(ser.hit(n, hold))
    judged = exact + near + miss
    out.append("live fires %d in %d pools; judged on Helius %d (no data / past window %d)" % (
        len(fires), len(by_pool), judged, nodata))
    if judged:
        out.append("detection: study fires at the same N %d (%.0f%%), at N+-1 %d, study does not fire %d (%.0f%%)" % (
            exact, 100 * exact / judged, near, miss, 100 * miss / judged))
    if live_legs_all:
        out.append("live legs that are legs on Helius too: %d of %d (%.0f%%)" % (
            live_legs_on_h, live_legs_all, 100 * live_legs_on_h / live_legs_all))
    out.append("")
    out.append("outcome at hold %d, after the %.0f%% cost, rug guard on:" % (hold, cost * 100))
    for label in ("all live fires, Helius-priced", "same fires, live WS result",
                  "live fires the study also makes (exact)", "live fires the study does not make"):
        out.append(_row(label, *pr[label]))
    out.append(_row("study fires the live trigger missed", *study_only))
    out.append("")
    out.append("examples (live leg slots; Helius legs as slot+/-move%):")
    out += ex
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--fires", default="/data/clockcheck/clock-fires.jsonl")
    ap.add_argument("--recs", default="/data/clockcheck/recs.jsonl", help="Helius recs cache (reused on rerun)")
    ap.add_argument("--span-s", type=float, default=600.0)
    ap.add_argument("--max-pages", type=int, default=20)
    ap.add_argument("--max-credits", type=int, default=8000)
    ap.add_argument("--hold", type=int, default=3)
    ap.add_argument("--lo", type=float, default=0.02)
    ap.add_argument("--min-sol-res", type=float, default=20.0)
    ap.add_argument("--fetch-only", action="store_true", help="Fly: fetch the Helius recs, no comparison")
    a = ap.parse_args(argv)
    fires, mids = load_fires(a.fires)
    print("%d clock fires, %d results in %s" % (len(fires), len(mids), a.fires), flush=True)
    recs = {}
    if os.path.exists(a.recs):
        for line in open(a.recs):
            try:
                r = json.loads(line)
                recs[r["pool"]] = r["rec"]
            except (ValueError, KeyError):
                pass
    mints = {f["pool"]: f.get("token_mint") for f in fires}
    todo = [p for p in dict.fromkeys(f["pool"] for f in fires) if p not in recs]
    if todo:
        new = fetch_recs(todo, mints, a.span_s, a.max_pages, a.max_credits)
        with open(a.recs, "a") as fh:
            for p, rec in new.items():
                fh.write(json.dumps({"pool": p, "rec": rec}) + "\n")
        recs.update(new)
    if a.fetch_only:
        print("fetch done: %d pools in %s" % (len(recs), a.recs), flush=True)
        return 0
    from tradingbot import flurry_study as fl
    fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, a.min_sol_res
    print("\n".join(compare(fires, mids, recs, hold=a.hold, lo=a.lo)), flush=True)
    return 0


if __name__ == "__main__":
    main()
