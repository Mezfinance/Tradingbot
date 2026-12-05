"""Lead check for the big abs-move momentum band (12-03, Jerome). Read only, no Helius.

The 12-03 guarded `flurry-study --scalp` on ourflows-ABC-cov.jsonl showed the abs-move bands of 20%+ paying on mean
AND median (20-30%: +3..5% mean, +2..3% median at holds 3-6; 30%+: +2%/+2% at holds 5-6) on only ~76 trades.
This answers, for the same trades (same guard, same artifact drop, same cost):
  1. Breadth: how many distinct pools / tokens carry them, the top pools' share of the summed return, the mean
     with the top 1 and top 3 pools left out, and the pool-weighted mean (each pool's mean counted once).
  2. Direction: the abs band mixes up-spikes and down-spikes; each row is split up / down.
  3. Feed lag: entry at the front of N+1 (study), N+2 and N+3, with the guard window anchored at the decision N.
  4. Cost stress: every return already pays the study's flat round-trip cost (--cost-pct, default 1%), but it is
     mid-to-mid. The STRESS table adds (a) a flat extra slippage of 1/2/3% per round trip and (b) constant-product
     price impact for a buy of 0.1/0.25/0.5 SOL against the pool's SOL reserve at entry, and the matching sell
     against the reserve at exit (buy pays mid x (1 + x/S_entry); the sell of the position, worth x x gross, gets
     mid / (1 + x x gross / S_exit)). Rug trades stay -100%.
Mid-to-mid on untouched pools, so a hypothesis only (see CLAUDE.md conventions).

python -m tradingbot.absmove_lead --flows ourflows-ABC-cov.jsonl [more.jsonl ...] [--bands 0.2,0.3]
    [--offsets 1,2,3] [--holds 1-6] [--min-sol-res 20] [--cost-pct 1.0]
Several --flows files are combined (12-03, Jerome: momentum needs only the price path + SOL reserve, so every
earlier merge counts): a pool in more than one file is taken from the FIRST file that has it, and every capture
merge is cut at its last Helius-priced slot (`trim_rec`, the trimcheck2 rule) so a page-capped pool's fake flat
tail can't enter. Helius-only recs (no capture rows) are left as they are.
python -m tradingbot.absmove_lead --flows ... --band-sweep [--sweep-side down] [--sweep-holds 2,3]
    (12-03, Jerome: 0-20/20-30/30+ are arbitrary) every lo-hi band from SWEEP_LO x SWEEP_HI on one side, entry
    N+1, ranked by median among cells with n >= --min-n and pools >= --min-pools; columns as the lead check plus
    0.1 SOL impact, a split-half check (pools halved by hash: both halves should keep a positive median) and a
    per-file check for the top bands. Picking the best of ~60 bands overfits: read the top as a region, not a
    point, and trust it only if neighbouring bands and both halves agree.
python -m tradingbot.absmove_lead --export-cache /data/watch.db --out /data/flows-cache.jsonl
    writes the watch.db `watch_flurry` cache (scorer pools, first 180 s from creation, Helius) as a flows file.
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict

from . import flurry_study as fl


def trim_rec(rec):
    """Cut a capture-merge rec at min(last captured slot, last Helius price anchor). Capture rows carry a nonzero
    token delta; Helius anchors are price-only rows (token delta 0, no payer). A rec without anchors (a Helius
    history rec) is returned unchanged. None if fewer than 3 captured slots remain."""
    if not isinstance(rec, dict):
        return rec
    txs = rec.get("txs") or []
    anchors = [t[1] for t in txs if t[3] == 0.0 and t[2] is None]
    if not anchors:
        return rec
    ours = sorted({t[1] for t in txs if t[3] != 0.0})
    if not ours:
        return None
    lo, hi = ours[0], min(ours[-1], max(anchors))
    if sum(1 for x in ours if lo <= x <= hi) < 3:
        return None
    out = dict(rec)
    out["txs"] = [t for t in txs if lo <= t[1] <= hi]
    return out


class Combined:
    """{pool: trimmed rec} over several flows files; the first file holding a pool wins."""

    def __init__(self, paths):
        self.metas, self._src, self.per_file, self.file_of = [], {}, [], {}
        for path in paths:
            metas, have = fl.flows_from_file(path)
            new = 0
            for m in metas:
                if m["pool"] not in self._src:
                    self._src[m["pool"]] = have
                    self.file_of[m["pool"]] = path
                    self.metas.append(m)
                    new += 1
            self.per_file.append((path, len(metas), new))

    def get(self, pool):
        have = self._src.get(pool)
        return trim_rec(have.get(pool)) if have is not None else None


def export_cache(db, out):
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    n = 0
    with open(out, "w") as fh:
        for pool, data in con.execute("SELECT pool, data FROM watch_flurry"):
            try:
                rec = json.loads(data)
            except (TypeError, ValueError):
                continue
            if not isinstance(rec, dict) or not rec.get("txs"):
                continue
            fh.write(json.dumps({"pool": pool, "token_mint": rec.get("token_mint") or pool,
                                 "create_ts": rec.get("create_ts") or 0, "rec": rec}) + "\n")
            n += 1
    print(f"exported {n} cached pools -> {out}", flush=True)
    return n


def collect(have, metas, bands, offsets, holds, cost):
    """trades[(band, dir, off, hold)] = list of (pool, mint, ret, leg). A trade is a slot whose |move| sits in the
    band. leg = (gross exit/entry, SOL reserve at entry, SOL reserve at exit) for the stress table, None on a rug."""
    tgt = fl._tgt()
    trades = defaultdict(list)
    fires = defaultdict(set)                              # (band, dir) -> {(pool, slot)}
    for m in metas:
        rec = have.get(m["pool"])
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        bank = fl._slot_bank(flow, m.get("create_ts") or 0.0, tgt)
        slots, pull = flow["slots"], flow["pull_slot"]
        for i, b in enumerate(bank):
            am = b["f"]["abs_move"]
            band = next((bd for bd in bands if bd[0] <= am < bd[1]), None)
            if band is None:
                continue
            d = "up" if b["f"].get("move", 0.0) > 0 else "down"
            fires[(band, d)].add((m["pool"], slots[i]["slot"]))
            for off in offsets:
                for h in holds:
                    r = fl._scalp(slots, pull, i, h, cost, entry_offset=off)
                    if r is None:
                        continue
                    leg = None
                    if r > -0.999:
                        e_slot = slots[i]["slot"] + off - 1
                        pe, px = fl._price_at(slots, e_slot), fl._price_at(slots, e_slot + h)
                        se, sx = fl._sol_at(slots, e_slot), fl._sol_at(slots, e_slot + h)
                        if pe and px and se and sx:
                            leg = (px / pe, se, sx)
                    trades[(band, d, off, h)].append((m["pool"], m.get("token_mint"), r, leg))
    return trades, fires


def breadth(rows):
    """Concentration of a cell's trades across pools."""
    if not rows:
        return {"n": 0}
    rets = [t[2] for t in rows]
    by_pool = defaultdict(list)
    for p, _, r, *_ in rows:
        by_pool[p].append(r)
    sums = sorted(((sum(v), p) for p, v in by_pool.items()), reverse=True)
    pos = sum(s for s, _ in sums if s > 0)

    def _drop(k):
        keep = {p for _, p in sums[k:]}
        rr = [t[2] for t in rows if t[0] in keep]
        return statistics.fmean(rr) if rr else None

    return {"n": len(rets), "pools": len(by_pool), "tokens": len({t[1] for t in rows}),
            "mean": statistics.fmean(rets), "median": statistics.median(rets),
            "win": 100.0 * sum(1 for r in rets if r > 0) / len(rets),
            "rug": 100.0 * sum(1 for r in rets if r <= -0.999) / len(rets),
            "pool_mean": statistics.fmean(statistics.fmean(v) for v in by_pool.values()),
            "top1_share": 100.0 * max(sums[0][0], 0) / pos if pos > 0 else 0.0,
            "top3_share": 100.0 * sum(max(s, 0) for s, _ in sums[:3]) / pos if pos > 0 else 0.0,
            "ex_top1": _drop(1), "ex_top3": _drop(3), "top_pools": [(p, s, len(by_pool[p])) for s, p in sums[:3]]}


