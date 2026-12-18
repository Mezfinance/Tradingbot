"""Graduation snipe: buy the CURVE-COMPLETING step instead of buying the pool after the migration (Jerome 12-17).

FREE: reads files the 12-16 study already saved on the hx helper, no RPC.
  --base   grbase.jsonl   (gradcheck --baseline: pool reserves right after the migration tx = e0, after the first
                           buy = e1, and at +5 / +20 / +60 min = x5 / x20 / x60; vault balances)
  --timing grtiming.jsonl (gradcheck --timing --jito: completing tx, cranker, first buyer class, Jito bundle ids)
  --skip   flows-grad2.jsonl.skip (fetch_grad --migrations-only: every pumpswap pool of a 'pump' mint that was NOT
                           a 50-100 SOL migration, with its seed SOL) + --kept N (pools written to flows-grad2.jsonl)

Entry (completion buy): we buy the LAST S SOL of a standard pump curve. Curve constants (pump Global defaults):
virtual token 1,073,000,000, virtual SOL 30, real tokens 793,100,000, so the curve completes at virtual token
279,900,000 and virtual SOL 30 x 1073 / 279.9 = 115.0 (real SOL 85.0). Our tokens = constant product on those
virtual reserves for S / (1 + curve fee) SOL. Mayhem / non-standard coins are left out by the seed-token filter
(pool seed 1.9-2.2e8 tokens). Exit = whole bag sold into the pool's VAULT reserves at +5 / +20 / +60 min (as the
12-16 baseline), 1% sell fee, minus --fixed-sol (fees) and --tip-sol (Jito tip to land the bundle, a guess: we
have no price for winning the completion). Vault reserves are conservative: the pool prices as if its quote side
held ~85 SOL vs ~67 in the vault (boost virtual quote, unverified), so a sale may get more than shown.

The counterfactual we can't see: when WE complete, the completer's own bundle (complete + migrate + big buy)
fails, so a big first buy that rode in the migration's own Jito bundle probably does not come. Rows are split by
how the first buy arrived; for 'same bundle' pools the +5 min exit is optimistic and the 'opening' exit (sold
into the reserves right after the migration, nothing after it) is the floor.

    python gradcomplete.py --base grbase.jsonl --timing grtiming.jsonl [--skip flows-grad2.jsonl.skip --kept N]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics

VT0, VQ0, RT0 = 1_073_000_000.0, 30.0, 793_100_000.0
VT_END = VT0 - RT0                      # 279,900,000 tokens
K = VT0 * VQ0
VQ_END = K / VT_END                     # ~115.0 SOL
SELL_FEE = 0.01


def curve_tokens(S, fee_bps=125.0):
    """Tokens for the last S SOL (fee included in S) of a standard curve."""
    net = S / (1 + fee_bps / 1e4)
    vq_before = VQ_END - net
    if vq_before <= VQ0:
        return None
    return K / vq_before - VT_END


REAL_END = VQ_END - VQ0               # ~85.0 real SOL at completion


def sell(tok, res, boost=0.0):
    """Proceeds of selling tok into (X vault SOL, Y tokens); boost = virtual SOL added to X for pricing (capped at X)."""
    X, Y = res
    if not X or not Y or X <= 0 or Y <= 0:
        return None
    return min(X, (1 - SELL_FEE) * (X + boost) * tok / (Y + tok))


def pool_buy_tokens(S, res, boost=0.0):
    X, Y = res
    return (1 - SELL_FEE) * Y * S / (X + boost + S)


def load(path):
    out = {}
    if path and os.path.exists(path):
        for line in open(path):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("pool"):
                out[r["pool"]] = r
    return out


def _err(v):
    """A failed Jito lookup ('err ...'). None = looked up, tx not in any bundle (12-17 fix: None was counted as an
    error, so 71 pools whose migration had no bundle sat in 'lookup err' instead of 'own/none')."""
    return isinstance(v, str) and v.startswith("err")


def merge_bundles(timing, bund):
    """Overwrite grtiming's mig_bundle / big_bundle with bundlefix's retried lookups (same pool), unless bundlefix
    still has an error there. Returns how many pools changed class input."""
    n = 0
    for pool, r in bund.items():
        t = timing.get(pool)
        if not t:
            continue
        ch = False
        for k in ("mig_bundle", "big_bundle", "done_bundle"):
            if k in r and not (isinstance(r[k], str) and r[k].startswith("err")) and t.get(k) != r[k]:
                t[k] = r[k]
                ch = True
        n += ch
    return n


def bundle_kind(t):
    if not t:
        return "no timing row"
    if not t.get("big_sig"):
        return "no first buy"
    mb, bb = t.get("mig_bundle"), t.get("big_bundle")
    if "mig_bundle" not in t or _err(mb) or _err(bb):
        return "bundle lookup error"
    if bb and bb == mb:
        return "big buy SAME bundle as migration"
    return "big buy own bundle / none"


def line(name, rs, S):
    if len(rs) < 3:
        return f"    {name:34s} n {len(rs):3d}"
    h = len(rs) // 2
    srt = sorted(rs)
    return (f"    {name:34s} n {len(rs):3d}  mean {100 * statistics.mean(rs):+7.1f}%  median "
            f"{100 * statistics.median(rs):+7.1f}%  win {100 * sum(x > 0 for x in rs) / len(rs):3.0f}%  "
            f"SOL/trade {S * statistics.mean(rs):+6.2f}  ex-top3 {100 * statistics.mean(srt[:-3]) if len(rs) > 5 else 0:+6.1f}%"
            f"  halves {100 * statistics.mean(rs[:h]):+6.1f} / {100 * statistics.mean(rs[h:]):+6.1f}")


SLOT_S = 0.4                          # seconds per slot, for labels only


def _open(path):
    import gzip
    return gzip.open(path, "rt") if path.endswith(".gz") else open(path)


def flow_rows(rec):
    """The successful rows of one fetch_grad record, slot order (the same filter as flow_exits)."""
    rows = [x for x in (rec.get("txs") or []) if x and len(x) > 6 and x[1] is not None
            and not (len(x) > 8 and x[8]) and x[5] and x[6] is not None]
    rows.sort(key=lambda x: (x[1], x[0]))
    return rows


def flow_exits(paths, pools, holds):
    """FREE: per pool in `pools`, the pool's vault reserves (SOL, tokens) after the last successful tx at or before
    the end of slot C + h for each h in `holds` (C = the migration's slot = the pool's first successful row), from the
    fetch_grad flows files (rows [sec, slot, payer, tokd, sold, tok_after, sol_after, vis, failed], first ~180 s).
    A hold past the file's window is left out (needs the RPC minutes from gradcheck --base-min). Streams the file:
    one line in memory at a time. Returns {pool: {"C": slot, "e0": (X, Y), "last_slot": s, "h": {h: (X, Y)}}}."""
    out = {}
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        with _open(path) as fh:
            for line_ in fh:
                if '"pool"' not in line_:
                    continue
                try:
                    r = json.loads(line_)
                except ValueError:
                    continue
                pool = r.get("pool")
                if pool not in pools or pool in out:
                    continue
                rows = flow_rows(r.get("rec") or {})
                if not rows:
                    continue
                C = rows[0][1]
                last = rows[-1][1]
                span = max(float(x[0] or 0) for x in rows)
                d = {"C": C, "e0": (rows[0][6], rows[0][5]), "last_slot": last, "span_s": span, "h": {}}
                for h in holds:
                    if h * SLOT_S > max(span, 170.0):          # past the fetched window
                        continue
                    res = None
                    for x in rows:
                        if x[1] > C + h:
                            break
                        res = (x[6], x[5])
                    d["h"][h] = res
                out[pool] = d
    return out


def hold_sweep(base, timing, fx, S=5.0, fee_bps=125.0, fixed=0.01, tip=0.01, tok_lo=1.9e8, tok_hi=2.2e8,
               boost_mode=False, holds=(), minutes=()):
    """Jerome 12-17: completion trade at every hold up to 5 min (shorter hold = more trades). One row per hold:
    completion buy of S SOL sold into the pool at C + hold (flows, slot holds) or at +m min (grbase x<m>)."""
    rows = [b for b in base.values() if b.get("e0") and b["e0"][0] > 1 and tok_lo <= (b["e0"][1] or 0) <= tok_hi]
    rows.sort(key=lambda b: b.get("t0") or 0)
    tc = curve_tokens(S, fee_bps)
    tag = "VAULT + BOOST" if boost_mode else "VAULT only"
    print(f"\n\n######## HOLD SWEEP, {S:g} SOL completion buy, pricing {tag} (fixed {fixed} + tip {tip} SOL)")
    have = [b for b in rows if b["pool"] in fx]
    print(f"  {len(rows)} real migrations in grbase, {len(have)} with flows rows (slot holds); minute holds from grbase")
    if have:
        dx = [fx[b["pool"]]["e0"][0] / b["e0"][0] - 1 for b in have if b["e0"][0]]
        print(f"  check: flows opening SOL vs grbase opening SOL median {100 * statistics.median(dx):+.2f}% "
              f"(|diff| > 2%: {sum(abs(v) > 0.02 for v in dx)})  flows window median "
              f"{statistics.median(fx[b['pool']]['span_s'] for b in have):.0f} s")
    specs = [(f"C+{h} slots (~{h * SLOT_S:.0f} s)", lambda b, h=h: (fx.get(b["pool"]) or {}).get("h", {}).get(h))
             for h in holds]
    specs += [(f"+{m:g} min", lambda b, m=m: b.get(f"x{m:g}")) for m in minutes]
    groups = ("all", "big buy SAME bundle as migration", "big buy own bundle / none", "no first buy",
              "bundle lookup error")
    short = {"all": "all", "big buy SAME bundle as migration": "same-bundle", "big buy own bundle / none": "own/none",
             "no first buy": "no buy", "bundle lookup error": "lookup err"}
    print(f"  {'hold':24s} " + "  ".join(f"{short[g]:>27s}" for g in groups))
    print(f"  {'':24s} " + "  ".join(f"{'n  mean  median  win  SOL/tr':>27s}" for _ in groups))
    for name, get in specs:
        acc = {g: [] for g in groups}
        for b in rows:
            x = get(b)
            if not x:
                continue
            V = max(0.0, REAL_END - b["e0"][0]) if boost_mode else 0.0
            v = sell(tc, x, V)
            if v is None:
                continue
            r = (v - fixed - tip) / S - 1
            acc["all"].append(r)
            k = bundle_kind(timing.get(b["pool"]))
            if k in acc:
                acc[k].append(r)
        cells = []
        for g in groups:
            rs = acc[g]
            if len(rs) < 3:
                cells.append(f"{len(rs):3d}" + " " * 24)
                continue
            cells.append(f"{len(rs):3d} {100 * statistics.mean(rs):+6.1f}% {100 * statistics.median(rs):+6.1f}% "
                         f"{100 * sum(v > 0 for v in rs) / len(rs):3.0f}% {S * statistics.mean(rs):+5.2f}")
        print(f"  {name:24s} " + "  ".join(f"{c:>27s}" for c in cells))
    print("  'same-bundle' = the big first buy rode the migration's own Jito bundle: when WE complete, that bundle "
          "fails, so those rows are optimistic; 'own/none' is the closest to what follows our completion.")


# ------------------------------------------------------------------------------ TP / fixed-hold grid (12-18)
GRID_FIXED = (12, 25, 38, 50, 75, 112, 150, 225, 300)      # slots: ~5/10/15/20/30/45/60/90/120 s
GRID_TP = (0.10, 0.15, 0.20, 0.30, 0.40, 0.50, 0.75, 1.00)
GRID_BACKSTOP = (75, 150, 300)                             # slots: ~30/60/120 s


def flow_paths(paths, pools=None, seed_lo=50.0, seed_hi=100.0, tok_lo=1.9e8, tok_hi=2.2e8, max_sol_x=5.0):
    """{pool: {"C", "e0", "span_s", "t0", "path": [(d_slot, X SOL, Y tokens), ...]}} from the flows files, rows as
    flow_exits reads them. pools=None = every real migration in the files (opening vault seed_lo..seed_hi SOL and
    tok_lo..tok_hi tokens, no row over max_sol_x x the opening SOL = gradsnipe's 'suspect' rule)."""
    out, skip = {}, {"not migration": 0, "suspect": 0}
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        with _open(path) as fh:
            for line_ in fh:
                if '"pool"' not in line_:
                    continue
                try:
                    r = json.loads(line_)
                except ValueError:
                    continue
                pool = r.get("pool")
                if pool in out or (pools is not None and pool not in pools):
                    continue
                rows = flow_rows(r.get("rec") or {})
                if not rows:
                    continue
                X0, Y0 = rows[0][6], rows[0][5]
                if pools is None:
                    if not (seed_lo <= X0 <= seed_hi and tok_lo <= Y0 <= tok_hi):
                        skip["not migration"] += 1
                        continue
                    if any(x[6] > max_sol_x * X0 for x in rows):
                        skip["suspect"] += 1
                        continue
                C = rows[0][1]
                out[pool] = {"C": C, "e0": (X0, Y0), "span_s": max(float(x[0] or 0) for x in rows),
                             "t0": (r.get("rec") or {}).get("create_ts") or r.get("create_ts") or 0,
                             "path": [(x[1] - C, x[6], x[5]) for x in rows],
                             "deltas": [(x[4] or 0.0, x[3] or 0.0) for x in rows]}
    flow_paths.skip = skip
    return out


BIG_SOL = 5.0
REPLAY_FEE = 0.0125


def big_row(fp, big_sol=BIG_SOL):
    """Index of the big first buy right behind the migration: first row after the migration tx, in slot C or C+1,
    putting >= big_sol SOL into the pool."""
    for i in range(1, len(fp["path"])):
        if fp["path"][i][0] > 1:
            return None
        if fp["deltas"][i][0] >= big_sol:
            return i
    return None


def replay_path(fp, V, big_i=None, big_to=None):
    """Rebuild a pool's path from its trades instead of its saved reserves (12-18, Jerome: 'you assumed no big buys
    come'): from the opening reserves, every later buy keeps its SOL in and gets tokens from constant product on
    (vault + boost); every sell keeps its tokens in and gets SOL out; the big buy at big_i is dropped (big_to 0) or
    resized to big_to SOL. big_i None = replay unchanged (drift check vs the real path). Others' trades are taken as
    they were: nobody reacts to the missing / smaller buy (an assumption)."""
    d0, X, Y = fp["path"][0]
    out = [(d0, X, Y)]
    for i in range(1, len(fp["path"])):
        d = fp["path"][i][0]
        dq, dy = fp["deltas"][i]
        if big_i is not None and i == big_i:
            if not big_to:
                out.append((d, X, Y))
                continue
            dq, dy = big_to, -1.0
        k = (X + V) * Y
        if dq > 0 and dy < 0:                       # buy: SOL in, tokens out
            X = X + dq
            Y = k / (X + V - dq * REPLAY_FEE)
        elif dq < 0 and dy > 0:                     # sell: tokens in, SOL out
            Y = Y + dy
            X = max(0.0, k / (Y - dy * REPLAY_FEE) - V)
        elif dq or dy:                              # same-sign change (LP add / remove): scale both sides
            X, Y = max(0.0, X + dq), max(1.0, Y + dy)
        out.append((d, X, Y))
    return out


def scenarios(base, timing, fps, S=1.0, fee_bps=125.0, fixed=0.01, tip=0.01, tok_lo=1.9e8, tok_hi=2.2e8,
              delay=1, caps=(10.0,), big_sol=BIG_SOL):
    """Jerome 12-18 ('now you've overcooked it assuming that no big buys come'): in ride a bot still migrates
    after our completion and a big buyer can resend its buy. Floor / middle / ceiling at the same rules:
    FLOOR = REALISTIC pools (own/none + lookup err + no buy) as they traded; then the SAME-BUNDLE pools as they
    traded (CEILING), with their big buy moved to the slot after the migration (SHIFT +1), resized to each cap
    (CAP x, replayed), and dropped (NONE, replayed). Replays are checked against the real path first (drift)."""
    rows = [b for b in base.values() if b.get("e0") and b["e0"][0] > 1 and tok_lo <= (b["e0"][1] or 0) <= tok_hi
            and b["pool"] in fps]
    rows.sort(key=lambda b: b.get("t0") or 0)
    tc = curve_tokens(S, fee_bps)
    V_of = lambda b: max(0.0, REAL_END - b["e0"][0])
    real = {"big buy own bundle / none", "no first buy", "bundle lookup error"}
    floor = [b for b in rows if bundle_kind(timing.get(b["pool"])) in real]
    same = [b for b in rows if bundle_kind(timing.get(b["pool"])) == "big buy SAME bundle as migration"]
    found = [(b, big_row(fps[b["pool"]], big_sol)) for b in same]
    miss = sum(1 for _, i in found if i is None)
    found = [(b, i) for b, i in found if i is not None]
    print(f"\n\n######## FLOOR / MIDDLE / CEILING, {S:g} SOL completion buy, VAULT + BOOST")
    print(f"  floor pools {len(floor)} (REALISTIC); same-bundle pools {len(same)}, big buy row found in "
          f"{len(found)} (>= {big_sol:g} SOL in slot C / C+1 after the migration; not found {miss})")
    if found:
        sz = sorted(fps[b["pool"]]["deltas"][i][0] for b, i in found)
        print(f"  their big buy SOL: median {statistics.median(sz):.1f}, p25 {sz[len(sz) // 4]:.1f}, "
              f"p75 {sz[3 * len(sz) // 4]:.1f}, max {sz[-1]:.1f}")
    # drift: unchanged replay vs the real path, bag value at fixed holds
    dr = []
    for b, _i in found:
        fp = fps[b["pool"]]
        rp = dict(fp, path=replay_path(fp, V_of(b)))
        for h in GRID_FIXED:
            a = grid_trade(fp, tc, S, V_of(b), h, fixed=fixed, tip=tip)
            c = grid_trade(rp, tc, S, V_of(b), h, fixed=fixed, tip=tip)
            if a is not None and c is not None:
                dr.append(abs(a - c))
    if dr:
        dr.sort()
        print(f"  REPLAY CHECK (unchanged replay vs real path, same pools x holds): median |diff| "
              f"{100 * statistics.median(dr):.2f} pts, p90 {100 * dr[int(0.9 * len(dr))]:.2f} pts, n {len(dr)}"
              f"  (small = the replay is trustworthy for the NONE / CAP rows)")
    cols = [("FLOOR realistic", [(fps[b["pool"]], V_of(b)) for b in floor])]
    shifted = []
    for b, i in found:
        fp = fps[b["pool"]]
        p = [(1 if (j >= i and d == 0) else d, X, Y) for j, (d, X, Y) in enumerate(fp["path"])]
        shifted.append((dict(fp, path=p), V_of(b)))
    cols.append(("NONE (buy dropped)", [(dict(fps[b["pool"]], path=replay_path(fps[b["pool"]], V_of(b), i, 0)),
                                         V_of(b)) for b, i in found]))
    for c in caps:
        cols.append((f"CAP {c:g} SOL", [(dict(fps[b["pool"]], path=replay_path(
            fps[b["pool"]], V_of(b), i, min(c, fps[b["pool"]]["deltas"][i][0]))), V_of(b)) for b, i in found]))
    cols.append(("SHIFT +1 slot", shifted))
    cols.append(("CEILING as is", [(fps[b["pool"]], V_of(b)) for b, _i in found]))
    rules = [(f"fixed {h * SLOT_S:4.0f} s", h, None) for h in GRID_FIXED]
    rules += [(f"TP+{100 * t:3.0f}% bs {bs * SLOT_S:3.0f}s", bs, t) for bs in GRID_BACKSTOP for t in GRID_TP]
    print("  cell = median / mean % (win %), n per column in the header; same TP fill rule as the grid")
    print(f"  {'rule':22s} " + " ".join(f"{name + ' n' + str(len(items)):>25s}" for name, items in cols))
    for name, h, t in rules:
        cells = []
        for _cn, items in cols:
            rs = [r for r in (grid_trade(fp, tc, S, V, h, tp=t, delay=delay, fixed=fixed, tip=tip)
                              for fp, V in items) if r is not None]
            if len(rs) < 3:
                cells.append(f"{'n ' + str(len(rs)):>25s}")
                continue
            cells.append(f"{100 * statistics.median(rs):+7.1f} /{100 * statistics.mean(rs):+7.1f} "
                         f"({100 * sum(x > 0 for x in rs) / len(rs):3.0f}%)".rjust(25))
        print(f"  {name:22s} " + " ".join(cells))
    # 12-18 Jerome: 'where should the TP sit to give the maximum risk v return' -> rank every rule per column
    print("\n  BEST RULES per column, ranked by risk v return = mean / stdev of the trade return "
          "(p10 = worst-10% trade, the risk side); in-sample, so read the top few, not the single winner")
    for cn, items in cols:
        ranked = []
        for name, h, t in rules:
            rs = [r for r in (grid_trade(fp, tc, S, V, h, tp=t, delay=delay, fixed=fixed, tip=tip)
                              for fp, V in items) if r is not None]
            if len(rs) < 5:
                continue
            sd = statistics.pstdev(rs) or 1e-9
            srt = sorted(rs)
            ranked.append((statistics.mean(rs) / sd, name, statistics.mean(rs), statistics.median(rs),
                           srt[len(srt) // 10], len(rs)))
        ranked.sort(reverse=True)
        print(f"   [{cn}]")
        for sc, name, mn, md, p10, n in ranked[:5]:
            print(f"     {name:22s} mean/sd {sc:+6.2f}  mean {100 * mn:+7.1f}%  median {100 * md:+7.1f}%  "
                  f"p10 {100 * p10:+7.1f}%  SOL/tr {S * mn:+6.3f}  n {n}")
    print("  SHIFT +1 = the big buy lands one slot after the migration instead of in its bundle; our sale always "
          "comes after the migration, so it differs from CEILING only for sales in slot C / C+1. NONE / CAP rows "
          "assume the other traders do what they did. The truth for ride sits between NONE and CEILING; live rides "
          "tell which way (box grad-ride.jsonl).")


def _state_at(path, d):
    """(X, Y) after the last successful tx at or before the end of slot C + d (flow_exits' rule)."""
    res = None
    for dd, X, Y in path:
        if dd > d:
            break
        res = (X, Y)
    return res


def grid_trade(fp, tc, S, V, hold, tp=None, delay=1, fixed=0.01, tip=0.01):
    """Net return of one rule on one pool, or None past the fetched window. Fixed hold: sold into the reserves at
    the end of C + hold (same state flow_exits / hold_sweep use). TP: the first tx (in slot <= hold) after which the
    bag's net return >= tp triggers; the sale fills at the end of the trigger slot + delay; else sold at C + hold."""
    lim = max(fp["span_s"], 170.0)
    if hold * SLOT_S > lim:
        return None
    exit_d = hold
    if tp is not None:
        for dd, X, Y in fp["path"]:
            if dd > hold:
                break
            v = sell(tc, (X, Y), V)
            if v is not None and (v - fixed - tip) / S - 1 >= tp:
                exit_d = dd + delay
                break
        if exit_d * SLOT_S > lim:
            return None
    x = _state_at(fp["path"], exit_d)
    if not x:
        return None
    v = sell(tc, x, V)
    return None if v is None else (v - fixed - tip) / S - 1


def _gline(name, rs, S):
    if len(rs) < 3:
        return f"    {name:30s} n {len(rs):4d}"
    h = len(rs) // 2
    return (f"    {name:30s} n {len(rs):4d}  mean {100 * statistics.mean(rs):+7.1f}%  median "
            f"{100 * statistics.median(rs):+7.1f}%  win {100 * sum(x > 0 for x in rs) / len(rs):3.0f}%  "
            f"SOL/tr {S * statistics.mean(rs):+6.3f}  halves {100 * statistics.mean(rs[:h]):+6.1f} / "
            f"{100 * statistics.mean(rs[h:]):+6.1f}")


def tp_grid(base, timing, fx, fps, S=1.0, fee_bps=125.0, fixed=0.01, tip=0.01, tok_lo=1.9e8, tok_hi=2.2e8,
            boost_mode=True, delay=1, all_fps=None):
    """Jerome 12-18 (93Kw: +50..80% at +12..20 s, sold -64% at 120 s): take profit vs strict fixed holds, on the
    SAME pools, reserves, bag and pricing as hold_sweep, split by how the big first buy arrived."""
    rows = [b for b in base.values() if b.get("e0") and b["e0"][0] > 1 and tok_lo <= (b["e0"][1] or 0) <= tok_hi
            and b["pool"] in fps]
    rows.sort(key=lambda b: b.get("t0") or 0)
    tc = curve_tokens(S, fee_bps)
    tag = "VAULT + BOOST" if boost_mode else "VAULT only"
    print(f"\n\n######## TP / FIXED-HOLD GRID, {S:g} SOL completion buy ({tc / 1e6:.2f}M tokens), {tag}, "
          f"fixed {fixed} + tip {tip} SOL, TP fills at end of trigger slot + {delay}")
    print(f"  {len(rows)} grbase real migrations with flows rows")
    # agreement with hold_sweep (same pools, same state, same sell): must be identical
    agree, bad, nchk = [], 0, 0
    for b in rows:
        V = max(0.0, REAL_END - b["e0"][0]) if boost_mode else 0.0
        for h in GRID_FIXED:
            x = (fx.get(b["pool"]) or {}).get("h", {}).get(h)
            g = grid_trade(fps[b["pool"]], tc, S, V, h, fixed=fixed, tip=tip)
            if x is None and g is None:
                continue
            nchk += 1
            v = sell(tc, x, V) if x else None
            hs = None if v is None else (v - fixed - tip) / S - 1
            if hs is None or g is None or abs(hs - g) > 1e-12:
                bad += 1
    print(f"  CHECK vs hold_sweep (same pool x hold cells): {nchk} compared, {bad} differ"
          + ("  -> AGREE" if nchk and not bad else "  -> MISMATCH (hold_sweep needs --hold-slots incl. "
             + ",".join(map(str, GRID_FIXED)) + ")" if bad else ""))
    groups = {"all": [], "same-bundle": [], "own/none": [], "no buy": [], "lookup err": []}
    short = {"big buy SAME bundle as migration": "same-bundle", "big buy own bundle / none": "own/none",
             "no first buy": "no buy", "bundle lookup error": "lookup err"}
    for b in rows:
        groups["all"].append(b)
        k = short.get(bundle_kind(timing.get(b["pool"])))
        if k:
            groups[k].append(b)
    groups["REALISTIC own/none+lookup err+no buy"] = groups["own/none"] + groups["lookup err"] + groups["no buy"]
    groups["REALISTIC own/none+lookup err+no buy"].sort(key=lambda b: b.get("t0") or 0)
    rules = [(f"fixed {h * SLOT_S:5.0f} s", h, None) for h in GRID_FIXED]
    rules += [(f"TP +{100 * t:3.0f}% backstop {bs * SLOT_S:3.0f} s", bs, t) for bs in GRID_BACKSTOP for t in GRID_TP]

    def block(label, items):
        print(f"\n  [{label}] ({len(items)} pools)")
        for name, h, t in rules:
            rs = []
            for fp, V in items:
                r = grid_trade(fp, tc, S, V, h, tp=t, delay=delay, fixed=fixed, tip=tip)
                if r is not None:
                    rs.append(r)
            print(_gline(name, rs, S))

    for g in ("REALISTIC own/none+lookup err+no buy", "own/none", "lookup err", "no buy", "same-bundle", "all"):
        items = [(fps[b["pool"]], max(0.0, REAL_END - b["e0"][0]) if boost_mode else 0.0) for b in groups[g]]
        block(g, items)
    if all_fps:
        items = sorted(all_fps.values(), key=lambda f: f["t0"])
        items = [(f, max(0.0, REAL_END - f["e0"][0]) if boost_mode else 0.0) for f in items]
        block(f"EVERY real migration in the flows file, NO bundle split (what tpstudy --grad2 read; skipped "
              f"{flow_paths.skip})", items)
    print("  'same-bundle' = the rival's big first buy rode the migration's own Jito bundle; when WE complete that "
          "bundle fails (bundlefix 95/98), so those rows can't happen to us. REALISTIC is the line to read.")


def report(base, timing, sizes=(1.0, 2.5, 5.0), fee_bps=125.0, fixed=0.01, tip=0.01, tok_lo=1.9e8, tok_hi=2.2e8,
           boost_mode=False):
    rows = [b for b in base.values() if b.get("e0") and b["e0"][0] > 1 and tok_lo <= (b["e0"][1] or 0) <= tok_hi]
    rows.sort(key=lambda b: b.get("t0") or 0)            # time order for halves
    title = ("VAULT + BOOST (pool quote priced as vault + (85.0 - opening vault SOL), "
             "UNVERIFIED: matches the 0.88-0.94 cp ratio seen on real buys)" if boost_mode
             else "VAULT reserves only (conservative, as the 12-16 baseline)")
    print("\n\n######## PRICING: " + title)
    print(f"=== COMPLETION BUY vs BUY AFTER THE MIGRATION ({len(rows)} real migrations with baseline reserves,"
          f" of {len(base)} baseline rows)")
    print(f"  curve end: virtual {VQ_END:.2f} SOL / {VT_END / 1e6:.1f}M tokens, last price {VQ_END / VT_END:.3e} SOL/token;"
          f" curve fee {fee_bps:.0f} bps, sell fee 1%, fixed {fixed} SOL + tip {tip} SOL per trade (tip = guess)")
    if rows:
        op = [b["e0"][0] / b["e0"][1] for b in rows]
        print(f"  pool opening price on vault reserves: median {statistics.median(op):.3e} "
              f"({100 * (statistics.median(op) / (VQ_END / VT_END) - 1):+.1f}% vs the curve's last price);"
              f" opening vault SOL median {statistics.median(b['e0'][0] for b in rows):.1f}")
    for S in sizes:
        tc = curve_tokens(S, fee_bps)
        print(f"\n  --- {S:g} SOL: completion buy gets {tc / 1e6:.2f}M tokens (avg {S / tc:.3e} SOL/token)")
        for m in (5, 20, 60):
            groups = {}
            for b in rows:
                x = b.get(f"x{m}")
                if not x:
                    continue
                V = max(0.0, REAL_END - b["e0"][0]) if boost_mode else 0.0
                v = sell(tc, x, V)
                if v is None:
                    continue
                r_c = (v - fixed - tip) / S - 1
                v0 = sell(pool_buy_tokens(S, b["e0"], V), x, V)
                r_e0 = (v0 - fixed) / S - 1 if v0 is not None else None
                vo = sell(tc, b["e0"], V)
                r_open = (vo - fixed - tip) / S - 1 if vo is not None else None
                k = bundle_kind(timing.get(b["pool"]))
                for g in ("all", k):
                    d = groups.setdefault(g, {"c": [], "e0": [], "open": []})
                    d["c"].append(r_c)
                    if r_e0 is not None:
                        d["e0"].append(r_e0)
                    if r_open is not None and m == 5:
                        d["open"].append(r_open)
            print(f"  exit +{m} min:")
            for g in ["all"] + sorted(k for k in groups if k != "all"):
                d = groups[g]
                print(f"   [{g}]")
                print(line("completion buy (ours)", d["c"], S))
                print(line("E0 = pool buy right after migration", d["e0"], S))
                if m == 5:
                    print(line("completion, sold at OPENING reserves", d["open"], S))
    # dumps: pool SOL / price at +min vs opening
    print("\n=== DUMPS after real migrations (vault reserves vs opening)")
    for m in (5, 20, 60):
        xs = [(b["e0"], b[f"x{m}"]) for b in rows if b.get(f"x{m}")]
        if not xs:
            continue
        pr = [(x[0] / x[1]) / (e[0] / e[1]) - 1 for e, x in xs if x[1] and x[0]]
        dead = sum(x[0] < 0.05 * e[0] for e, x in xs)
        print(f"  +{m:2d} min n {len(xs):3d}: price vs opening median {100 * statistics.median(pr):+6.1f}%  "
              f"<= -50% {sum(p <= -0.5 for p in pr)}  <= -90% {sum(p <= -0.9 for p in pr)}  "
              f"pool SOL < 5% of opening {dead}")


def skip_report(path, kept):
    seeds, why = [], {}
    for line_ in open(path):
        p = line_.split()
        if len(p) < 2:
            continue
        w = p[1]
        if w.startswith("seed-sol-"):
            try:
                seeds.append(float(w[len("seed-sol-"):]))
            except ValueError:
                pass
            why["seed SOL outside 50-100"] = why.get("seed SOL outside 50-100", 0) + 1
        elif w.startswith("seed-tok-"):
            why["seed tokens outside 1.9-2.2e8 (mayhem / other)"] = why.get(
                "seed tokens outside 1.9-2.2e8 (mayhem / other)", 0) + 1
        else:
            why[w] = why.get(w, 0) + 1
    tot = sum(why.values()) + kept
    print(f"\n=== WHAT A 'GRADUATED' pump MINT POOL IS ({tot} pumpswap pools of 'pump' mints checked)")
    print(f"  real migrations (seed 50-100 SOL, 1.9-2.2e8 tokens): {kept} ({100 * kept / max(1, tot):.0f}%)")
    for w, n in sorted(why.items(), key=lambda x: -x[1]):
        print(f"  {w:48s} {n:6d} ({100 * n / max(1, tot):.0f}%)")
    if seeds:
        b = [(0, 0.1), (0.1, 1), (1, 10), (10, 50), (50, 100), (100, 1e18)]
        print("  seed SOL of the skipped seed-SOL pools: " + ", ".join(
            f"{lo:g}-{hi:g}: {sum(lo <= s < hi for s in seeds)}" if hi < 1e17 else f">= {lo:g}: {sum(s >= lo for s in seeds)}"
            for lo, hi in b))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="grbase.jsonl")
    ap.add_argument("--timing", default="grtiming.jsonl")
    ap.add_argument("--skip", default="")
    ap.add_argument("--kept", type=int, default=0, help="pools written to flows-grad2.jsonl (wc -l)")
    ap.add_argument("--sizes", default="1,2.5,5")
    ap.add_argument("--curve-fee-bps", type=float, default=125.0)
    ap.add_argument("--fixed-sol", type=float, default=0.01)
    ap.add_argument("--tip-sol", type=float, default=0.01)
    ap.add_argument("--flows", nargs="*", default=[], help="flows-grad2.jsonl: slot holds up to ~3 min (free)")
    ap.add_argument("--hold-slots", default="1,2,3,5,10,25,50,75,150,225,300,400")
    ap.add_argument("--hold-min", default="1,2,3,4,5", help="minute holds read from grbase x<m> (gradcheck --base-min)")
    ap.add_argument("--sweep-only", action="store_true", help="print only the hold sweep")
    ap.add_argument("--bundles", default="", help="bundlefix.py rows (grbundles.jsonl): retried Jito lookups replace"
                    " the errored mig_bundle / big_bundle of grtiming (12-17: 84 lookup errors -> 0)")
    ap.add_argument("--tp-grid", action="store_true", help="12-18: TP vs fixed holds on the flows rows (needs --flows)"
                    ", bag sizes --sizes, VAULT + BOOST; prints the hold_sweep agreement check first")
    ap.add_argument("--grid-all", action="store_true", help="with --tp-grid: also every real migration in the flows "
                    "file with no bundle split (what tpstudy --grad2 read)")
    ap.add_argument("--delay", type=int, default=1, help="TP fill slot = trigger slot + this")
    ap.add_argument("--caps", default="10", help="with --tp-grid: big-buy sizes (SOL) for the CAP replay columns")
    a = ap.parse_args(argv)
    base, timing = load(a.base), load(a.timing)
    if a.bundles:
        fixed_n = merge_bundles(timing, load(a.bundles))
        print(f"bundles: {fixed_n} pools took their Jito bundle ids from {a.bundles}")
    holds = [int(x) for x in a.hold_slots.split(",") if x]
    if a.tp_grid:
        if not a.flows:
            raise SystemExit("--tp-grid needs --flows")
        fx = flow_exits(a.flows, set(base), sorted(set(holds) | set(GRID_FIXED)))
        fps = flow_paths(a.flows, set(base))
        allf = flow_paths(a.flows, None) if a.grid_all else None
        for S in [float(x) for x in a.sizes.split(",")]:
            tp_grid(base, timing, fx, fps, S, a.curve_fee_bps, a.fixed_sol, a.tip_sol, delay=a.delay, all_fps=allf)
            scenarios(base, timing, fps, S, a.curve_fee_bps, a.fixed_sol, a.tip_sol, delay=a.delay,
                      caps=[float(x) for x in a.caps.split(",") if x])
        return
    fx = flow_exits(a.flows, set(base), holds) if a.flows else {}
    mins = [float(x) for x in a.hold_min.split(",") if x]
    for S in [float(x) for x in a.sizes.split(",")]:
        for bm in (False, True):
            hold_sweep(base, timing, fx, S, a.curve_fee_bps, a.fixed_sol, a.tip_sol, boost_mode=bm,
                       holds=holds if fx else [], minutes=mins)
    if a.sweep_only:
        return
    for bm in (False, True):
        report(base, timing, [float(x) for x in a.sizes.split(",")], a.curve_fee_bps, a.fixed_sol, a.tip_sol,
               boost_mode=bm)
    if a.skip:
        skip_report(a.skip, a.kept)


if __name__ == "__main__":
    main()
