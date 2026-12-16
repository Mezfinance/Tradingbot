"""Graduation snipe, real migrations only (12-16, Jerome after graddiag: 'we can get there quick, we're doing N+0.5 a
lot at the moment'; coordinator: explain the giant slot-0 legs and rerun on real migrations only).

What graddiag showed about the first run (creation_buy.py on flows-grad.jsonl):
  * flows-grad.jsonl is every Pumpswap pool of a mint ending 'pump', not only migrations: payer 9C4nRv.. made 111
    pools with median seed 0.47 SOL, Gygj9Q.. 28 at 0.37. A pump.fun MigrateV2 pool opens with ~67-80 SOL and
    ~2.07e8 tokens (the curve's leftover).
  * the top 'winners' all had a second row in slot C taking ~98% of the tokens for thousands of SOL (842-18,156).
    Those reserves follow constant product, but nobody pays 18k SOL into a fresh graduation, so either the quote
    vault read is wrong for those pools or it is not a market buy. Either way it is in the same slot as the
    creation, so no snipe gets in front of it: N best's +45% mean was that leg, capped at +300% per trade.
  * every 'rug' was the 50% SOL floor; no LP-pull row. Migration LP is burned (BROK checked), so a SOL drop is a
    dump that a seller can still exit into, at a price.

This script, stdlib + creation_buy helpers, flows-grad.jsonl on the Mac, free:
  universe  = pools whose creation row has seed SOL in [--seed-lo, --seed-hi] and tokens in [--tok-lo, --tok-hi]
              (real migrations); pools where any row in the window holds more than --max-sol-x x the seed SOL are
              'suspect' (the giant leg) and kept OUT of the main table (listed with their pool ids for gradcheck.py);
  entries   = 'N first' right behind the migration tx, 'N+0.5' behind half of the other slot-C txs (Jerome's live
              landing), 'N+1' at the end-of-C price; the hold counts slots from the landing slot (N first and N+0.5
              sell at the end of C+hold-1, N+1 at the end of C+hold), as creation_buy;
  exits     = NEW rule: -100% only on an LP-pull row (both vaults out); otherwise the exit is priced at the pool's
              real reserves at the end of the hold (a dump shows as a loss, not -100%). OLD rule (creation_buy:
              SOL <= 50% of entry = -100%) printed beside it.
  costs     = 1% round trip; sized row = 0.5% of pool SOL with constant-product impact both ways.

    python research/creationbuy/gradsnipe.py --flows flows-grad.jsonl > gradsnipe2.out
"""
from __future__ import annotations

import argparse
import collections
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import creation_buy as cb  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402

_SEC, _SLOT, _PAYER, _TOKD, _SOLD, _TOKA, _SOLA = range(7)
ENTRIES = ("N first", "N+0.5", "N+1")


def _ok(r):
    return r[_SLOT] is not None and not cb._failed(r)


def trade(rows, k, exit_slot, old_rule):
    """Buy right after successful row k, sell at the end of exit_slot. (gross, leg) or None; gross -1.0 on a rug."""
    entry, sol0 = cb._price(rows[k]), rows[k][_SOLA]
    if not entry or not sol0:
        return None
    floor = (1.0 - fl.PULL_DROP_FRAC) * sol0
    sol_x = sol0
    for r in rows[k + 1:]:
        if not _ok(r):
            continue
        if r[_SLOT] > exit_slot:
            break
        if fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0) == "pull":
            return -1.0, None
        if r[_SOLA] is not None:
            if old_rule and r[_SOLA] <= floor:
                return -1.0, None
            sol_x = r[_SOLA]
    px = cb.end_price(rows, exit_slot)
    if not px or sol_x <= 0:
        return None
    g = px / entry
    return g - 1.0, (g, sol0, sol_x)


def classify_pool(rows, a):
    """(kind, info) with kind in 'no creation tx' / 'not a migration' / 'suspect' / 'ok'."""
    ci = cb.creation_row(rows)
    if ci is None:
        return "no creation tx", None
    seed_sol, seed_tok = rows[ci][_SOLA] or 0.0, rows[ci][_TOKA] or 0.0
    info = {"ci": ci, "C": rows[ci][_SLOT], "seed_sol": seed_sol, "seed_tok": seed_tok, "payer": rows[ci][_PAYER]}
    if not (a.seed_lo <= seed_sol <= a.seed_hi and a.tok_lo <= seed_tok <= a.tok_hi):
        return "not a migration", info
    big = None
    for i, r in enumerate(rows[ci + 1:], ci + 1):
        if _ok(r) and (r[_SOLA] or 0.0) > a.max_sol_x * seed_sol:
            big = i
            break
    if big is not None:
        r = rows[big]
        info.update(big_row=big, big_slot=r[_SLOT] - info["C"], big_sol=r[_SOLA], big_sold=r[_SOLD],
                    big_tokd=r[_TOKD], big_payer=r[_PAYER])
        return "suspect", info
    return "ok", info