SLIPS = (0.01, 0.02, 0.03)
SIZES = (0.1, 0.25, 0.5)


def stressed(rows, cost, slip=0.0, size=None):
    """Returns under extra flat slippage or constant-product impact for a `size` SOL trade. A trade with no
    reserve read (leg None and not a rug) is dropped from the impact scenarios."""
    out = []
    for _, _, r, leg in rows:
        if r <= -0.999:
            out.append(-1.0)
            continue
        if size is None:
            out.append(max(-1.0, min(r - slip, fl.RET_CAP)))
            continue
        if leg is None:
            continue
        g, se, sx = leg
        out.append(max(-1.0, min(g / ((1 + size / se) * (1 + size * g / sx)) - 1.0 - cost, fl.RET_CAP)))
    return out


def _mm(rets):
    if not rets:
        return "      -      "
    return f"{statistics.fmean(rets) * 100:+5.1f}/{statistics.median(rets) * 100:+5.1f}"


def render_stress(trades, bands, offsets, holds, cost):
    hdr = ("band   dir  entry hold    n   base mean/med " + " ".join(f" +{s*100:.0f}% slip  " for s in SLIPS)
           + " " + " ".join(f"{z:g} SOL impact" for z in SIZES))
    out = ["", f"STRESS (mean/median %, all after the {cost*100:g}% round-trip cost; rugs stay -100%)", hdr]
    for band in bands:
        lab = f"{band[0]*100:.0f}-{'inf' if band[1] == float('inf') else f'{band[1]*100:.0f}'}%"
        for d in ("up", "down", "all"):
            dirs = ("up", "down") if d == "all" else (d,)
            for off in offsets:
                for h in holds:
                    rows = [t for x in dirs for t in trades.get((band, x, off, h), [])]
                    if not rows:
                        continue
                    cells = [_mm(stressed(rows, cost))] + [_mm(stressed(rows, cost, slip=s)) for s in SLIPS] \
                        + [_mm(stressed(rows, cost, size=z)) for z in SIZES]
                    out.append(f"{lab:6} {d:4} N+{off}   h{h:<3} {len(rows):4d}  " + "  ".join(cells))
    return out


SWEEP_LO = (0.05, 0.08, 0.10, 0.12, 0.15, 0.18, 0.20, 0.25, 0.30, 0.40)
SWEEP_HI = (0.15, 0.20, 0.25, 0.30, 0.40, 0.50, float("inf"))


def collect_side(have, metas, side, holds, cost, lo_min):
    """Every slot whose move on `side` ('down'/'up') is >= lo_min: list of (pool, move, {hold: (ret, leg)}), entry
    N+1. One pass, so each band of the sweep is a filter over it."""
    tgt = fl._tgt()
    out = []
    for m in metas:
        rec = have.get(m["pool"])
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        bank = fl._slot_bank(flow, m.get("create_ts") or 0.0, tgt)
        slots, pull = flow["slots"], flow["pull_slot"]
        for i, b in enumerate(bank):
            mv = fl._moveval(b, side)
            if mv < lo_min:
                continue
            res = {}
            for h in holds:
                r = fl._scalp(slots, pull, i, h, cost, entry_offset=1)
                if r is None:
                    continue
                leg = None
                if r > -0.999:
                    e = slots[i]["slot"]
                    pe, px = fl._price_at(slots, e), fl._price_at(slots, e + h)
                    se, sx = fl._sol_at(slots, e), fl._sol_at(slots, e + h)
                    if pe and px and se and sx:
                        leg = (px / pe, se, sx)
                res[h] = (r, leg)
            if res:
                out.append((m["pool"], m.get("token_mint"), mv, res))
    return out


def _half(pool):
    import hashlib
    return hashlib.md5(pool.encode()).digest()[0] & 1


def _band_label(lo, hi):
    return f"{lo*100:g}-{'inf' if hi == float('inf') else f'{hi*100:g}'}%"


def band_sweep(events, holds, cost, min_n=40, min_pools=25, top=5, file_of=None, files=()):
    out = [f"BAND SWEEP (entry N+1; mean/median % after the {cost*100:g}% round-trip cost; ranked by median among "
           f"cells with n >= {min_n} and pools >= {min_pools})",
           "WARNING: the best of ~60 overlapping bands is optimistic by selection. Trust a band only if its "
           "neighbours agree and both random halves (A/B) keep a positive median."]
    for h in holds:
        cells = []
        for lo in SWEEP_LO:
            for hi in SWEEP_HI:
                if hi <= lo:
                    continue
                rows = [(p, t, res[h][0], res[h][1]) for p, t, mv, res in events if h in res and lo <= mv < hi]
                if not rows:
                    continue
                b = breadth(rows)
                imp = sized_abs(rows, cost, 0.1)
                ha = [r for p, _, r, _ in rows if _half(p) == 0]
                hb = [r for p, _, r, _ in rows if _half(p) == 1]
                cells.append({"lo": lo, "hi": hi, "rows": rows, "b": b, "imp": imp, "ha": ha, "hb": hb})
        ok = [c for c in cells if c["b"]["n"] >= min_n and c["b"]["pools"] >= min_pools]
        ok.sort(key=lambda c: c["b"]["median"], reverse=True)
        out.append("")
        out.append(f"== hold {h}: {len(ok)} of {len(cells)} bands pass the n/pools floor ==")
        out.append("band          n pools   mean  median  win% rug%  ex-top3 top3%  0.1SOL mean/med   half A med  B med")
        for c in ok:
            b = c["b"]
            ma = statistics.median(c["ha"]) * 100 if c["ha"] else float("nan")
            mb = statistics.median(c["hb"]) * 100 if c["hb"] else float("nan")
            out.append(f"{_band_label(c['lo'], c['hi']):11} {b['n']:5d} {b['pools']:5d} {_pct(b['mean'])} "
                       f"{_pct(b['median'])} {b['win']:5.0f} {b['rug']:4.0f}  {_pct(b['ex_top3'])} {b['top3_share']:5.0f}"
                       f"  {_mm(c['imp']):>13}    {ma:+6.1f}   {mb:+6.1f}")
        if file_of and ok:
            out.append(f"per file, top {min(top, len(ok))} bands at hold {h} (n, mean/median):")
            for c in ok[:top]:
                parts = []
                for f in files:
                    g = [r for p, _, r, _ in c["rows"] if file_of.get(p) == f]
                    parts.append(f"{f.rsplit('/', 1)[-1]} n{len(g)} {_mm(g)}")
                out.append(f"  {_band_label(c['lo'], c['hi']):11} " + " | ".join(parts))
    return out


