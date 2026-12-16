"""Buy a hand-made pumpswap pool in its creation slot, strict 2-slot hold (12-06, Jerome: "can we land in the
first slot of pool creation and frontrun activity?" -> "yes, on a strictly 2 slot hold, no sweep").

Read only, no API, stdlib + the repo's flurry_study helpers. Runs on the Mac on the flows files already there.

Only recs that start at the pool's creation tx are used: Helius `launch_record` histories (flows-cache.jsonl =
watch.db watch_flurry, first 180 s from creation; any other history_from_start file). Capture merges start at our
first captured slot, so they are skipped automatically (counted as 'no creation tx'). A creation tx is the first row
of the rec, an LP deposit into empty vaults (token and SOL both in, SOL after = SOL in). C = its slot.

ONE fixed spec, no sweep. Three entry rows, all with the same 2-slot hold (the sell lands two slots after the buy):
  N best      buy right behind the creation tx in slot C (ahead of everything else in C, including the creator's
              own buys when they are separate txs; impossible when they are bundled with the creation), sell at
              the end of C+1 (lands front of C+2). The theoretical best case.
  N bundle    as N best, but behind the creator's own txs in slot C (price after the creator's last tx in C; equals
              N best when the creator did not buy in C). The best a third party can do if the creator bundles.
  N+1         buy at the front of C+1 (house convention: price at the end of C), sell at the end of C+2. Our live
              fills have always landed here.
Each pool gives at most one trade per row. Returns: exit/entry - 1 - 1% round trip (house cost), capped at +300%;
-100% when an LP pull (both vaults out) lands after our buy up to the exit, or the pool's SOL falls to <= 50% of
its SOL at our entry on any tx up to the exit, or the scorer's pulled_ts (--pulled, mapped at 0.4 s/slot from
create_ts) falls in [C, exit + 3 slots]. Pools with under 20 SOL at entry are skipped (live runners' floor). A hold
with no trades is flat (-1%). Also: gross (no cost) and sized at 0.5% of pool SOL (constant-product impact on both
legs, plus the 1%).

Jerome's aim (12-06): get in ahead of the snipers and sell into their buying straight after. The sniper block
gives non-creator buy count / SOL per slot C, C+1, C+2 (total, per pool, % of seed SOL); 'N bundle' prices our
entry behind the creator's own bundled buys.

Bundling block: how often the creator (the creation tx's fee payer) and other wallets buy in slot C, C+1, C+2;
slots from creation to the first swap; and whether slot-C rows chain (each tx's pre-state = the previous tx's
post-state, i.e. the file's in-slot order is the execution order the 'N best' row relies on).

Untouched pools, mid-to-mid: a hypothesis only (CLAUDE.md conventions). The creation slot is also where snipers
pay the biggest Jito tips; the dip runner's live trades lost ~29% true net per trade at 0.5% of pool.

    python research/creationbuy/creation_buy.py --flows ./flows-cache.jsonl [more.jsonl ...] \
        [--pulled pulled_all.json] [--holds 2,3,4] > creation.out

12-16 (Jerome: "does sniping the graduation work?"): the same rows on graduated pumpswap pools, the pump.fun
migration tx being the creation tx (research/gradflows/fetch_grad.py -> flows-grad.jsonl, first 180 s):
    python research/creationbuy/creation_buy.py --flows flows-grad.jsonl --holds 2,3,4,10,25,75,150 > gradsnipe.out
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from tradingbot import flurry_study as fl  # noqa: E402

HOLD = 2            # slots between the buy landing and the sell landing
COST = 0.01         # house round trip (pool fee + modest tip)
MIN_SOL = 20.0      # SOL at entry, as the live runners
FRAC = 0.005        # sized row: 0.5% of pool SOL (the armed dip runner's size)
PULL_SLACK = 3      # slots of slack on the scorer's pulled_ts, as joint_gate
SLOT_S = 0.4
TOL = 1e-6

_SEC, _SLOT, _PAYER, _TOKD, _SOLD, _TOKA, _SOLA = range(7)


def _failed(r):
    return len(r) > fl._FAILED and bool(r[fl._FAILED])


def creation_row(rows):
    """Index of the creation tx (first successful row, a deposit into empty vaults) or None."""
    for i, r in enumerate(rows):
        if _failed(r) or r[_SLOT] is None:
            continue
        td, sd, ta, sa = r[_TOKD] or 0.0, r[_SOLD] or 0.0, r[_TOKA] or 0.0, r[_SOLA] or 0.0
        if td > 0 and sd > 0 and abs(sa - sd) <= TOL * max(1.0, sa) and abs(ta - td) <= TOL * max(1.0, ta):
            return i
        return None
    return None


def _price(r):
    return (r[_SOLA] / r[_TOKA]) if r[_TOKA] and r[_TOKA] > 0 and r[_SOLA] is not None else None


def end_price(rows, slot):
    """Price after the last successful tx at or before the end of `slot` (carry-forward)."""
    p = None
    for r in rows:
        if r[_SLOT] is None or _failed(r):
            continue
        if r[_SLOT] > slot:
            break
        q = _price(r)
        if q:
            p = q
    return p


def trade(rows, k, exit_slot, pull_est, sol0_floor=MIN_SOL):
    """One trade: buy right after successful row k, sell at the end of exit_slot. Returns (ret, leg) or None.
    leg = (gross, SOL at entry, SOL at exit) for the sized row; ret = -1.0 on a rug."""
    entry, sol0 = _price(rows[k]), rows[k][_SOLA]
    if not entry or sol0 is None or sol0 < sol0_floor:
        return None
    floor = (1.0 - fl.PULL_DROP_FRAC) * sol0
    c_slot = rows[k][_SLOT]
    if pull_est is not None and c_slot <= pull_est <= exit_slot + PULL_SLACK:
        return -1.0, None
    sol_x = sol0
    for r in rows[k + 1:]:
        if r[_SLOT] is None or _failed(r):
            continue
        if r[_SLOT] > exit_slot:
            break
        if fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0) == "pull":
            return -1.0, None
        if r[_SOLA] is not None:
            if r[_SOLA] <= floor:
                return -1.0, None
            sol_x = r[_SOLA]
    px = end_price(rows, exit_slot)
    if not px:
        return None
    g = px / entry
    return g - 1.0, (g, sol0, sol_x)


def last_index_at_or_before(rows, slot):
    k = None
    for i, r in enumerate(rows):
        if r[_SLOT] is None or _failed(r):
            continue
        if r[_SLOT] > slot:
            break
        k = i
    return k


def pool_result(rec, create_ts=None, pulled_ts=None):
    """{'skip': reason} or {'rows': {name: (gross_ret, leg)}, 'bundle': {...}} for one launch_record rec."""
    rows = (rec or {}).get("txs") or []
    ci = creation_row(rows)
    if ci is None:
        return {"skip": "no creation tx"}
    C = rows[ci][_SLOT]
    creator = rows[ci][_PAYER]
    pull_est = None
    if pulled_ts and (create_ts or rec.get("create_ts")):
        est = C + int((float(pulled_ts) - float(create_ts or rec.get("create_ts"))) / SLOT_S)
        if est >= C:
            pull_est = est
    # bundling / activity
    b = {"creator_buys_C": 0, "other_buys_C": 0, "sells_C": 0, "creator_buys_C1_2": 0, "other_buys_C1_2": 0,
         "failed_C": 0, "chain_ok": 0, "chain_n": 0, "first_swap": None, "first_other_swap": None,
         "snipe_sol": [0.0, 0.0, 0.0], "snipe_n": [0, 0, 0], "creator_sol_C": 0.0,
         "creator_first_buy_sol": None, "txs_before_creator_buy": None}
    last_creator_C = ci
    first_creator_buy = None
    prev = rows[ci]
    for i in range(ci + 1, len(rows)):
        r = rows[i]
        if r[_SLOT] is None:
            continue
        d = r[_SLOT] - C
        if _failed(r):
            if d == 0:
                b["failed_C"] += 1
            continue
        kind = fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0)
        if kind == "buy" and 0 <= d <= 2:
            if r[_PAYER] != creator:
                b["snipe_sol"][d] += float(r[_SOLD] or 0.0)
                b["snipe_n"][d] += 1
            elif d == 0:
                b["creator_sol_C"] += float(r[_SOLD] or 0.0)
        if kind in ("buy", "sell"):
            if b["first_swap"] is None:
                b["first_swap"] = d
            if r[_PAYER] != creator and b["first_other_swap"] is None:
                b["first_other_swap"] = d
        if d == 0:
            b["chain_n"] += 1
            pre_t, pre_s = (r[_TOKA] or 0.0) - (r[_TOKD] or 0.0), (r[_SOLA] or 0.0) - (r[_SOLD] or 0.0)
            if abs(pre_t - (prev[_TOKA] or 0.0)) <= 1e-3 * max(1.0, pre_t) and \
                    abs(pre_s - (prev[_SOLA] or 0.0)) <= 1e-6 * max(1.0, pre_s):
                b["chain_ok"] += 1
            prev = r
            if kind == "buy":
                if r[_PAYER] == creator:
                    if first_creator_buy is None:
                        first_creator_buy = i
                        b["creator_first_buy_sol"] = float(r[_SOLD] or 0.0)
                        b["txs_before_creator_buy"] = b["chain_n"] - 1
                    b["creator_buys_C"] += 1
                else:
                    b["other_buys_C"] += 1
            elif kind == "sell":
                b["sells_C"] += 1
            if r[_PAYER] == creator:
                last_creator_C = i
        elif d in (1, 2) and kind == "buy":
            b["creator_buys_C1_2" if r[_PAYER] == creator else "other_buys_C1_2"] += 1
    p_seed, p_endC = _price(rows[ci]), end_price(rows, C)
    b["move_C"] = (p_endC / p_seed - 1.0) if p_seed and p_endC else None
    b["seed_sol"] = rows[ci][_SOLA]
    b["seed_tok"] = rows[ci][_TOKA]
    b["creator"] = creator
    b["creator_txs_C"] = sum(1 for r in rows[ci + 1:] if r[_SLOT] == C and not _failed(r) and r[_PAYER] == creator)
    out = {}
    out["N best"] = trade(rows, ci, C + HOLD - 1, pull_est)
    out["N bundle"] = trade(rows, last_creator_C, C + HOLD - 1, pull_est)
    # right behind the creator's FIRST buy in slot C (12-06, Jerome: fire on seeing it); only pools where it exists
    out["N creator 1st buy"] = (trade(rows, first_creator_buy, C + HOLD - 1, pull_est)
                                if first_creator_buy is not None else None)
    k1 = last_index_at_or_before(rows, C)
    out["N+1"] = trade(rows, k1, C + HOLD, pull_est)
    return {"rows": out, "bundle": b, "C": C}


def net(gross, leg, cost=COST, frac=0.0):
    if gross <= -0.999:
        return -1.0
    if frac:
        if leg is None:
            return None
        g, se, sx = leg
        return max(-1.0, min(g / ((1 + frac) * (1 + frac * se * g / sx)) - 1.0 - cost, fl.RET_CAP))
    return max(-1.0, min(gross - cost, fl.RET_CAP))


def stats(rets):
    rets = [r for r in rets if r is not None]
    if not rets:
        return "n 0"
    srt = sorted(rets)
    ex3 = statistics.fmean(srt[:-3]) if len(srt) > 3 else float("nan")
    win = 100.0 * sum(1 for r in rets if r > 0) / len(rets)
    rug = 100.0 * sum(1 for r in rets if r <= -0.999) / len(rets)
    return (f"n {len(rets):5d}  mean {100 * statistics.fmean(rets):+7.2f}%  median {100 * statistics.median(rets):+7.2f}%"
            f"  win {win:5.1f}%  rugs {rug:4.1f}%  ex-top3 mean {100 * ex3:+7.2f}%")


def _half(pool):
    return int(hashlib.sha1(("cb:" + pool).encode()).hexdigest(), 16) % 2


def _pct(xs, cond):
    return f"{100.0 * sum(1 for x in xs if cond(x)) / len(xs):5.1f}%" if xs else "  n/a"


def run(paths, pulled):
    seen, results, skips, per_file = set(), [], {}, []
    for path in paths:
        metas, have = fl.flows_from_file(path)
        used = 0
        for m in metas:
            if m["pool"] in seen:
                continue
            seen.add(m["pool"])
            rec = have.get(m["pool"])
            if not isinstance(rec, dict) or "txs" not in rec:
                skips["no creation tx"] = skips.get("no creation tx", 0) + 1
                continue
            res = pool_result(rec, m.get("create_ts"), pulled.get(m["pool"]))
            if "skip" in res:
                skips[res["skip"]] = skips.get(res["skip"], 0) + 1
                continue
            res["pool"], res["file"] = m["pool"], path
            res["ts"] = float(m.get("create_ts") or rec.get("create_ts") or 0)
            results.append(res)
            used += 1
        per_file.append((path, len(metas), used))
    return results, skips, per_file


def render(results, skips, per_file, n_pulled):
    L = [f"Creation-slot buy, strict {HOLD}-slot hold, cost {100 * COST:g}% round trip, min SOL at entry "
         f"{MIN_SOL:g}, rugs = LP pull / SOL <= 50% of entry / scorer pulled_ts ({n_pulled} pulled pools in file)",
         "files: " + "; ".join(f"{os.path.basename(p)} {n} pools, {u} with a creation tx" for p, n, u in per_file),
         "skipped: " + (", ".join(f"{k} {v}" for k, v in skips.items()) or "none"),
         f"pools with a creation tx: {len(results)}", ""]
    names = ("N best", "N bundle", "N+1")
    tmed = statistics.median([r["ts"] for r in results]) if results else 0
    files = sorted({r["file"] for r in results})
    for name in names:
        tr = [(r, r["rows"].get(name)) for r in results]
        tr = [(r, t) for r, t in tr if t is not None]
        L.append(f"== entry {name}  ({sum(1 for r in results if r['rows'].get(name) is None)} pools under "
                 f"{MIN_SOL:g} SOL or unpriced)")
        L.append("  net 1%            " + stats([net(g, lg) for _, (g, lg) in tr]))
        L.append("  gross (no cost)   " + stats([net(g, lg, cost=0.0) for _, (g, lg) in tr]))
        L.append(f"  0.5% of pool + 1% " + stats([net(g, lg, frac=FRAC) for _, (g, lg) in tr]))
        L.append(f"  flat holds (no price change): {_pct([g for _, (g, _) in tr], lambda g: abs(g) < 1e-12)}")
        for lab, keep in (("time half 1", lambda r: r["ts"] <= tmed), ("time half 2", lambda r: r["ts"] > tmed),
                          ("hash half A", lambda r: _half(r["pool"]) == 0),
                          ("hash half B", lambda r: _half(r["pool"]) == 1)):
            L.append(f"  {lab:17s} " + stats([net(g, lg) for r, (g, lg) in tr if keep(r)]))
        if len(files) > 1:
            for f in files:
                L.append(f"  {os.path.basename(f)[:17]:17s} " + stats([net(g, lg) for r, (g, lg) in tr
                                                                       if r["file"] == f]))
        L.append("")
    B = [r["bundle"] for r in results]
    L.append("== bundling and activity around creation (all pools with a creation tx)")
    L.append(f"  creator buys in slot C:            {_pct(B, lambda b: b['creator_buys_C'] > 0)} of pools")
    L.append(f"  other wallets buy in slot C:       {_pct(B, lambda b: b['other_buys_C'] > 0)}")
    L.append(f"  any sell in slot C:                {_pct(B, lambda b: b['sells_C'] > 0)}")
    L.append(f"  reverted txs in slot C (if file has them): {_pct(B, lambda b: b['failed_C'] > 0)}")
    L.append(f"  creator buys in C+1..C+2:          {_pct(B, lambda b: b['creator_buys_C1_2'] > 0)}")
    L.append(f"  other wallets buy in C+1..C+2:     {_pct(B, lambda b: b['other_buys_C1_2'] > 0)}")
    L.append(f"  no swap at all in C..C+2:          "
             f"{_pct(B, lambda b: b['first_swap'] is None or b['first_swap'] > 2)}")
    fs = sorted(b["first_swap"] for b in B if b["first_swap"] is not None)
    fo = sorted(b["first_other_swap"] for b in B if b["first_other_swap"] is not None)
    for lab, xs in (("first swap (anyone)", fs), ("first swap (not creator)", fo)):
        if xs:
            q = lambda p: xs[min(len(xs) - 1, int(p * len(xs)))]  # noqa: E731
            L.append(f"  slots from creation to {lab}: p10 {q(0.1)}  median {q(0.5)}  p90 {q(0.9)}"
                     f"  (none in window: {len(B) - len(xs)})")
    mv = [b["move_C"] for b in B if b["move_C"] is not None]
    if mv:
        L.append(f"  price move inside slot C (creation -> end of C): median {100 * statistics.median(mv):+.2f}%"
                 f"  mean {100 * statistics.fmean(mv):+.2f}%  pools moved {_pct(mv, lambda x: abs(x) > 1e-12)}")
    L.append("  sniper buys (wallets other than the creator) by slot after creation:")
    for d, lab in ((0, "C (=N)"), (1, "C+1"), (2, "C+2")):
        sol = [b["snipe_sol"][d] for b in B]
        rel = [b["snipe_sol"][d] / b["seed_sol"] for b in B if b["seed_sol"]]
        hit = [x for x in sol if x > 0]
        L.append(f"    {lab:7s} pools with any {_pct(sol, lambda x: x > 0)}  buys {sum(b['snipe_n'][d] for b in B):6d}"
                 f"  SOL total {sum(sol):9.1f}  mean/pool {statistics.fmean(sol):6.2f}"
                 f"  median where any {statistics.median(hit) if hit else 0:6.2f}"
                 f"  mean % of seed SOL {100 * statistics.fmean(rel) if rel else 0:6.2f}%")
    cs = [b["creator_sol_C"] for b in B if b["creator_sol_C"] > 0]
    if cs:
        L.append(f"  creator's own buy SOL in slot C where it bought: median {statistics.median(cs):.2f}"
                 f"  mean {statistics.fmean(cs):.2f}")
    cn, ck = sum(b["chain_n"] for b in B), sum(b["chain_ok"] for b in B)
    L.append(f"  slot-C rows that chain on the previous row: {ck}/{cn}"
             + (f" ({100.0 * ck / cn:.1f}%)" if cn else ""))
    ss = sorted(b["seed_sol"] for b in B if b["seed_sol"] is not None)
    if ss:
        L.append(f"  seed SOL: p10 {ss[len(ss) // 10]:.1f}  median {ss[len(ss) // 2]:.1f}  p90 "
                 f"{ss[min(len(ss) - 1, 9 * len(ss) // 10)]:.1f}  (under {MIN_SOL:g}: "
                 f"{_pct(ss, lambda s: s < MIN_SOL)})")
    return "\n".join(L)


def main(argv=None):
    global HOLD
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0} (step 19a pulled_all.json)")
    ap.add_argument("--holds", default=str(HOLD),
                    help="comma list of holds in slots, one report each (12-16, graduation snipe: 2,3,4,10,25,75,150)")
    a = ap.parse_args(argv)
    pulled = json.load(open(a.pulled)) if a.pulled else {}
    for h in [int(x) for x in a.holds.split(",") if x.strip()]:
        HOLD = h
        results, skips, per_file = run(a.flows, pulled)
        print(f"######## hold {h} slots (~{h * SLOT_S:.1f} s)", flush=True)
        print(render(results, skips, per_file, sum(1 for v in pulled.values() if v)), flush=True)
        print("", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