def pool_trades(rows, info, hold, old_rule):
    ci, C = info["ci"], info["C"]
    cidx = [i for i in range(ci + 1, len(rows)) if _ok(rows[i]) and rows[i][_SLOT] == C]
    k_half = cidx[(len(cidx) + 1) // 2 - 1] if cidx else ci     # behind half (rounded up) of the other slot-C txs
    k_end = cidx[-1] if cidx else ci
    return {"N first": trade(rows, ci, C + hold - 1, old_rule),
            "N+0.5": trade(rows, k_half, C + hold - 1, old_rule),
            "N+1": trade(rows, k_end, C + hold, old_rule)}, len(cidx)


POSITIONS = (1, 2, 3, 5, 10)


def position_trades(rows, info, slotc, hold, positions=POSITIONS):
    """Entries by in-slot position after the migration (Jerome 12-16: is landing earlier than N+0.5 worth more?).
    'behind k-th outside' = buy right after the k-th successful slot-C tx from a payer other than the migrator,
    sell at the end of C+hold-1 (as N first / N+0.5); 'N+0.25' = behind a quarter (rounded up) of the other
    slot-C txs. Returns {label: (trade or None, tip SOL or None, fee SOL or None)}; the tip/fee is what the tx
    holding that spot paid (from slotc extras, k-th landed non-migrator tx in C in history order)."""
    ci, C, mig = info["ci"], info["C"], info["payer"]
    cidx = [i for i in range(ci + 1, len(rows)) if _ok(rows[i]) and rows[i][_SLOT] == C]
    out_idx = [i for i in cidx if rows[i][_PAYER] != mig]
    xo = []
    if slotc:
        xo = [x for x in slotc if x[0] == 0 and not x[4]][1:]              # landed after the migration
        xo = [x for x in xo if x[1] != mig]
    res = {"behind migration": (trade(rows, ci, C + hold - 1, False), None, None)}
    for k in positions:
        lab = f"behind outside #{k}"
        if len(out_idx) < k:
            res[lab] = (None, None, None)
            continue
        x = xo[k - 1] if len(xo) >= k else None
        res[lab] = (trade(rows, out_idx[k - 1], C + hold - 1, False),
                    x[3] / 1e9 if x else None, (x[2] or 0) / 1e9 if x else None)
    if cidx:
        kq = cidx[-(-len(cidx) // 4) - 1]
        res["N+0.25"] = (trade(rows, kq, C + hold - 1, False), None, None)
        kh = cidx[(len(cidx) + 1) // 2 - 1]
        res["N+0.5"] = (trade(rows, kh, C + hold - 1, False), None, None)
    else:
        res["N+0.25"] = res["N+0.5"] = res["behind migration"]
    return res


SIZES = (0.5, 1.0, 2.0, 5.0, 10.0, 20.0)


def size_trade(rows, k, exit_slot, S, cost=cb.COST):
    """Constant-product replay with OUR buy of S SOL right after row k (Jerome 12-16: could the front spot take a
    bigger chunk?). Later buyers keep their SOL in (they get fewer tokens), later sellers keep their tokens in
    (they get less SOL), LP adds scale both sides by the row's own ratio, an LP pull = -S. We sell our tokens at
    the end of exit_slot into the shifted reserves. Returns profit SOL before the fixed send cost, or None.
    Assumes the snipers still send the same SOL whatever we bought (they don't react to our size)."""
    x, y = rows[k][_SOLA], rows[k][_TOKA]
    if not x or not y:
        return None
    t = y - x * y / (x + S)
    x, y = x + S, y - t
    for r in rows[k + 1:]:
        if not _ok(r):
            continue
        if r[_SLOT] > exit_slot:
            break
        td, sd = r[_TOKD] or 0.0, r[_SOLD] or 0.0
        kind = fl.classify(td, sd)
        if kind == "pull":
            return -S
        if kind == "buy":
            dy = y - x * y / (x + sd)
            x, y = x + sd, y - dy
        elif kind == "sell":
            dx = x - x * y / (y + td)
            x, y = x - dx, y + td
        elif kind == "add":
            sa, ta = r[_SOLA], r[_TOKA]
            if sa and sa - sd > 0 and ta and ta - td > 0:
                x, y = x * sa / (sa - sd), y * ta / (ta - td)
    out = x - x * y / (y + t)
    return out * (1.0 - cost) - S


EPS_SOL = 1e-4


def render_sizes(pools, hold, fixed_sol, per_day, sol_usd, max_drift=0.01):
    """Size sweep ANCHORED to the real path (12-16 fix): return at size S = the real gross (as the position
    table) + [replay(S) - replay(tiny)] (the size effect from the constant-product replay) - 1% - fixed/S.
    The first sweep used the raw replay, which on real rows drifted from the real reserves (behind migration
    +68% vs +27% real at ~0.5 SOL); the drift is printed per spot so it stays visible."""
    L = [f"######## size sweep by entry spot, hold {hold}: real-path return + constant-product size effect (our buy "
         f"stays in the pool, shifts later fills and our exit), 1% round trip, {fixed_sol:g} SOL fixed; snipers "
         f"assumed NOT to react to our size",
         "  entry                  " + "".join(f"{S:>14g} SOL" for S in SIZES)]
    spots = ["behind migration"] + [f"behind outside #{k}" for k in POSITIONS] + ["N+0.25", "N+0.5"]
    by = {sp: {S: [] for S in SIZES} for sp in spots}
    byc = {sp: {S: [] for S in SIZES} for sp in spots}  # pools whose replay drift <= max_drift (+ pulls)
    drift = {sp: [] for sp in spots}
    for pool, ts, rows, info in pools:
        ci, C, mig = info["ci"], info["C"], info["payer"]
        cidx = [i for i in range(ci + 1, len(rows)) if _ok(rows[i]) and rows[i][_SLOT] == C]
        out_idx = [i for i in cidx if rows[i][_PAYER] != mig]
        ks = {"behind migration": ci}
        for kk in POSITIONS:
            if len(out_idx) >= kk:
                ks[f"behind outside #{kk}"] = out_idx[kk - 1]
        ks["N+0.25"] = cidx[-(-len(cidx) // 4) - 1] if cidx else ci
        ks["N+0.5"] = cidx[(len(cidx) + 1) // 2 - 1] if cidx else ci
        for sp, k in ks.items():
            tr = trade(rows, k, C + hold - 1, False)
            if tr is None:
                continue
            g = tr[0]
            if g <= -0.999:
                for S in SIZES:
                    by[sp][S].append(-S - fixed_sol)
                    byc[sp][S].append(-S - fixed_sol)
                continue
            r0 = size_trade(rows, k, C + hold - 1, EPS_SOL, cost=0.0)
            if r0 is None:
                continue
            r0 /= EPS_SOL
            drift[sp].append(r0 - g)
            clean = abs(r0 - g) <= max_drift
            for S in SIZES:
                rs = size_trade(rows, k, C + hold - 1, S, cost=0.0)
                if rs is None:
                    continue
                ret = max(-1.0, g + (rs / S - r0) - cb.COST)
                by[sp][S].append(ret * S - fixed_sol)
                if clean:
                    byc[sp][S].append(ret * S - fixed_sol)
    for sp in spots:
        if not by[sp][SIZES[0]]:
            continue
        n = len(by[sp][SIZES[0]])
        L.append(f"  {sp:22s} " + "".join(f"  mean {statistics.fmean(by[sp][S]):+8.3f}" for S in SIZES) + f"   n {n}")
        L.append(f"  {'':22s} " + "".join(f"  med  {statistics.median(by[sp][S]):+8.3f}" for S in SIZES))
        L.append(f"  {'':22s} " + "".join(f"  %    {100 * statistics.fmean(by[sp][S]) / S:+8.1f}" for S in SIZES))
        if per_day:
            L.append(f"  {'':22s} " + "".join(f"  $/d {statistics.fmean(by[sp][S]) * per_day * sol_usd:+9.0f}"
                                               for S in SIZES))
        d = drift[sp]
        if d:
            L.append(f"  {'':22s}  replay drift vs real path (tiny size): median {100 * _q([abs(x) for x in d], .5):.2f} "
                     f"pts, mean {100 * statistics.fmean(d):+.2f} pts, pools > 1 pt off "
                     f"{cb._pct(d, lambda x: abs(x) > 0.01)}")
        c = byc[sp]
        if c[SIZES[0]] and len(c[SIZES[0]]) < n:
            L.append(f"  {'drift <= ' + format(100 * max_drift, 'g') + ' pt only':22s} "
                     + "".join(f"  mean {statistics.fmean(c[S]):+8.3f}" for S in SIZES) + f"   n {len(c[SIZES[0]])}")
            L.append(f"  {'':22s} " + "".join(f"  med  {statistics.median(c[S]):+8.3f}" for S in SIZES))
            L.append(f"  {'':22s} " + "".join(f"  %    {100 * statistics.fmean(c[S]) / S:+8.1f}" for S in SIZES))
            if per_day:
                L.append(f"  {'':22s} " + "".join(f"  $/d {statistics.fmean(c[S]) * per_day * sol_usd:+9.0f}"
                                                   for S in SIZES))
    L.append("  (mean/med = SOL profit per trade after costs; % = mean / stake; $/d = mean x migrations/day)")
    return L


def render_positions(pools, slotcs, hold, fixed_sol, per_day, sol_usd, tmed):
    L = [f"######## entry by position inside the migration slot C, hold {hold} (sell end of C+{hold - 1}); "
         f"NEW rug rule; 'tip/fee' = what the tx holding that spot paid (landing there costs at least about that)"]
    labs = ["behind migration"] + [f"behind outside #{k}" for k in POSITIONS] + ["N+0.25", "N+0.5"]
    rows_by = {lab: [] for lab in labs}
    for (pool, ts, rows, info), sc in zip(pools, slotcs):
        for lab, v in position_trades(rows, info, sc, hold).items():
            rows_by[lab].append((pool, ts) + v)
    q = lambda xs, p: _q([x for x in xs if x is not None], p)  # noqa: E731
    for lab in labs:
        got = [(p, t, tr, tip, fee) for p, t, tr, tip, fee in rows_by[lab] if tr is not None]
        if not got:
            L.append(f"== {lab}: no pools with that many outside txs in C")
            continue
        new = [(p, t, tr) for p, t, tr, _, _ in got]
        L.append(f"== {lab}  (pools {len(got)} of {len(rows_by[lab])})")
        L.append("  net 1%             " + cb.stats([cb.net(g, lg) for _, _, (g, lg) in new]))
        L.append("  0.5% of pool + 1%  " + cb.stats([cb.net(g, lg, frac=cb.FRAC) for _, _, (g, lg) in new]))
        sol = [cb.net(g, lg, frac=cb.FRAC) * cb.FRAC * lg[1] - fixed_sol for _, _, (g, lg) in new if lg is not None]
        if sol:
            m, md = statistics.fmean(sol), statistics.median(sol)
            L.append(f"  SOL/trade after {fixed_sol:g} fixed: mean {m:+.4f} median {md:+.4f}  -> $/day at "
                     f"{per_day:.0f}/day: mean ${m * per_day * sol_usd:+.0f}  median ${md * per_day * sol_usd:+.0f}")
        tips = [tip for *_, tip, _ in got if tip is not None]
        fees = [fee for *_, fee in got if fee is not None]
        if tips:
            L.append(f"  tip paid by that spot's tx: median {q(tips, .5):.5f}  p90 {q(tips, .9):.5f} SOL, with a tip "
                     f"{cb._pct(tips, lambda x: x > 0)}; fee median {q(fees, .5):.6f} p90 {q(fees, .9):.6f} SOL "
                     f"(n {len(tips)})")
        for hl, keep in (("time half 1", lambda p, t: t <= tmed), ("time half 2", lambda p, t: t > tmed),
                         ("hash half A", lambda p, t: cb._half(p) == 0),
                         ("hash half B", lambda p, t: cb._half(p) == 1)):
            L.append(f"  {hl:18s} " + cb.stats([cb.net(g, lg) for p, t, (g, lg) in new if keep(p, t)]))
    return L


def jump_diag(pools, tmed, hold=4, n_dump=4, jump=1.5):
    """Where does the 'behind migration' gain come from? (12-16, 2,000-pool run: time half 1 median +178%.)
    For each pool: first successful row after the migration, up to the end of C+hold-1, whose price is >= `jump`
    x the previous row's. Checks it against constant-product maths: a real buy of solD SOL into the previous
    reserves takes tok_prev - sol_prev*tok_prev/(sol_prev + solD) tokens out (minus the pool fee); a row whose
    reserves don't follow (token side drops more than CP allows, or moves with no SOL in) is a decode / vault
    artifact. Prints shares by time half, the jump row's kind / payer, the CP ratio, and full rows of a few pools
    (pool ids for gradcheck.py)."""
    L = [f"######## behind-migration jump check: first row in C..C+{hold - 1} with price >= {jump:g}x the row before; "
         "cp = tokens out / constant-product tokens out for that SOL in (real buy ~0.99)"]
    stats = {1: [], 2: []}
    ex = {1: [], 2: []}
    for pool, ts, rows, info in pools:
        ci, C, mig = info["ci"], info["C"], info["payer"]
        h = 1 if ts <= tmed else 2
        prev = ci
        hit = None
        for i in range(ci + 1, len(rows)):
            r = rows[i]
            if not _ok(r):
                continue
            if r[_SLOT] > C + hold - 1:
                break
            p0, p1 = cb._price(rows[prev]), cb._price(r)
            if p0 and p1 and p1 >= jump * p0:
                hit = (prev, i)
                break
            prev = i
        if hit is None:
            stats[h].append(None)
            continue
        a, b = rows[hit[0]], rows[hit[1]]
        sd, td = b[_SOLD] or 0.0, b[_TOKD] or 0.0
        x0, y0 = a[_SOLA] or 0.0, a[_TOKA] or 0.0
        cp_out = y0 - x0 * y0 / (x0 + sd) if sd > 0 and x0 > 0 else 0.0
        ratio = (-td / cp_out) if cp_out > 0 else None
        # do the reserves chain? (row b's 'before' = solA - solD should equal row a's solA)
        chain_s = (b[_SOLA] or 0.0) - sd - x0
        chain_t = (b[_TOKA] or 0.0) - td - y0
        d = {"kind": fl.classify(td, sd), "mig": b[_PAYER] == mig, "slot": b[_SLOT] - C, "sd": sd, "td": td,
             "ratio": ratio, "mult": cb._price(b) / cb._price(a), "chain_s": chain_s, "chain_t": chain_t,
             "first": hit[0] == ci}
        stats[h].append(d)
        ex[h].append((d["mult"], pool, rows, ci, hit[1], info))
    for h in (1, 2):
        xs = stats[h]
        js = [d for d in xs if d]
        L.append(f"== time half {h}: pools {len(xs)}, with a jump {len(js)} ({100 * len(js) / max(1, len(xs)):.1f}%)")
        if not js:
            continue
        kinds = collections.Counter(d["kind"] for d in js)
        L.append("  jump row kind: " + ", ".join(f"{k} {v}" for k, v in kinds.most_common())
                 + f"; by the migrator's payer {sum(d['mig'] for d in js)}; first row after the migration "
                 f"{sum(d['first'] for d in js)}; slot offset " + ", ".join(
                     f"C+{k} {v}" for k, v in sorted(collections.Counter(d['slot'] for d in js).items())))
        rs = [d["ratio"] for d in js if d["ratio"] is not None]
        L.append(f"  price x at the jump: median {_q([d['mult'] for d in js], .5):.2f}  p90 {_q([d['mult'] for d in js], .9):.2f}; "
                 f"SOL in median {_q([d['sd'] for d in js], .5):.2f} p90 {_q([d['sd'] for d in js], .9):.2f}; "
                 f"tokens out median {_q([-d['td'] for d in js], .5):.4g}")
        if rs:
            L.append(f"  cp ratio (n {len(rs)}): p10 {_q(rs, .1):.3f}  median {_q(rs, .5):.3f}  p90 {_q(rs, .9):.3f}; "
                     f"within 0.95-1.0: {cb._pct(rs, lambda x: 0.95 <= x <= 1.0)}, > 1.05: {cb._pct(rs, lambda x: x > 1.05)}")
        cs = [abs(d["chain_s"]) for d in js]
        ct = [abs(d["chain_t"]) for d in js]
        L.append(f"  reserves chain gap (row before -> this row's start): SOL median {_q(cs, .5):.4g} p90 {_q(cs, .9):.4g}; "
                 f"tokens median {_q(ct, .5):.4g} p90 {_q(ct, .9):.4g}")
    for h in (1, 2):
        exs = sorted(ex[h], key=lambda e: e[0])
        if not exs:
            continue
        pick = [exs[len(exs) // 2], exs[-1]] + exs[len(exs) // 4: len(exs) // 4 + max(0, n_dump - 2)]
        for mult, pool, rows, ci, j, info in pick[:n_dump]:
            L.append(f"  -- half {h} pool {pool}  jump x{mult:.2f}  migrator {(info['payer'] or '?')[:12]}")
            for i in range(ci, min(len(rows), j + 3)):
                r = rows[i]
                L.append(f"     C+{(r[_SLOT] or 0) - info['C']} {(r[_PAYER] or '?')[:12]:12s} "
                         f"{fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0):5s} solD {r[_SOLD] or 0:+12.4f} "
                         f"tokD {r[_TOKD] or 0:+12.5g} solA {r[_SOLA] or 0:12.4f} tokA {r[_TOKA] or 0:12.6g} "
                         f"px {cb._price(r) or 0:.4g}{'  FAILED' if cb._failed(r) else ''}{'  <- jump' if i == j else ''}")
    return L


def _q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def competition(rows, info, slotc):
    """Slot-C competition for one migration pool: other successful txs, distinct buyers, buy SOL, the first
    non-migrator buy's position among slot-C rows, price move inside C, and tips/fees from slotc extras."""
    ci, C, mig = info["ci"], info["C"], info["payer"]
    cr = [r for r in rows[ci + 1:] if _ok(r) and r[_SLOT] == C]
    buys = [r for r in cr if fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0) == "buy"]
    pos = next((k for k, r in enumerate(cr) if r[_PAYER] != mig and
                fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0) == "buy"), None)
    p0, p1 = cb._price(rows[ci]), cb.end_price(rows, C)
    d = {"n": len(cr), "buyers": len({r[_PAYER] for r in buys}), "buy_sol": sum(r[_SOLD] or 0.0 for r in buys),
         "first_pos": pos, "move": (p1 / p0 - 1.0) if p0 and p1 else None,
         "failed": sum(1 for r in rows[ci + 1:] if r[_SLOT] == C and cb._failed(r))}
    if slotc:
        c0 = [x for x in slotc if x[0] == 0]
        d["tips"] = [x[3] / 1e9 for x in c0[1:] if not x[4]]                 # landed txs after the migration
        d["tip_any"] = sum(1 for t in d["tips"] if t > 0)
        d["fees"] = [(x[2] or 0) / 1e9 for x in c0[1:] if not x[4]]
        d["first_tip"] = d["tips"][0] if d["tips"] else None
        d["c_failed"] = sum(1 for x in c0 if x[4])
        d["c1_failed"] = sum(1 for x in slotc if x[0] == 1 and x[4])
    return d


def render_competition(comp):
    L = ["== migration slot (C) competition, real migrations kept"]
    if not comp:
        return L
    q = lambda xs, p: _q([x for x in xs if x is not None], p)  # noqa: E731
    for lab, key in (("other successful txs in C", "n"), ("distinct buyers in C", "buyers"),
                     ("buy SOL in C", "buy_sol"), ("failed txs in C (rows)", "failed")):
        xs = [c[key] for c in comp]
        L.append(f"  {lab:28s} p10 {q(xs, .1):8.2f}  median {q(xs, .5):8.2f}  p90 {q(xs, .9):8.2f}  "
                 f"pools with any {cb._pct(xs, lambda x: x > 0)}")
    mv = [c["move"] for c in comp if c["move"] is not None]
    L.append(f"  price move migration -> end of C: median {100 * q(mv, .5):+.1f}%  p90 {100 * q(mv, .9):+.1f}%")
    fp = [c["first_pos"] for c in comp]
    L.append(f"  first non-migrator buy = first tx after the migration in {cb._pct(fp, lambda x: x == 0)} of pools; "
             f"none in C {cb._pct(fp, lambda x: x is None)}")
    tc = [c for c in comp if "tips" in c]
    if tc:
        tips = [t for c in tc for t in c["tips"]]
        ft = [c["first_tip"] for c in tc if c["first_tip"] is not None]
        fees = [f for c in tc for f in c["fees"]]
        L.append(f"  (from {len(tc)} pools with tx extras) landed txs after the migration in C: {len(tips)}, with a "
                 f"Jito tip {cb._pct(tips, lambda t: t > 0)}")
        L.append(f"  Jito tip SOL, all C txs:   median {q(tips, .5):.5f}  p90 {q(tips, .9):.5f}  max {max(tips or [0]):.4f}")
        L.append(f"  Jito tip SOL, first tx after migration: median {q(ft, .5):.5f}  p90 {q(ft, .9):.5f}")
        L.append(f"  fee SOL (base + priority), C txs: median {q(fees, .5):.6f}  p90 {q(fees, .9):.6f}")
        L.append(f"  failed txs in C / C+1 per pool: median {q([c['c_failed'] for c in tc], .5)} / "
                 f"{q([c['c1_failed'] for c in tc], .5)}")
    return L


def load(paths):
    seen = set()
    for path in paths:
        metas, have = fl.flows_from_file(path)
        for m in metas:
            if m["pool"] in seen:
                continue
            seen.add(m["pool"])
            rec = have.get(m["pool"])
            if isinstance(rec, dict) and "txs" in rec:
                yield m["pool"], float(m.get("create_ts") or rec.get("create_ts") or 0), rec["txs"] or [], \
                    rec.get("slotc")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--holds", default="2,3,4,10,25,75,150")
    ap.add_argument("--seed-lo", type=float, default=50.0)
    ap.add_argument("--seed-hi", type=float, default=100.0)
    ap.add_argument("--tok-lo", type=float, default=1.9e8)
    ap.add_argument("--tok-hi", type=float, default=2.2e8)
    ap.add_argument("--max-sol-x", type=float, default=5.0, help="row SOL above this x seed SOL = suspect pool")
    ap.add_argument("--per-day", type=float, default=0.0,
                    help="real migrations per day for the $/day line (0 = estimate from the fetch's .skip file "
                         "via --pumpswap-per-day)")
    ap.add_argument("--pumpswap-per-day", type=float, default=0.0,
                    help="pump-suffix pumpswap pools per day in watch.db (fetch_grad --dry-run count / days)")
    ap.add_argument("--sol-usd", type=float, default=57.0)
    ap.add_argument("--fixed-sol", type=float, default=0.0025, help="fixed send cost per round trip (SOL)")
    ap.add_argument("--max-drift", type=float, default=0.01,
                    help="size sweep: also print each spot on pools whose replay drifts <= this from the real path")
    ap.add_argument("--jump-check", type=int, default=1, help="print the behind-migration jump check (0 = off)")
    ap.add_argument("--jump-only", action="store_true", help="stop after the jump check (skip the hold tables)")
    ap.add_argument("--pos-hold", type=int, default=4, help="hold for the in-slot position table (0 = off)")
    a = ap.parse_args(argv)
    holds = [int(x) for x in a.holds.split(",") if x.strip()]

    pools, kinds, payers, suspects, comps = [], collections.Counter(), collections.defaultdict(list), [], []
    slotcs = []
    for pool, ts, rows, slotc in load(a.flows):
        kind, info = classify_pool(rows, a)
        kinds[kind] += 1
        if info:
            payers[(info["payer"] or "?")[:12]].append((kind, info["seed_sol"]))
        if kind == "suspect":
            suspects.append((pool, info))
        if kind == "ok":
            pools.append((pool, ts, rows, info))
            comps.append(competition(rows, info, slotc))
            slotcs.append(slotc)

    L = [f"Graduation snipe, real migrations only: seed SOL {a.seed_lo:g}-{a.seed_hi:g}, tokens "
         f"{a.tok_lo:.3g}-{a.tok_hi:.3g}; suspect = a row over {a.max_sol_x:g}x seed SOL; cost "
         f"{100 * cb.COST:g}% round trip; NEW rug rule = LP-pull row only, else exit at real reserves",
         "pools: " + ", ".join(f"{k} {v}" for k, v in kinds.most_common()), ""]
    L.append("== creation payers (kind counts, median seed SOL)")
    for p, xs in sorted(payers.items(), key=lambda kv: -len(kv[1]))[:12]:
        c = collections.Counter(k for k, _ in xs)
        L.append(f"  {p:12s} {len(xs):4d} pools  seed med {statistics.median(s for _, s in xs):8.2f}  "
                 + ", ".join(f"{k} {v}" for k, v in c.most_common()))
    L.append("")
    if pools:
        ss = [i["seed_sol"] for _, _, _, i in pools]
        L.append(f"real migrations kept: {len(pools)}  seed SOL p10 {_q(ss, .1):.1f} median {_q(ss, .5):.1f} "
                 f"p90 {_q(ss, .9):.1f}")
    L.append(f"suspect pools (giant leg; full ids for gradcheck.py): {len(suspects)}")
    for pool, i in sorted(suspects, key=lambda x: -(x[1]["big_sol"] or 0))[:10]:
        L.append(f"  {pool}  seed {i['seed_sol']:.1f} SOL  row slot C+{i['big_slot']} payer {(i['big_payer'] or '?')[:12]}"
                 f"  SOL {i['big_sold']:+.1f} -> {i['big_sol']:.1f}  tokens {i['big_tokd']:+.4g}")
    L.append("")
    if not pools:
        print("\n".join(L + ["no real migration pools: check --seed-lo/--seed-hi/--tok-lo/--tok-hi"]))
        return 0

    per_day = a.per_day
    if not per_day and a.pumpswap_per_day:
        nmig = 0
        for f in a.flows:
            if os.path.exists(f + ".skip"):
                nmig += sum(1 for ln in open(f + ".skip") if ln.strip())
        frac = len(pools) / max(1, len(pools) + len(suspects) + nmig)
        per_day = a.pumpswap_per_day * frac
        L.append(f"migrations/day estimate: {a.pumpswap_per_day:g} pump pools/day x {100 * frac:.1f}% real "
                 f"migrations (kept {len(pools)}, suspect {len(suspects)}, non-migrations {nmig}) = {per_day:.0f}/day")
    seed_med = statistics.median(i["seed_sol"] for _, _, _, i in pools)
    L.append(f"$/day lines: stake 0.5% of pool (~{cb.FRAC * seed_med:.3f} SOL at median seed {seed_med:.1f}), fixed "
             f"{a.fixed_sol:g} SOL/trade, SOL ${a.sol_usd:g}, {per_day:.0f} migrations/day")
    L.append("")
    L += render_competition(comps) + [""]
    nC = []
    tmed = statistics.median(ts for _, ts, _, _ in pools)
    if a.pos_hold:
        L += render_positions(pools, slotcs, a.pos_hold, a.fixed_sol, per_day, a.sol_usd, tmed) + [""]
        L += render_sizes(pools, a.pos_hold, a.fixed_sol, per_day, a.sol_usd, a.max_drift) + [""]
    if a.jump_check:
        L += jump_diag(pools, tmed, hold=a.pos_hold or 4) + [""]
        if a.jump_only:
            print("\n".join(L))
            return 0
    for h in holds:
        L.append(f"######## hold {h} slots (~{h * cb.SLOT_S:.1f} s)")
        for name in ENTRIES:
            new, old = [], []
            for pool, ts, rows, info in pools:
                tn, k = pool_trades(rows, info, h, False)
                to, _ = pool_trades(rows, info, h, True)
                if h == holds[0] and name == ENTRIES[0]:
                    nC.append(k)
                if tn[name] is not None:
                    new.append((pool, ts, tn[name]))
                if to[name] is not None:
                    old.append(to[name])
            L.append(f"== {name}")
            L.append("  net 1%, new rule   " + cb.stats([cb.net(g, lg) for _, _, (g, lg) in new]))
            L.append("  0.5% of pool + 1%  " + cb.stats([cb.net(g, lg, frac=cb.FRAC) for _, _, (g, lg) in new]))
            L.append("  gross, new rule    " + cb.stats([cb.net(g, lg, cost=0.0) for _, _, (g, lg) in new]))
            L.append("  net 1%, OLD rule   " + cb.stats([cb.net(g, lg) for g, lg in old]))
            L.append(f"  flat holds: {cb._pct([g for _, _, (g, _) in new], lambda g: abs(g) < 1e-12)}")
            sol = [cb.net(g, lg, frac=cb.FRAC) * cb.FRAC * lg[1] - a.fixed_sol
                   for _, _, (g, lg) in new if lg is not None]
            if sol:
                m, md = statistics.fmean(sol), statistics.median(sol)
                L.append(f"  SOL/trade after fixed cost: mean {m:+.4f} median {md:+.4f}  -> $/day at "
                         f"{per_day:.0f}/day: mean ${m * per_day * a.sol_usd:+.0f}  median ${md * per_day * a.sol_usd:+.0f}")
            for lab, keep in (("time half 1", lambda p, t: t <= tmed), ("time half 2", lambda p, t: t > tmed),
                              ("hash half A", lambda p, t: cb._half(p) == 0),
                              ("hash half B", lambda p, t: cb._half(p) == 1)):
                L.append(f"  {lab:18s} " + cb.stats([cb.net(g, lg) for p, t, (g, lg) in new if keep(p, t)]))
        if h == holds[0] and nC:
            L.append(f"  (other successful txs in slot C after the migration: median {_q(nC, .5)}, p90 {_q(nC, .9)},"
                     f" pools with none {sum(1 for x in nC if x == 0)})")
        L.append("")
    print("\n".join(L), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