def sized_abs(rows, cost, sol):
    """Returns with a fixed `sol` SOL buy priced on the entry/exit reserves (constant product both legs)."""
    out = []
    for _, _, r, leg in rows:
        if r <= -0.999:
            out.append(-1.0)
        elif leg is not None:
            g, se, sx = leg
            out.append(max(-1.0, min(g / ((1 + sol / se) * (1 + sol * g / sx)) - 1.0 - cost, fl.RET_CAP)))
    return out


ACT_KS = (5, 10, 20)
ACT_BUCKETS = ((0, 0, "0"), (1, 2, "1-2"), (3, 5, "3-5"), (6, 10**9, "6+"))
GAP_BUCKETS = ((1, 20, "<=20"), (21, 60, "21-60"), (61, 200, "61-200"), (201, 10**12, ">200"))


def _traded(s):
    return (s.get("n_buys") or 0) + (s.get("n_sells") or 0) > 0


def collect_dips(have, metas, lo, hi, holds, cost, ks=ACT_KS):
    """Down moves of lo..hi at N, entry N+1 (the live dip rule), with two causal pre-N features per event:
    act[K] = traded slots in [N-K, N-1] (recent activity), gap = slots since the previous down move >= lo in the
    same pool (None = first dip). Also flat[h] = no traded slot in (N, N+h] (the live run's -1% flat holds).
    Returns dicts {pool, mint, mv, res: {h: (ret, leg)}, act, gap, flat}."""
    tgt = fl._tgt()
    out = []
    for m in metas:
        rec = have.get(m["pool"])
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        bank = fl._slot_bank(flow, m.get("create_ts") or 0.0, tgt)
        slots, pull = flow["slots"], flow["pull_slot"]
        traded = [s["slot"] for s in slots if _traded(s)]
        last_dip = None
        for i, b in enumerate(bank):
            mv = fl._moveval(b, "down")
            if mv < lo:
                continue
            n = slots[i]["slot"]
            gap = None if last_dip is None else n - last_dip
            last_dip = n
            if mv >= hi:
                continue
            res, flat = {}, {}
            for h in holds:
                r = fl._scalp(slots, pull, i, h, cost, entry_offset=1)
                if r is None:
                    continue
                leg = None
                if r > -0.999:
                    pe, px = fl._price_at(slots, n), fl._price_at(slots, n + h)
                    se, sx = fl._sol_at(slots, n), fl._sol_at(slots, n + h)
                    if pe and px and se and sx:
                        leg = (px / pe, se, sx)
                res[h] = (r, leg)
                flat[h] = not any(n < x <= n + h for x in traded)
            if not res:
                continue
            act = {k: sum(1 for x in traded if n - k <= x < n) for k in ks}
            out.append({"pool": m["pool"], "mint": m.get("token_mint"), "mv": mv, "res": res, "act": act,
                        "gap": gap, "flat": flat, "sol": fl._sol_at(slots, n)})
    return out


def collect_multidips(have, metas, lo, hi, spans, holds, cost, window=10):
    """(12-04, "10x" thread) Drops of lo..hi spread over the last K active slots (K in `spans`) ending at slot N,
    the slots within `window` real slots, entry N+1 (same guard and cost as the live dip rule). An event is the
    FIRST slot where the K-slot drop reaches lo (the previous slot's K-slot drop was under lo), so a slide fires
    once, as a live trigger would. kind 'new' = the single-slot move at N is under lo (the live trigger misses it);
    'single' = N itself is a lo..hi one-slot dip (the live book's trade, for reference); a one-slot move >= hi is
    dropped (a crash, not a dip). Events carry the collect_dips fields plus span and kind."""
    tgt = fl._tgt()
    out = []
    for m in metas:
        rec = have.get(m["pool"])
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        bank = fl._slot_bank(flow, m.get("create_ts") or 0.0, tgt)
        slots, pull = flow["slots"], flow["pull_slot"]
        traded = [x["slot"] for x in slots if _traded(x)]

        def drop(i, k):
            j = i - k
            if j < 0 or slots[i]["slot"] - slots[j]["slot"] > window:
                return None
            pj, pi = slots[j].get("price"), slots[i].get("price")
            return (1.0 - pi / pj) if pj and pi else None

        for k in spans:
            for i in range(len(slots)):
                dd = drop(i, k)
                if dd is None or not lo <= dd < hi:
                    continue
                prev = drop(i - 1, k) if i > 0 else None
                if prev is not None and prev >= lo:
                    continue
                one = fl._moveval(bank[i], "down") if i < len(bank) else 0.0
                if one >= hi:
                    continue
                n = slots[i]["slot"]
                res, flat = {}, {}
                for h in holds:
                    r = fl._scalp(slots, pull, i, h, cost, entry_offset=1)
                    if r is None:
                        continue
                    leg = None
                    if r > -0.999:
                        pe, px = fl._price_at(slots, n), fl._price_at(slots, n + h)
                        se, sx = fl._sol_at(slots, n), fl._sol_at(slots, n + h)
                        if pe and px and se and sx:
                            leg = (px / pe, se, sx)
                    res[h] = (r, leg)
                    flat[h] = not any(n < x <= n + h for x in traded)
                if not res:
                    continue
                act = {kk: sum(1 for x in traded if n - kk <= x < n) for kk in ACT_KS}
                out.append({"pool": m["pool"], "mint": m.get("token_mint"), "mv": dd, "res": res, "act": act,
                            "gap": None, "flat": flat, "sol": fl._sol_at(slots, n), "span": k,
                            "kind": "single" if one >= lo else "new"})
    return out


