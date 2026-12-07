"""Up-move predictor hunt, step 2 (12-07, Jerome: "full force of Claude behind searching for profitable up-move
predictors in hand-made pools"): ONE per-slot feature table over every pool we have, plus a univariate scan.
Read only, no API; runs on the Mac (numpy + the repo's study helpers).

Rows: every active slot N with pool age <= --max-age s (0.4 s/slot from the pool's first recorded slot) and pool
SOL >= 20 at N, in every pool of the combined flows files (absmove_lead.Combined: first file holding a pool wins,
capture merges trimmed at the last Helius price). Same candidate set and trade spec as research/tenx/ceiling180.py
(N+1 rows), so step 1's ceiling and this table line up.

Labels (per hold h in 2, 3, 4; buy at the front of N+1 = end-of-N price, sell lands h slots after the buy = end of
N+h): g_h = exit price / entry price, sx_h = pool SOL at the exit, trap_h = 1 for a rug (LP pull in the hold with
3-slot slack incl. the scorer's pulled_ts, or SOL <= 50% of SOL at N during the hold). The sized net return at any
size f of pool SOL is then  sized(g, f, sol0, sx) = g / ((1+f)(1+f sol0 g/sx)) - 1 - 1%  (-100% on a trap), the
same constant-product formula as ceiling180 / joint_gate; SOL made = sized x f x sol0 - fixed cost. A hold whose
exit is past the record is NaN (only hold 2 must exist for a row to be kept, unless it is a trap).

Features at N (causal: only data through the end of slot N; wallet history only from pools earlier in create_ts
order), see FEATS: pool age / size / growth from seed, time of day, price moves over 1..50 slots and since start,
drawdown from the high and rise from the low so far, realised volatility, activity and gaps, slot-N detail (buys,
sells, sizes, biggest buy, txs, in-slot price range, first / last tx side), flow windows of 3 / 10 / 30 slots
(buys, sells, buy/sell/net SOL over pool SOL, new / retail / bot / distinct buyers), price legs (ups in the last
4 / 8 legs, run lengths, the 4-leg clock), buyer history at N, an operator proxy (the pool's most active payer so
far: share of txs, txs and sells in the last 10 slots), pool totals so far, big-buy recency.

Output: --out table.npz (X float32 [rows x feats], feats, pool index, slot, create_ts, file_id, sol0, labels)
+ the univariate scan on stdout: for each feature, rows split into deciles by the EARLY half's cuts (pools by
create_ts), mean sized return and SOL/trade net of --fixed-sol in the best decile on the early half and the late
half, at the --scan-hold / --scan-frac spec (default hold 3, 2% of pool SOL: Jerome's trade size, 12-07). A feature 'holds' only if its best decile (picked on the early half)
is positive net of the fixed cost on BOTH halves. Untouched pools, mid-to-mid: a hypothesis generator only.

    python research/upmove/build_table.py --flows flows-hist.jsonl flows-cache.jsonl ourflows-ABC-cov.jsonl \
        ourflows-lut.jsonl ourflows.jsonl ourflows-full.jsonl [--pulled pulled_all.json] --out table.npz > table.out
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import os
import sys
from collections import Counter

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))
from tradingbot import absmove_lead as al  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402

HOLDS = (2, 3, 4)
COST = 0.01
MIN_SOL = 20.0
SLOT_S = 0.4
PULL_SLACK = 3
CLIP_LO, CLIP_HI = -0.95, 3.0
BIG_BUY = 0.01            # a 'big buy' = >= 1% of pool SOL

FEATS = [
    # pool
    "age_s", "log_sol", "log_seed", "sol_vs_seed", "hour_sin", "hour_cos", "weekend",
    # price path
    "mv1", "mv2", "mv3", "mv5", "mv10", "mv20", "mv50", "from_start", "dd_high", "up_low", "vol10", "vol30",
    # activity
    "gap_prev", "act5", "act10", "act30", "log_active_so_far", "log_tx_so_far",
    # slot N
    "nb_n", "ns_n", "buyrel_n", "sellrel_n", "maxbuy_rel_n", "ntx_n", "range_n", "last_buy_n", "first_buy_n",
    # flow windows
    "nb3", "ns3", "buyrel3", "sellrel3", "netrel3", "newb3", "retail3", "bot3", "distinct3",
    "nb10", "ns10", "buyrel10", "sellrel10", "netrel10", "newb10", "retail10", "bot10", "distinct10",
    "nb30", "ns30", "buyrel30", "sellrel30", "netrel30", "newb30", "retail30", "bot30", "distinct30",
    # legs
    "ups4", "ups8", "run_up", "run_dn", "clock4", "last_leg",
    # buyer history at N
    "buyer_hist_mean", "buyer_hist_max",
    # operator proxy
    "top_share", "top_tx10", "top_sell10",
    # pool totals so far
    "log_uniq_buyers", "retail_so_far", "cum_buy_seed", "cum_sell_seed",
    # big buys
    "since_big", "big10",
]
F = {n: i for i, n in enumerate(FEATS)}


def sized(g, frac, sol0, sx, cost=COST):
    """Net return of a buy of frac x pool SOL with constant-product impact on both legs (= ceiling180.sized)."""
    return np.maximum(-1.0, np.minimum(g / ((1 + frac) * (1 + frac * sol0 * g / sx)) - 1.0 - cost, fl.RET_CAP))


def returns(lab, h, frac, sol0, cost=COST):
    """Sized net return array for hold h (NaN where the hold has no exit), traps = -1."""
    g, sx, tr = lab[f"g{h}"], lab[f"sx{h}"], lab[f"trap{h}"]
    with np.errstate(invalid="ignore", divide="ignore"):
        r = sized(g, frac, sol0, np.where(sx > 0, sx, sol0), cost)
    r = np.where(tr > 0, -1.0, r)
    return np.where(np.isnan(g) & (tr == 0), np.nan, r)


def _clip(x):
    return max(CLIP_LO, min(CLIP_HI, x))


def _tx_info(rec, keep):
    """Per slot: [ntx, first_kind, last_kind, pmin, pmax, [(payer, kind)]] from the raw rows (kind 1 buy, -1 sell)."""
    vq = (rec.get("vq") or 0) / 1e9 if fl.USE_VQ else 0.0
    out = {}
    for r in rec.get("txs") or []:
        n = r[fl._SLOT]
        if n is None or n not in keep or (len(r) > fl._FAILED and bool(r[fl._FAILED])):
            continue
        k = fl.classify(r[fl._TOKD] or 0.0, r[fl._SOLD] or 0.0)
        kind = 1 if k == "buy" else (-1 if k == "sell" else 0)
        d = out.get(n)
        if d is None:
            d = out[n] = [0, 0, 0, None, None, []]
        d[0] += 1
        if kind and not d[1]:
            d[1] = kind
        if kind:
            d[2] = kind
        tok, sol = r[fl._TOKA], r[fl._SOLA]
        if tok and tok > 0 and sol is not None:
            p = (float(sol) + vq) / float(tok)
            d[3] = p if d[3] is None else min(d[3], p)
            d[4] = p if d[4] is None else max(d[4], p)
        if kind:
            d[5].append((r[fl._PAYER], kind))
    return out


def pool_table(rec, create_ts, prior, pulled_ts, max_age_slots):
    """(rows [feature lists], meta [(slot, age_s, sol0)], labels {g2.., sx2.., trap2..}, buyers set)."""
    flow = fl.slot_flow(rec)
    if not flow:
        return [], [], None, set()
    slots, pull = flow["slots"], flow["pull_slot"]
    first = slots[0]["slot"]
    if pulled_ts and create_ts:
        est = first + int((float(pulled_ts) - float(create_ts)) / SLOT_S)
        if est >= first:
            pull = est if pull is None else min(pull, est)
    sl = [s["slot"] for s in slots]
    px = [s["price"] for s in slots]
    sol_cf, last = [], None
    for s in slots:
        if s.get("sol") is not None:
            last = s["sol"]
        sol_cf.append(last)
    seed = next((x for x in sol_cf if x), None)
    p_first = px[0]
    tx = _tx_info(rec, set(sl))
    end = sl[-1]
    try:
        hour = dt.datetime.fromtimestamp(float(create_ts), dt.timezone.utc) if create_ts else None
    except (OverflowError, OSError, ValueError):
        hour = None

    # prefix sums over active slots for O(1) windows
    m = len(slots)
    cols = ("nb", "ns", "bs", "ss", "newb", "retail", "bot", "ntx", "big")
    pre = {c: [0.0] * (m + 1) for c in cols}
    seen, uniq, top_cnt, payer_tx = set(), 0, 0, Counter()
    retail_so_far, cum_buy, cum_sell = 0, 0.0, 0.0
    legs, prev_p = [], None
    logret = []
    hi_p, lo_p = p_first, p_first
    last_big = None
    payer_hist = []           # per slot: list of (payer, kind)
    distinct_pre = []         # per slot: set of buyers in that slot
    rows, meta = [], []
    labs = {f"{k}{h}": [] for h in HOLDS for k in ("g", "sx", "trap")}
    tx_so_far, act_so_far = 0, 0

    def window_lo(n, k):
        return bisect.bisect_right(sl, n - k)

    def wsum(c, lo, i):
        return pre[c][i + 1] - pre[c][lo]

    def price_at(t):
        j = bisect.bisect_right(sl, t) - 1
        return px[j] if j >= 0 else None

    for i, s in enumerate(slots):
        n = s["slot"]
        sol = sol_cf[i] or 0.0
        buyers = [b for b in (s.get("buyers") or []) if b]
        newb = [b for b in buyers if b not in seen]
        retail = sum(1 for b in set(newb) if prior.get(b, 0) <= 1)
        bot = sum(1 for b in set(buyers) if prior.get(b, 0) >= 5)
        seen.update(buyers)
        uniq = len(seen)
        retail_so_far += retail
        info = tx.get(n) or [0, 0, 0, None, None, []]
        for p, _k in info[5]:
            if p:
                payer_tx[p] += 1
        payer_hist.append(info[5])
        distinct_pre.append(set(buyers))
        big = 1 if sol and s.get("max_buy", 0.0) >= BIG_BUY * sol else 0
        if big:
            last_big = n
        for c, v in (("nb", s["n_buys"]), ("ns", s["n_sells"]), ("bs", s["buy_sol"]), ("ss", s["sell_sol"]),
                     ("newb", len(set(newb))), ("retail", retail), ("bot", bot), ("ntx", info[0]), ("big", big)):
            pre[c][i + 1] = pre[c][i] + v
        cum_buy += s["buy_sol"]
        cum_sell += s["sell_sol"]
        tx_so_far += info[0]
        act_so_far += 1
        p_n = px[i]
        if prev_p:
            if p_n != prev_p:
                legs.append((n, 1 if p_n > prev_p else -1))
            logret.append(math.log(p_n / prev_p))
        prev_p = p_n
        hi_p, lo_p = max(hi_p, p_n), min(lo_p, p_n)

        if n - first > max_age_slots or not sol or sol < MIN_SOL:
            continue
        # labels
        lab, ok2 = {}, False
        for h in HOLDS:
            trap = 0
            if pull is not None and n < pull <= n + h + PULL_SLACK:
                trap = 1
            else:
                floor = (1.0 - fl.PULL_DROP_FRAC) * sol
                j = i + 1
                while j < m and sl[j] <= n + h:
                    if slots[j].get("sol") is not None and slots[j]["sol"] <= floor:
                        trap = 1
                        break
                    j += 1
            if trap:
                lab[h] = (float("nan"), float("nan"), 1)
                ok2 = ok2 or h == 2
                continue
            if n + h > end:
                lab[h] = (float("nan"), float("nan"), 0)
                continue
            j = bisect.bisect_right(sl, n + h) - 1
            sx = sol_cf[j] or sol
            lab[h] = (px[j] / p_n, sx, 0)
            ok2 = ok2 or h == 2
        if not ok2:
            continue

        def mv(k):
            p = price_at(n - k)
            return _clip(p_n / p - 1.0) if p else 0.0
        lo3, lo5, lo10, lo30 = window_lo(n, 3), window_lo(n, 5), window_lo(n, 10), window_lo(n, 30)
        gap = (n - sl[i - 1]) if i > 0 else 50
        l4, l8 = legs[-4:], legs[-8:]
        run_up = run_dn = 0
        for _, sg in reversed(legs):
            if sg > 0 and run_dn == 0:
                run_up += 1
            elif sg < 0 and run_up == 0:
                run_dn += 1
            else:
                break
        clock = 0.0
        if len(l4) == 4 and all(sg > 0 for _, sg in l4):
            gaps = [l4[k + 1][0] - l4[k][0] for k in range(3)]
            clock = 1.0 if min(gaps) >= 1 and max(gaps) - min(gaps) <= 1 else 0.0
        hist = [math.log1p(prior.get(b, 0)) for b in set(buyers)]
        top_p, top_n = (payer_tx.most_common(1)[0] if payer_tx else (None, 0))
        top_tx10 = top_sell10 = 0
        if top_p:
            for k in range(lo10, i + 1):
                for p, kd in payer_hist[k]:
                    if p == top_p:
                        top_tx10 += 1
                        top_sell10 += kd < 0
        f = [0.0] * len(FEATS)

        def put(name, v):
            f[F[name]] = float(v)
        put("age_s", (n - first) * SLOT_S)
        put("log_sol", math.log(sol))
        put("log_seed", math.log(seed) if seed else 0.0)
        put("sol_vs_seed", min(sol / seed, 20.0) if seed else 1.0)
        if hour is not None:
            hh = hour.hour + hour.minute / 60
            put("hour_sin", math.sin(2 * math.pi * hh / 24))
            put("hour_cos", math.cos(2 * math.pi * hh / 24))
            put("weekend", 1.0 if hour.weekday() >= 5 else 0.0)
        for k in (1, 2, 3, 5, 10, 20, 50):
            put(f"mv{k}", mv(k))
        put("from_start", _clip(p_n / p_first - 1.0))
        put("dd_high", p_n / hi_p - 1.0)
        put("up_low", _clip(p_n / lo_p - 1.0))
        put("vol10", float(np.std(logret[-10:])) if len(logret) >= 2 else 0.0)
        put("vol30", float(np.std(logret[-30:])) if len(logret) >= 2 else 0.0)
        put("gap_prev", min(gap, 50))
        put("act5", i + 1 - lo5)
        put("act10", i + 1 - lo10)
        put("act30", i + 1 - lo30)
        put("log_active_so_far", math.log(act_so_far))
        put("log_tx_so_far", math.log1p(tx_so_far))
        put("nb_n", min(s["n_buys"], 50))
        put("ns_n", min(s["n_sells"], 50))
        put("buyrel_n", min(s["buy_sol"] / sol, 1.0))
        put("sellrel_n", min(s["sell_sol"] / sol, 1.0))
        put("maxbuy_rel_n", min(s.get("max_buy", 0.0) / sol, 0.5))
        put("ntx_n", min(info[0], 50))
        put("range_n", _clip(info[4] / info[3] - 1.0) if info[3] and info[4] else 0.0)
        put("last_buy_n", info[2])
        put("first_buy_n", info[1])
        for k, lo in ((3, lo3), (10, lo10), (30, lo30)):
            put(f"nb{k}", min(wsum("nb", lo, i), 100))
            put(f"ns{k}", min(wsum("ns", lo, i), 100))
            b, sll = wsum("bs", lo, i) / sol, wsum("ss", lo, i) / sol
            put(f"buyrel{k}", min(b, 2.0))
            put(f"sellrel{k}", min(sll, 2.0))
            put(f"netrel{k}", max(-2.0, min(2.0, b - sll)))
            put(f"newb{k}", min(wsum("newb", lo, i), 60))
            put(f"retail{k}", min(wsum("retail", lo, i), 60))
            put(f"bot{k}", min(wsum("bot", lo, i), 60))
            put(f"distinct{k}", min(len(set().union(*distinct_pre[lo:i + 1])), 60))
        put("ups4", sum(1 for _, sg in l4 if sg > 0))
        put("ups8", sum(1 for _, sg in l8 if sg > 0))
        put("run_up", min(run_up, 20))
        put("run_dn", min(run_dn, 20))
        put("clock4", clock)
        put("last_leg", legs[-1][1] if legs else 0)
        put("buyer_hist_mean", float(np.mean(hist)) if hist else 0.0)
        put("buyer_hist_max", max(hist) if hist else 0.0)
        put("top_share", top_n / max(sum(payer_tx.values()), 1))
        put("top_tx10", min(top_tx10, 50))
        put("top_sell10", min(top_sell10, 50))
        put("log_uniq_buyers", math.log1p(uniq))
        put("retail_so_far", min(retail_so_far, 200))
        put("cum_buy_seed", min(cum_buy / seed, 20.0) if seed else 0.0)
        put("cum_sell_seed", min(cum_sell / seed, 20.0) if seed else 0.0)
        put("since_big", min(n - last_big, 200) if last_big is not None else 200)
        put("big10", wsum("big", lo10, i))
        rows.append(f)
        meta.append((n, (n - first) * SLOT_S, sol))
        for h in HOLDS:
            g, sx, tr = lab[h]
            labs[f"g{h}"].append(g)
            labs[f"sx{h}"].append(sx)
            labs[f"trap{h}"].append(tr)
    return rows, meta, labs, seen


def build(paths, pulled, max_age):
    comb = al.Combined(paths)
    metas = sorted(comb.metas, key=lambda mm: mm.get("create_ts") or 0)
    files = [p for p, _a, _b in comb.per_file]
    prior = Counter()
    X, POOL, SLOT, CT, FILE, AGE, SOL0 = [], [], [], [], [], [], []
    LAB = {f"{k}{h}": [] for h in HOLDS for k in ("g", "sx", "trap")}
    pools = []
    max_age_slots = int(max_age / SLOT_S)
    for k, mm in enumerate(metas):
        pool = mm["pool"]
        rec = comb.get(pool)
        if rec is None or not isinstance(rec, dict) or "txs" not in rec:
            continue
        ct = mm.get("create_ts") or rec.get("create_ts") or 0
        rows, meta, labs, buyers = pool_table(rec, ct, prior, pulled.get(pool), max_age_slots)
        for b in buyers:
            prior[b] += 1
        if not rows:
            continue
        pid = len(pools)
        pools.append(pool)
        X.append(np.asarray(rows, dtype=np.float32))          # per-pool float32 block (RAM: ~0.3 KB/row)
        for n, age, sol in meta:
            POOL.append(pid)
            SLOT.append(n)
            CT.append(float(ct))
            FILE.append(files.index(comb.file_of[pool]))
            AGE.append(age)
            SOL0.append(sol)
        for key in LAB:
            LAB[key].extend(labs[key])
        if (k + 1) % 1000 == 0:
            print(f"  {k + 1}/{len(metas)} pools read, {len(POOL)} rows", flush=True)
    out = {"X": np.concatenate(X) if X else np.zeros((0, len(FEATS)), np.float32), "feats": np.asarray(FEATS), "pool": np.asarray(POOL, dtype=np.int32),
           "slot": np.asarray(SLOT, dtype=np.int64), "create_ts": np.asarray(CT), "file_id": np.asarray(FILE, np.int8),
           "age": np.asarray(AGE, dtype=np.float32), "sol0": np.asarray(SOL0), "pools": np.asarray(pools),
           "files": np.asarray([os.path.basename(p) for p in files])}
    for key, v in LAB.items():
        out[key] = np.asarray(v, dtype=np.float64 if not key.startswith("trap") else np.int8)
    return out, comb


def halves(t):
    """Boolean 'early' mask: pools split in two by create_ts (row weights ignored, pool counts equal)."""
    pc = {}
    for p, c in zip(t["pool"], t["create_ts"]):
        pc.setdefault(int(p), c)
    order = sorted(pc, key=lambda p: pc[p])
    early = set(order[: len(order) // 2])
    return np.array([int(p) in early for p in t["pool"]])


def summary(t, fixed, fracs=(0.005, 0.01, 0.02)):
    n, npools = len(t["X"]), len(t["pools"])
    print(f"\nTABLE: {n} rows, {npools} pools, {len(FEATS)} features, rows per pool {n / max(npools, 1):.0f}")
    for i, f in enumerate(t["files"]):
        m = t["file_id"] == i
        print(f"  {f:26} {int(m.sum()):8d} rows  {len(np.unique(t['pool'][m])):6d} pools")
    wk = (t["create_ts"] // (7 * 86400)).astype(np.int64)
    print("  rows by week of pool creation (weeks with >= 50 pools):")
    for w in np.unique(wk):
        m = wk == w
        np_ = len(np.unique(t["pool"][m]))
        if np_ >= 50:
            d = dt.datetime.fromtimestamp(int(w) * 7 * 86400, dt.timezone.utc).strftime("%Y-%m-%d")
            print(f"    week of {d}: {int(m.sum()):8d} rows  {np_:5d} pools")
    print(f"\nLABELS (sized net of the 1% fee; SOL/trade also net of the {fixed:g} SOL fixed cost)")
    for h in HOLDS:
        for fr in fracs:
            r = returns(t, h, fr, t["sol0"])
            ok = ~np.isnan(r)
            sol = r[ok] * fr * t["sol0"][ok] - fixed
            print(f"  hold {h} size {100 * fr:g}%: n {int(ok.sum()):8d}  mean {100 * np.nanmean(r):+6.2f}%  "
                  f"med {100 * np.nanmedian(r):+6.2f}%  win {100 * np.mean(r[ok] > 0):4.1f}%  "
                  f"traps {100 * np.mean(r[ok] <= -0.999):4.2f}%  SOL/trade {sol.mean():+.4f}  "
                  f"net-winners {100 * np.mean(sol > 0):4.1f}%")


def scan(t, hold, frac, fixed, top=25):
    """Univariate scan: deciles by early-half cuts, best decile (by early-half mean) checked on the late half."""
    r = returns(t, hold, frac, t["sol0"])
    ok = ~np.isnan(r)
    early = halves(t)
    sol_net = r * frac * t["sol0"] - fixed
    print(f"\nUNIVARIATE SCAN  hold {hold}  size {100 * frac:g}%  fixed {fixed:g} SOL  (deciles by early-half cuts; "
          f"best decile = highest early-half mean; HOLDS = SOL/trade > 0 on both halves)")
    print(f"  base: early {stat(r[ok & early])}  |  late {stat(r[ok & ~early])}")
    res = []
    for j, name in enumerate(FEATS):
        x = t["X"][:, j]
        xe = x[ok & early]
        cuts = np.unique(np.quantile(xe, np.linspace(0.1, 0.9, 9)))
        d = np.searchsorted(cuts, x, side="right")
        best, bk = -9.0, None
        for k in np.unique(d):
            m = ok & early & (d == k)
            if m.sum() < 500:
                continue
            v = float(sol_net[m].mean())
            if v > best:
                best, bk = v, k
        if bk is None:
            continue
        me, ml = ok & early & (d == bk), ok & ~early & (d == bk)
        lo = cuts[bk - 1] if bk > 0 else -np.inf
        hi = cuts[bk] if bk < len(cuts) else np.inf
        res.append((name, lo, hi, me.sum(), r[me].mean(), sol_net[me].mean(), ml.sum(),
                    r[ml].mean() if ml.any() else np.nan, sol_net[ml].mean() if ml.any() else np.nan,
                    np.mean(r[ml] > 0) if ml.any() else np.nan))
    res.sort(key=lambda x: -(x[8] if x[8] == x[8] else -9))
    print(f"  {'feature':18} {'best bin (early cuts)':>24} | {'n early':>8} {'mean':>7} {'SOL/tr':>8} | "
          f"{'n late':>8} {'mean':>7} {'SOL/tr':>8} {'win':>5}")
    for name, lo, hi, ne, me_, se, nl, ml_, sl_, wl in res[:top]:
        tag = "  HOLDS" if se > 0 and sl_ > 0 else ""
        print(f"  {name:18} {lo:>11.4g}..{hi:<11.4g} | {ne:8d} {100 * me_:+6.2f}% {se:+.4f} | "
              f"{nl:8d} {100 * ml_:+6.2f}% {sl_:+.4f} {100 * wl:4.0f}%{tag}")
    n_hold = sum(1 for x in res if x[5] > 0 and x[8] > 0)
    print(f"  features whose best decile is net-positive on both halves: {n_hold} of {len(res)}")


def stat(xs):
    xs = np.asarray(xs)
    if len(xs) == 0:
        return "n 0"
    return "n %7d  mean %+6.2f%%  med %+6.2f%%  win %3.0f%%" % (len(xs), 100 * xs.mean(), 100 * np.median(xs),
                                                                 100 * (xs > 0).mean())


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--flows", nargs="+", help="flows files (build the table)")
    ap.add_argument("--table", help="load an existing table.npz instead of building (scan only)")
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0}")
    ap.add_argument("--out", default="table.npz")
    ap.add_argument("--max-age", type=float, default=180.0, help="pool age cap in seconds (default 180)")
    ap.add_argument("--fixed-sol", type=float, default=0.0025)
    ap.add_argument("--scan-hold", type=int, default=3)
    ap.add_argument("--scan-frac", type=float, default=0.02, help="size for the scan (Jerome 12-07: 2%% of pool)")
    a = ap.parse_args(argv)
    if a.table:
        z = np.load(a.table, allow_pickle=False)
        t = {k: z[k] for k in z.files}
    else:
        if not a.flows:
            ap.error("--flows or --table")
        pulled = json.load(open(a.pulled)) if a.pulled else {}
        saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, MIN_SOL
        try:
            print(f"building table: {len(a.flows)} files, pulled pools in file "
                  f"{sum(1 for v in pulled.values() if v)}, age <= {a.max_age:g} s", flush=True)
            t, _ = build(a.flows, pulled, a.max_age)
        finally:
            fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
        np.savez_compressed(a.out, **t)
        print(f"wrote {a.out} ({os.path.getsize(a.out) / 1e6:.0f} MB)", flush=True)
    summary(t, a.fixed_sol)
    scan(t, a.scan_hold, a.scan_frac, a.fixed_sol)


if __name__ == "__main__":
    main()