def multi_dips(events, spans, holds, cost, file_of=None, files=(), busy_k=10, busy_min=6):
    """Table for collect_multidips: per span and hold, 'new' events (all and busy pools) beside the one-slot dips,
    with 0.2% / 0.5% of pool SOL size rows for the new ones. The count line is the trade-count multiplier."""
    out = ["MULTI-SLOT DIPS (drop over the last K active slots ending at N, entry N+1, mean/median % after the "
           f"{cost*100:g}% round-trip cost; flat% = no trade in (N, N+h])",
           "new = the one-slot move at N is under the band floor (the live trigger misses these); single = a "
           "one-slot dip (the live book's trades, for reference). Trust a row only if halves A/B and the files "
           "agree."]
    for k in spans:
        evk = [e for e in events if e["span"] == k]
        new = [e for e in evk if e["kind"] == "new"]
        single = [e for e in evk if e["kind"] == "single"]
        out.append("")
        out.append(f"==== span {k} active slots: new {len(new)} events in {len({e['pool'] for e in new})} pools, "
                   f"single {len(single)} ====")
        for h in holds:
            out.append(f"== hold {h} ==")
            busy = [e for e in new if e["act"].get(busy_k, 0) >= busy_min]
            out += _filter_rows("events", [("new", new), (f"new busy", busy), ("single", single)], h, cost,
                                file_of, files)
            rows = [(e["pool"], e["mint"], e["res"][h][0], e["res"][h][1]) for e in new if h in e["res"]]
            if rows:
                out.append("-- new, sized (% of pool SOL) --")
                out += _size_rows(rows, cost, (0.002, 0.005), file_of, files)
    return out


def _sized_one(r, leg, cost, frac):
    """One trade's return at `frac` of pool SOL (sized_frac for a single row); None if no leg to price it."""
    if r <= -0.999:
        return -1.0
    if not frac:
        return r
    if leg is None:
        return None
    g, se, sx = leg
    return max(-1.0, min(g / ((1 + frac) * (1 + frac * se * g / sx)) - 1.0 - cost, fl.RET_CAP))


def tp_exit(res, cost, frac, tp, checks=(1, 2), last=3):
    """(12-05, Jerome: early take-profit) exit at the end of the first slot N+h, h in `checks`, whose return at this
    size (after the cost and our own impact on both legs) is >= tp; else at the end of N+`last`. A trap inside an
    earlier exit's window can't hit it (we are out). Returns (ret, exit_h) or (None, None)."""
    for h in checks:
        if h in res:
            x = _sized_one(res[h][0], res[h][1], cost, frac)
            if x is not None and x > -0.999 and x >= tp:
                return x, h
    if last not in res:
        return None, None
    x = _sized_one(res[last][0], res[last][1], cost, frac)
    return (x, last) if x is not None else (None, None)


TP_TARGETS = (0.01, 0.02, 0.03)


def dip_tp(events, cost, tps=TP_TARGETS, fracs=(0.0, 0.002, 0.005), file_of=None, files=(), busy_k=10,
           busy_min=6):
    """Early take-profit vs fixed holds, all dips and busy pools, per size. Rules: fixed hold 2, fixed hold 3, and
    'TP x' = sell at the end of N+1 or N+2 once the trade is up x net at that size, else at the end of N+3."""
    out = ["DIP EARLY TAKE-PROFIT (entry N+1; returns after the "
           f"{cost*100:g}% round-trip cost and, at 0.2% / 0.5%, constant-product impact on both legs)",
           "TP x = sell at the end of N+1 or N+2 when the trade is up >= x at that size (checked on the same "
           "size), else at the end of N+3 (never later). exit h1/h2/h3 = share of trades closed at each slot. "
           "Trust a row only if halves A/B and the files agree."]
    rules = [("hold 2", None, 2), ("hold 3", None, 3)] + [(f"TP +{t*100:g}%", t, None) for t in tps]
    groups = [("all dips", events),
              (f"busy (>= {busy_min} active of the {busy_k} slots before N)",
               [e for e in events if e["act"].get(busy_k, 0) >= busy_min])]
    for lab, evs in groups:
        for fr in fracs:
            out.append("")
            out.append(f"-- {lab}, size {'mid-to-mid' if not fr else f'{fr*100:g}% of pool SOL'} --")
            out.append("rule         n   mean  median  win% traps  exit h1/h2/h3   half A med  B med   per file")
            for name, tp, fixed in rules:
                got = []
                for e in evs:
                    if fixed:
                        if fixed not in e["res"]:
                            continue
                        x = _sized_one(e["res"][fixed][0], e["res"][fixed][1], cost, fr)
                        h = fixed
                    else:
                        x, h = tp_exit(e["res"], cost, fr, tp)
                    if x is not None:
                        got.append((e["pool"], x, h))
                if not got:
                    out.append(f"{name:10} {0:4d}")
                    continue
                rets = [x for _, x, _ in got]
                hs = [h for _, _, h in got]
                ha = [x for p, x, _ in got if _half(p) == 0]
                hb = [x for p, x, _ in got if _half(p) == 1]
                ma = statistics.median(ha) * 100 if ha else float("nan")
                mb = statistics.median(hb) * 100 if hb else float("nan")
                split = "/".join(f"{100.0 * hs.count(k) / len(hs):3.0f}" for k in (1, 2, 3))
                parts = []
                for f in files or ():
                    g = [x for p, x, _ in got if (file_of or {}).get(p) == f]
                    if g:
                        parts.append(f"{f.rsplit('/', 1)[-1]} n{len(g)} {_mm(g).strip()}")
                out.append(f"{name:10} {len(rets):4d} {statistics.fmean(rets)*100:+6.2f} "
                           f"{statistics.median(rets)*100:+6.2f} {100.0*sum(x > 0 for x in rets)/len(rets):5.0f} "
                           f"{sum(x <= -0.999 for x in rets):5d}  {split:13}   {ma:+6.2f}  {mb:+6.2f}   "
                           + " | ".join(parts))
    return out


def _filter_rows(title, groups, h, cost, file_of, files):
    """groups: [(label, [event])] -> table lines for hold h."""
    out = [f"-- {title} --",
           "bucket        n pools   mean  median  win% flat%  ex-top3  0.1SOL mean/med  half A med  B med"]
    for lab, evs in groups:
        evs = [e for e in evs if h in e["res"]]
        rows = [(e["pool"], e["mint"], e["res"][h][0], e["res"][h][1]) for e in evs]
        if not rows:
            out.append(f"{lab:11} {0:5d}")
            continue
        b = breadth(rows)
        ha = [r for p, _, r, _ in rows if _half(p) == 0]
        hb = [r for p, _, r, _ in rows if _half(p) == 1]
        ma = statistics.median(ha) * 100 if ha else float("nan")
        mb = statistics.median(hb) * 100 if hb else float("nan")
        flat = 100.0 * sum(1 for e in evs if e["flat"].get(h)) / len(evs)
        out.append(f"{lab:11} {b['n']:5d} {b['pools']:5d} {_pct(b['mean'])} {_pct(b['median'])} {b['win']:5.0f} "
                   f"{flat:5.0f}  {_pct(b['ex_top3'])}  {_mm(sized_abs(rows, cost, 0.1)):>13}   {ma:+6.1f}   {mb:+6.1f}")
        if file_of and files:
            parts = []
            for f in files:
                g = [r for p, _, r, _ in rows if file_of.get(p) == f]
                if g:
                    parts.append(f"{f.rsplit('/', 1)[-1]} n{len(g)} {_mm(g).strip()}")
            out.append("      per file: " + " | ".join(parts))
    return out


def dip_filters(events, holds, cost, ks=ACT_KS, file_of=None, files=()):
    """The two filters Jerome approved 12-03 after the first 23 live dips: (a) recent activity before the dip,
    (b) a second dip shortly after a previous one. Plus the flat-hold split (not causal: shows what the flat
    holds cost)."""
    out = ["DIP FILTERS (down move at N, entry N+1; mean/median % after the "
           f"{cost*100:g}% round-trip cost; flat% = no trade in (N, N+h], the live run's -1% holds)",
           "Both filters use only slots before N, so a live rule can use them. Trust a bucket only if both "
           "halves A/B and the files agree."]
    for h in holds:
        out.append("")
        out.append(f"== hold {h} ==")
        out += _filter_rows("all dips", [("all", events)], h, cost, None, ())
        for k in ks:
            groups = [(lab, [e for e in events if a <= e["act"][k] <= b]) for a, b, lab in ACT_BUCKETS]
            out += _filter_rows(f"(a) traded slots in the {k} slots before N", groups, h, cost, file_of, files)
        groups = [("first dip", [e for e in events if e["gap"] is None])]
        groups += [(lab, [e for e in events if e["gap"] is not None and a <= e["gap"] <= b])
                   for a, b, lab in GAP_BUCKETS]
        out += _filter_rows("(b) slots since the previous down move >= the band floor", groups, h, cost,
                            file_of, files)
        groups = [("flat hold", [e for e in events if e["flat"].get(h)]),
                  ("traded hold", [e for e in events if h in e["flat"] and not e["flat"][h]])]
        out += _filter_rows("flat vs traded hold (look-ahead, for reading only)", groups, h, cost, None, ())
    return out


POOL_FRACS = (0.002, 0.005, 0.01, 0.015, 0.02, 0.03)


def sized_frac(rows, cost, frac):
    """Returns with a buy of `frac` x the pool's SOL reserve at entry (constant product both legs): the buy pays
    mid x (1 + frac); the sell of the position (worth frac x S_entry x gross) gets mid / (1 + that / S_exit)."""
    out = []
    for _, _, r, leg in rows:
        if r <= -0.999:
            out.append(-1.0)
        elif leg is not None:
            g, se, sx = leg
            out.append(max(-1.0, min(g / ((1 + frac) * (1 + frac * se * g / sx)) - 1.0 - cost, fl.RET_CAP)))
    return out


def dip_size_sweep(events, holds, cost, fracs=POOL_FRACS, file_of=None, files=(), busy_k=10, busy_min=6):
    """(12-04, Jerome: size as % of pool, aim ~2%) every dip and the busy-pool bucket (>= busy_min active slots in
    the busy_k before N), each size as a fraction of the pool's SOL at entry, holds 2-6."""
    out = [f"DIP SIZE SWEEP (entry N+1; size = % of the pool's SOL at entry, constant-product impact on the buy AND "
           f"the sell, plus the {cost*100:g}% round-trip cost; mean/median %)",
           "Read: a size is tradable only if its median stays positive in both halves A/B and the files agree. "
           "'0%' = mid-to-mid (no impact)."]
    groups = [("all dips", events),
              (f"busy pools (>= {busy_min} active slots in the {busy_k} before N)",
               [e for e in events if e["act"].get(busy_k, 0) >= busy_min])]
    for h in holds:
        out.append("")
        out.append(f"== hold {h} ==")
        for lab, evs in groups:
            rows = [(e["pool"], e["mint"], e["res"][h][0], e["res"][h][1]) for e in evs if h in e["res"]]
            out.append(f"-- {lab}: n {len(rows)}, pools {len({r[0] for r in rows})} --")
            if not rows:
                continue
            out += _size_rows(rows, cost, fracs, file_of, files)
    return out


def _size_rows(rows, cost, fracs, file_of=None, files=()):
    """One line per size (0 = mid-to-mid): n, mean, median, win, split-half medians, per file."""
    out = ["size      n   mean  median  win%   half A med  B med   per file (n mean/med)"]
    for fr in (0.0,) + tuple(fracs):
        rets = [r for _, _, r, _ in rows] if fr == 0.0 else sized_frac(rows, cost, fr)
        pools = [p for p, _, r, leg in rows if r <= -0.999 or leg is not None] if fr else [p for p, *_ in rows]
        if not rets:
            continue
        ha = [x for p, x in zip(pools, rets) if _half(p) == 0]
        hb = [x for p, x in zip(pools, rets) if _half(p) == 1]
        ma = statistics.median(ha) * 100 if ha else float("nan")
        mb = statistics.median(hb) * 100 if hb else float("nan")
        parts = []
        for f in files if file_of else ():
            g = [x for p, x in zip(pools, rets) if file_of.get(p) == f]
            if g:
                parts.append(f"{f.rsplit('/', 1)[-1].replace('.jsonl', '')} {len(g)} {_mm(g).strip()}")
        out.append(f"{fr*100:4.1f}% {len(rets):5d} {statistics.fmean(rets)*100:+6.1f}  "
                   f"{statistics.median(rets)*100:+6.1f} {100*sum(x > 0 for x in rets)/len(rets):5.0f}"
                   f"   {ma:+6.1f}   {mb:+6.1f}   " + " | ".join(parts))
    return out


SOL_BUCKETS = ((20, 50), (50, 100), (100, 200), (200, 500), (500, float("inf")))


def dip_pool_size(events, holds, cost, fracs=(0.005, 0.01), file_of=None, files=(), busy_k=10, busy_min=6,
                  bands=None):
    """(12-04, Jerome: segment by pool size) dips bucketed by move band x the pool's SOL reserve at N, for all dips
    and busy pools, with the size rows (mid-to-mid, then each fraction of pool SOL). `bands` = [(lo, hi)] on the
    down move (default: one band holding every event). Jerome's hypothesis: 20-30% pays in small pools, 10-20% in
    large ones."""
    bands = bands or [(0.0, float("inf"))]
    out = ["DIP BY POOL SIZE x MOVE BAND (pool SOL reserve at N; entry N+1; size rows = % of pool SOL at entry, "
           f"constant-product impact on both legs plus the {cost*100:g}% cost; mean/median %)",
           "Each band x size cell is a small sample: trust one only if both halves A/B and the files agree."]
    sets = [("all dips", events),
            (f"busy pools (>= {busy_min} active slots in the {busy_k} before N)",
             [e for e in events if e["act"].get(busy_k, 0) >= busy_min])]
    for h in holds:
        for blo, bhi in bands:
            out.append("")
            out.append(f"== hold {h}  DOWN {_band_label(blo, bhi)} ==")
            for lab, evs in sets:
                out.append(f"#### {lab}")
                for lo, hi in SOL_BUCKETS:
                    rows = [(e["pool"], e["mint"], e["res"][h][0], e["res"][h][1]) for e in evs
                            if h in e["res"] and e.get("sol") is not None and lo <= e["sol"] < hi
                            and blo <= e["mv"] < bhi]
                    name = f"{lo:g}-{'inf' if hi == float('inf') else f'{hi:g}'} SOL"
                    out.append(f"-- {name}: n {len(rows)}, pools {len({r[0] for r in rows})} --")
                    if rows:
                        out += _size_rows(rows, cost, fracs, file_of, files)
    return out


BACKRUN_ENTRIES = (("right after the sell (same slot)", 0), ("3 txs later (same slot)", 3), ("N+1 (front, = end of N)", None))


def _is_merge(rec):
    """A capture merge carries Helius price anchors (token delta 0, no payer) and only end-of-slot reserves on its
    rows, so it has no intra-slot order. Helius history recs (launch_record, the flows cache) are per tx, in block
    order (getTransactionsForAddress sortOrder asc)."""
    return any(t[3] == 0.0 and t[2] is None for t in rec.get("txs") or [])


def collect_backrun(have, metas, lo, hi, holds, cost, busy_k=10):
    """(12-04, Jerome: get in right after the sell, in the same slot) The live trigger's own event, per tx: the
    first tx in slot N whose post-tx price is lo..hi below the previous active slot's end price (min SOL, pull and
    token-collapse checks as dip_trigger). Entries: right behind that tx, 3 txs later in N (or the end of N if
    fewer remain), and the front of N+1 (= end of N). Every entry exits at the end of N+h, so the rows differ only
    in the entry price. Trap (-100%) if the SOL reserve falls to <= half the entry's SOL anywhere from the entry
    to the exit, or an LP pull lands in [N, N+h]. Capture merges have no intra-slot order and are skipped.
    Returns (events, stats); event = {pool, mint, act, sol, rest, close_in_band, res: {(entry, h): (ret, leg)}}."""
    stats = {"pools_per_tx": 0, "pools_merge": 0, "events": 0}
    out = []
    for m in metas:
        rec = have.get(m["pool"])
        if not rec:
            continue
        if _is_merge(rec):
            stats["pools_merge"] += 1
            continue
        flow = fl.slot_flow(rec)
        if not flow:
            continue
        stats["pools_per_tx"] += 1
        slots, pull = flow["slots"], flow["pull_slot"]
        kept = {x["slot"] for x in slots}
        by_slot = defaultdict(list)
        for t in rec["txs"]:
            if t[1] is None or (len(t) > 8 and t[8]):
                continue
            if t[5] and t[5] > 0 and t[6] is not None:
                by_slot[t[1]].append((float(t[6]), float(t[5])))         # (sol after, tok after), block order
        traded = [x["slot"] for x in slots if _traded(x)]
        for i in range(1, len(slots)):
            n = slots[i]["slot"]
            prev = slots[i - 1]
            if n not in kept or not prev.get("price") or not prev.get("sol") or not prev.get("tok"):
                continue
            seq = by_slot.get(n) or []
            j = None
            for k, (sol, tok) in enumerate(seq):
                mv = (sol / tok) / prev["price"] - 1.0
                if lo <= -mv < hi:
                    j = k
                    break
            if j is None:
                continue
            sol_j, tok_j = seq[j]
            if sol_j < fl.MIN_SOL_RES or sol_j <= fl.PULL_DROP_FRAC * prev["sol"] or tok_j < 0.15 * prev["tok"]:
                continue
            p_end = slots[i]["price"]
            close = p_end / prev["price"] - 1.0
            res = {}
            for lab, extra in BACKRUN_ENTRIES:
                if extra is None:
                    pe, se, s_from = p_end, slots[i]["sol"], n + 1
                else:
                    jj = j + extra
                    if jj < len(seq):
                        se, tk = seq[jj]
                        pe, s_from = se / tk, n
                    else:
                        pe, se, s_from = p_end, slots[i]["sol"], n + 1
                for h in holds:
                    px, sx = fl._price_at(slots, n + h), fl._sol_at(slots, n + h)
                    if not px or not se:
                        continue
                    trapped = pull is not None and n <= pull <= n + h
                    if fl.PULL_GUARD and not trapped:
                        floor = fl.PULL_DROP_FRAC * se
                        trapped = any(s_from <= x["slot"] <= n + h and x.get("sol") is not None and x["sol"] <= floor
                                      for x in slots) or (s_from == n and slots[i]["sol"] is not None
                                                          and slots[i]["sol"] <= floor)
                    if trapped:
                        res[(lab, h)] = (-1.0, None)
                    else:
                        g = px / pe
                        res[(lab, h)] = (max(-1.0, min(g - 1.0 - cost, fl.RET_CAP)), (g, se, sx))
            if not res:
                continue
            stats["events"] += 1
            out.append({"pool": m["pool"], "mint": m.get("token_mint"), "sol": sol_j,
                        "act": {busy_k: sum(1 for x in traded if n - busy_k <= x < n)},
                        "rest": p_end / (sol_j / tok_j) - 1.0, "close_in_band": lo <= -close < hi, "res": res})
    return out, stats


def dip_backrun(events, stats, holds, cost, fracs=(0.005, 0.01), file_of=None, files=(), busy_k=10, busy_min=6):
    out = ["SAME-SLOT ENTRY (backrun) vs N+1. Event = the live trigger's: first tx in slot N whose price is in the "
           "band vs the previous slot's end. Every entry exits at the end of N+h; size rows = % of pool SOL at entry "
           f"(constant-product impact both legs) plus the {cost*100:g}% cost; mean/median %.",
           f"pools with per-tx order {stats['pools_per_tx']}, capture merges skipped (no intra-slot order) "
           f"{stats['pools_merge']}, events {stats['events']}"]
    if events:
        rest = [e["rest"] for e in events]
        out.append(f"rest of slot N after the trigger tx (end of N / trigger price - 1): mean {statistics.fmean(rest)*100:+.1f}% "
                   f"median {statistics.median(rest)*100:+.1f}%  fell further {100*sum(r < 0 for r in rest)/len(rest):.0f}%  "
                   f"bounced {100*sum(r > 0 for r in rest)/len(rest):.0f}%  |  still in band at the close of N "
                   f"{100*sum(e['close_in_band'] for e in events)/len(events):.0f}%")
    sets = [("all dips", events),
            (f"busy pools (>= {busy_min} active slots in the {busy_k} before N)",
             [e for e in events if e["act"].get(busy_k, 0) >= busy_min])]
    for h in holds:
        out.append("")
        out.append(f"== exit at the end of N+{h} ==")
        for lab, evs in sets:
            out.append(f"#### {lab}")
            for ent, _ in BACKRUN_ENTRIES:
                rows = [(e["pool"], e["mint"], *e["res"][(ent, h)]) for e in evs if (ent, h) in e["res"]]
                out.append(f"-- entry {ent}: n {len(rows)}, pools {len({r[0] for r in rows})} --")
                if rows:
                    out += _size_rows(rows, cost, fracs, file_of, files)
    return out


def _pct(x):
    return "   -  " if x is None else f"{x * 100:+6.1f}"


def render(trades, fires, bands, offsets, holds, n_pools, cost=fl.DEFAULT_COST_PCT / 100.0):
    out = [f"ABS-MOVE LEAD CHECK  pools {n_pools}  guard: pull_guard {'ON' if fl.PULL_GUARD else 'OFF'} "
           f"(min SOL {fl.MIN_SOL_RES:g}, trap <= {1 - fl.PULL_DROP_FRAC:.0%} of SOL at N), artifact drop "
           f"{'ON' if fl.DROP_ARTIFACTS else 'OFF'}  |  mid-to-mid, untouched pools: hypothesis only"]
    for band in bands:
        lab = f"{band[0]*100:.0f}-{'inf' if band[1] == float('inf') else f'{band[1]*100:.0f}'}%"
        for d in ("up", "down", "all"):
            dirs = ("up", "down") if d == "all" else (d,)
            nf = sum(len(fires.get((band, x), ())) for x in dirs)
            fp = len({p for x in dirs for p, _ in fires.get((band, x), ())})
            out.append("")
            out.append(f"== band {lab}  {d.upper()}  fires {nf} in {fp} pools ==")
            out.append("entry hold     n pools tok   mean  median  win% rug%  poolavg  ex-top1 ex-top3  top1% top3%")
            for off in offsets:
                for h in holds:
                    rows = [t for x in dirs for t in trades.get((band, x, off, h), [])]
                    b = breadth(rows)
                    if not b["n"]:
                        out.append(f"N+{off}   h{h:<3}     0")
                        continue
                    out.append(f"N+{off}   h{h:<3} {b['n']:5d} {b['pools']:5d} {b['tokens']:3d} {_pct(b['mean'])} "
                               f"{_pct(b['median'])} {b['win']:5.0f} {b['rug']:4.0f}  {_pct(b['pool_mean'])}   "
                               f"{_pct(b['ex_top1'])}  {_pct(b['ex_top3'])}  {b['top1_share']:5.0f} {b['top3_share']:5.0f}")
        rows = [t for x in ("up", "down") for t in trades.get((band, x, offsets[0], holds[-1]), [])]
        b = breadth(rows)
        if b["n"]:
            out.append(f"top pools at N+{offsets[0]} h{holds[-1]} (pool, summed ret, trades): "
                       + "; ".join(f"{p[:8]}.. {s * 100:+.0f}% x{k}" for p, s, k in b["top_pools"]))
    out += render_stress(trades, bands, offsets, holds, cost)
    out.append("")
    out.append("Read: a lead is broad if poolavg and ex-top3 stay positive and top3% is well under 100; it survives "
               "feed lag if N+2/N+3 keep a positive median; it is "
               "tradable at a size only if that SOL-impact column keeps a positive median.")
    return "\n".join(out)


def _holds(s):
    if "-" in s:
        a, b = s.split("-")
        return tuple(range(int(a), int(b) + 1))
    return tuple(int(x) for x in s.split(","))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tradingbot.absmove_lead", description=__doc__.split("\n")[0])
    ap.add_argument("--flows", nargs="+", help="one or more merged flows files (first file wins on a shared pool)")
    ap.add_argument("--export-cache", metavar="WATCH_DB", help="write watch.db's watch_flurry cache to --out")
    ap.add_argument("--out")
    ap.add_argument("--bands", default="0.2,0.3", help="band edges; last band is open (0.2,0.3 = 20-30%%, 30%%+)")
    ap.add_argument("--offsets", default="1,2,3", help="entry at the front of N+k")
    ap.add_argument("--holds", default="1-6")
    ap.add_argument("--min-sol-res", type=float, default=20.0)
    ap.add_argument("--cost-pct", type=float, default=fl.DEFAULT_COST_PCT)
    ap.add_argument("--no-pull-guard", action="store_true")
    ap.add_argument("--band-sweep", action="store_true", help="sweep lo-hi move bands on one side (entry N+1)")
    ap.add_argument("--sweep-side", choices=("down", "up"), default="down")
    ap.add_argument("--sweep-holds", default="2,3")
    ap.add_argument("--min-n", type=int, default=40)
    ap.add_argument("--min-pools", type=int, default=25)
    ap.add_argument("--dip-filters", action="store_true",
                    help="recent-activity and repeat-dip filters on the down band --dip-band (entry N+1)")
    ap.add_argument("--dip-band", default="0.2,0.3", help="lo,hi of the down move for --dip-filters")
    ap.add_argument("--dip-holds", default="2,3")
    ap.add_argument("--dip-backrun", action="store_true",
                    help="entry right behind the dip's sell in slot N (and 3 txs later) vs N+1; per-tx recs only")
    ap.add_argument("--dip-pool-size", action="store_true",
                    help="dips bucketed by pool SOL at N (20-50/50-100/100-200/200-500/500+), 0.5%% and 1%% size rows")
    ap.add_argument("--dip-bands", help="band edges for --dip-pool-size, e.g. 0.1,0.2,0.3,inf (overrides --dip-band)")
    ap.add_argument("--dip-tp", action="store_true",
                    help="early take-profit at the end of N+1/N+2 (targets --tp-targets) vs fixed hold 2/3")
    ap.add_argument("--tp-targets", default="0.01,0.02,0.03", help="net take-profit targets for --dip-tp")
    ap.add_argument("--multi-dips", action="store_true",
                    help="drops of --dip-band spread over 2-3 active slots (--dip-spans) ending at N, entry N+1")
    ap.add_argument("--dip-spans", default="2,3", help="active-slot spans for --multi-dips")
    ap.add_argument("--dip-window", type=int, default=10, help="max real slots a --multi-dips span may cover")
    ap.add_argument("--dip-size-sweep", action="store_true",
                    help="size as %% of pool SOL (0.2-3%%) for all dips and busy pools, holds --dip-holds")
    a = ap.parse_args(argv)
    if a.export_cache:
        if not a.out:
            ap.error("--export-cache needs --out")
        return export_cache(a.export_cache, a.out)
    if not a.flows:
        ap.error("--flows is required")
    edges = sorted(float(x) for x in a.bands.split(",") if x.strip())
    bands = list(zip(edges, edges[1:] + [float("inf")]))
    offsets = tuple(int(x) for x in a.offsets.split(","))
    holds = _holds(a.holds)
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = (not a.no_pull_guard), True, a.min_sol_res
        comb = Combined(a.flows)
        if a.band_sweep:
            hs = _holds(a.sweep_holds)
            ev = collect_side(comb, comb.metas, a.sweep_side, hs, a.cost_pct / 100.0, min(SWEEP_LO))
            text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
                + f"side {a.sweep_side.upper()}  pools {len(comb.metas)}  guard {'ON' if fl.PULL_GUARD else 'OFF'} " \
                  f"(min SOL {fl.MIN_SOL_RES:g})  |  mid-to-mid, untouched pools: hypothesis only\n" \
                + "\n".join(band_sweep(ev, hs, a.cost_pct / 100.0, a.min_n, a.min_pools, 5, comb.file_of,
                                       [p for p, _, _ in comb.per_file]))
            print(text, flush=True)
            return text
        if a.dip_backrun:
            lo, hi = (float(x) for x in a.dip_band.split(","))
            hs = _holds(a.dip_holds)
            ev, st = collect_backrun(comb, comb.metas, lo, hi, hs, a.cost_pct / 100.0)
            text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
                + f"DOWN {_band_label(lo, hi)}  pools {len(comb.metas)}  guard {'ON' if fl.PULL_GUARD else 'OFF'} " \
                  f"(min SOL {fl.MIN_SOL_RES:g})  |  untouched pools: hypothesis only\n" \
                + "\n".join(dip_backrun(ev, st, hs, a.cost_pct / 100.0, (0.005, 0.01), comb.file_of,
                                        [p for p, _, _ in comb.per_file]))
            print(text, flush=True)
            return text
        if a.dip_pool_size:
            lo, hi = (float(x) for x in a.dip_band.split(","))
            bands = None
            if a.dip_bands:
                ed = [float(x) for x in a.dip_bands.split(",")]
                bands = list(zip(ed, ed[1:]))
                lo, hi = ed[0], ed[-1]
            hs = _holds(a.dip_holds)
            ev = collect_dips(comb, comb.metas, lo, hi, hs, a.cost_pct / 100.0)
            text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
                + f"DOWN {_band_label(lo, hi)}  pools {len(comb.metas)}  dips {len(ev)}  guard " \
                  f"{'ON' if fl.PULL_GUARD else 'OFF'} (min SOL {fl.MIN_SOL_RES:g})  |  untouched pools: " \
                  f"hypothesis only\n" \
                + "\n".join(dip_pool_size(ev, hs, a.cost_pct / 100.0, (0.005, 0.01), comb.file_of,
                                          [p for p, _, _ in comb.per_file], bands=bands))
            print(text, flush=True)
            return text
        if a.dip_tp:
            lo, hi = (float(x) for x in a.dip_band.split(","))
            ev = collect_dips(comb, comb.metas, lo, hi, (1, 2, 3), a.cost_pct / 100.0)
            tps = tuple(float(x) for x in a.tp_targets.split(","))
            text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
                + f"DOWN {_band_label(lo, hi)}  pools {len(comb.metas)}  dips {len(ev)}  guard " \
                  f"{'ON' if fl.PULL_GUARD else 'OFF'} (min SOL {fl.MIN_SOL_RES:g})  |  untouched pools: " \
                  f"hypothesis only\n" \
                + "\n".join(dip_tp(ev, a.cost_pct / 100.0, tps, (0.0, 0.002, 0.005), comb.file_of,
                                   [p for p, _, _ in comb.per_file]))
            print(text, flush=True)
            return text
        if a.multi_dips:
            lo, hi = (float(x) for x in a.dip_band.split(","))
            hs = _holds(a.dip_holds)
            spans = tuple(int(x) for x in a.dip_spans.split(","))
            ev = collect_multidips(comb, comb.metas, lo, hi, spans, hs, a.cost_pct / 100.0, a.dip_window)
            text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
                + f"DOWN {_band_label(lo, hi)} over {a.dip_spans} active slots (<= {a.dip_window} slots)  pools " \
                  f"{len(comb.metas)}  guard {'ON' if fl.PULL_GUARD else 'OFF'} (min SOL {fl.MIN_SOL_RES:g})  |  " \
                  f"mid-to-mid, untouched pools: hypothesis only\n" \
                + "\n".join(multi_dips(ev, spans, hs, a.cost_pct / 100.0, comb.file_of,
                                       [p for p, _, _ in comb.per_file]))
            print(text, flush=True)
            return text
        if a.dip_size_sweep:
            lo, hi = (float(x) for x in a.dip_band.split(","))
            hs = _holds(a.dip_holds)
            ev = collect_dips(comb, comb.metas, lo, hi, hs, a.cost_pct / 100.0)
            text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
                + f"DOWN {_band_label(lo, hi)}  pools {len(comb.metas)}  dips {len(ev)}  guard " \
                  f"{'ON' if fl.PULL_GUARD else 'OFF'} (min SOL {fl.MIN_SOL_RES:g})  |  mid-to-mid + modelled " \
                  f"impact, untouched pools: hypothesis only\n" \
                + "\n".join(dip_size_sweep(ev, hs, a.cost_pct / 100.0, POOL_FRACS, comb.file_of,
                                           [p for p, _, _ in comb.per_file]))
            print(text, flush=True)
            return text
        if a.dip_filters:
            lo, hi = (float(x) for x in a.dip_band.split(","))
            hs = _holds(a.dip_holds)
            ev = collect_dips(comb, comb.metas, lo, hi, hs, a.cost_pct / 100.0)
            text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
                + f"DOWN {_band_label(lo, hi)}  pools {len(comb.metas)}  dips {len(ev)}  guard " \
                  f"{'ON' if fl.PULL_GUARD else 'OFF'} (min SOL {fl.MIN_SOL_RES:g})  |  mid-to-mid, untouched " \
                  f"pools: hypothesis only\n" \
                + "\n".join(dip_filters(ev, hs, a.cost_pct / 100.0, ACT_KS, comb.file_of,
                                        [p for p, _, _ in comb.per_file]))
            print(text, flush=True)
            return text
        trades, fires = collect(comb, comb.metas, bands, offsets, holds, a.cost_pct / 100.0)
        text = "\n".join(f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file) + "\n" \
            + render(trades, fires, bands, offsets, holds, len(comb.metas), a.cost_pct / 100.0)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    print(text, flush=True)
    return text


if __name__ == "__main__":
    main()
