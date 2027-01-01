#!/usr/bin/env python3
"""01-01 Jerome (going live bundle-trader only, 0.5 SOL, hold 900 s, SL 25 from 2 s, trail 25 armed at +110, no TP):
'let's replay the trades we weren't live for during that period' = every bundled migration since --since
(default 2026-12-27 19:42 UTC) that passed the bundle trader's gates while it was not buying, on exactly the two
winners' settings. First reproduce the two live winners (B4pbkQGz +102.3%, DRxutXhk +64.4%).

    plan    FREE. Lists the candidates (garm_crew decisions, bundled, gates passed, skipped only because the trader
            was not buying: 'dry' / crew caps) and the other skips, plus the check trades (live garm_trade crew
            rows with a bag). Credit estimate: 10 credits per 100 pool txs; a pool's first 15 min is unknown until
            fetched, so fetch the check trades first and read their real cost.
    fetch   PAID, Helius main key from env. Nothing spent without --go. --check-only = the live check trades only.
            Pool states from the migration to entry + --secs (930) via getTransactionsForAddress (100 txs / 10
            credits per page). One row per pool in --paths, written as each pool finishes; a rerun skips saved pools.
            01-01: no credit cap by default (--max-credits N sets one), the running credit count is printed, the
            pool in progress is checkpointed after every page (part-<pool>.json; a rerun resumes there), and a pool
            stops as soon as its SL / trail exit and fill state are in the path (--full = always to +--secs; a
            report at other settings that needs past the cut says 'refetch').
    report  FREE. Entry = pool state at the end of slot migration + --lag - 1 (lag 1 = the state our buy meets at the
            front of slot +1, where both winners landed; --entry-pos end = behind every tx of slot +lag). Tokens =
            constant product on vault quote + boost (boost = 85.005 - vault SOL after the migration tx) at --fee-bps
            on the input; no bag if that is below the row's min_out (the seed-state big-buy guard: >= 5 SOL went in
            ahead) = fee only. Bag value on every later pool state (same pricing), time from the entry state's
            blockTime (1 s resolution). Exits: SL 25 % (from +2 s), trail 25 % off the peak once a value reached
            +110 %, else sell at the last state before +900 s. A trip fills at the first pool state >= --sell-lag
            slots after the tripping state (live: the sell lands ~1-3 slots later); 'at trip' shown apart. Costs:
            --fixed SOL per trade (priority fees + Sender tips on buy and sell, token account rent comes back).
            Pools that go quiet carry their last state (a dump counts as it fell). Then: all candidates
            independent, and AS LIVE (one bundle bag at a time, overlapping migrations skipped, optional caps
            --max-trades 10 / --max-loss 1.0 SOL in time order). Halves by time, worst losses, share of the top two.

Run in /root/ls/gradfilter (needs crewexit.py, crewpm.py and gradfilter.new / gradfilter.py beside it).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics as stx
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crewexit  # noqa: E402

gf = crewexit.gf
POOL_OPEN_SOL = 85.005
BUYING_SKIPS = ("dry", "crew max trades", "crew max loss")


def ts(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%m-%d %H:%M") if t else "-"


def since_ts(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()


# -- candidates ------------------------------------------------------------------------------------------------------
def load(a):
    since = since_ts(a.since)
    decs, live, other = [], [], {}
    for p in a.rows:
        for r in gf.read_jsonl(p):
            if r.get("kind") == "garm_trade" and r.get("crew") and (r.get("tokens") or 0) > 0:
                live.append(r)
            if r.get("kind") != "garm_crew" or (r.get("t") or 0) < since or not r.get("match"):
                continue
            sk = str(r.get("skip") or "")
            if sk.startswith(("rts", "top10", "top1")):
                continue
            if sk.startswith(BUYING_SKIPS):
                decs.append(r)
            else:
                other[sk[:60] or "(armed: live trade)"] = other.get(sk[:60] or "(armed: live trade)", 0) + 1
    seen, cands = set(), []
    for r in sorted(decs, key=lambda x: x.get("t") or 0):
        if r.get("pool") and r["pool"] not in seen:
            seen.add(r["pool"])
            cands.append(r)
    want = [w.strip() for w in a.check.split(",") if w.strip()]
    checks = [r for r in live if any((r.get("mint") or "").startswith(w) for w in want)]
    a._missed = missed_rows(a)
    return cands, checks, other


def missed_rows(a):
    """01-01: the 12-26/27 bundle no-bags the wait rule recovers (crewrule: it fires in the real pool creation slot),
    outside the 66 (they were live buys that landed 3012). One garm_trade crew row per mint prefix in --missed."""
    want = [w.strip() for w in (a.missed or "").split(",") if w.strip()]
    out, seen = [], set()
    for p in a.rows:
        for r in gf.read_jsonl(p):
            if r.get("kind") != "garm_trade" or not r.get("crew") or (r.get("tokens") or 0) > 0:
                continue
            m = r.get("mint") or ""
            if any(m.startswith(w) for w in want) and r.get("pool") and r["pool"] not in seen:
                seen.add(r["pool"])
                out.append(r)
    return sorted(out, key=lambda x: x.get("t") or 0)


def job(r, live=False):
    return {"pool": r.get("pool"), "mint": r.get("mint"), "mig_slot": r.get("slot"), "t": r.get("t"),
            "min_out": r.get("min_out"), "live": live, "tokens_live": r.get("tokens") if live else None,
            "landed_slot": r.get("landed_slot") if live else None,
            "net_live": r.get("true_net_sol") if live else None, "cost_lam": r.get("cost_lam") if live else None,
            "top10": r.get("top10"), "rts": r.get("rts")}


def cmd_plan(a):
    cands, checks, other = load(a)
    print("== bundle replay plan since %s UTC: %d candidates (bundled, gates passed, trader not buying), %d check "
          "trades" % (a.since, len(cands), len(checks)))
    for k, n in sorted(other.items(), key=lambda kv: -kv[1]):
        print("   not a candidate: %3d  %s" % (n, k))
    for r in checks:
        print("   CHECK %s %s pool %s mig slot %s landed %s live %+.4f SOL" % (
            ts(r.get("t")), (r.get("mint") or "")[:8], (r.get("pool") or "")[:8], r.get("slot"),
            r.get("landed_slot"), r.get("true_net_sol") or 0))
    for r in cands:
        print("   %s %s pool %s mig slot %s rts %s top10 %s skip %s" % (
            ts(r.get("t")), (r.get("mint") or "")[:8], (r.get("pool") or "")[:8], r.get("slot"), r.get("rts"),
            r.get("top10"), str(r.get("skip"))[:40]))
    n = len(cands) + len(checks)
    print("credits: 10 per 100 pool txs; a graduated pool's first 15 min is ~1k-10k txs = ~100-1,000 credits, so "
          "%d pools ~ %d-%d credits (rough). Fetch the %d check trades first (--check-only --go) and read their real "
          "cost per pool before the rest." % (n, n * 100, n * 1000, len(checks)))


def _part_path(a, pool):
    return os.path.join(os.path.dirname(os.path.abspath(a.paths)) or ".", "part-%s.json" % pool)


def _save_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def exit_seen(j, states, a):
    """01-01: True once the replay on the states so far has tripped SL / trail AND holds the fill state (>= sell lag
    slots after the trip), or shows no bag: later pool txs can't change the result at these settings."""
    res, why = replay(j, {"states": states}, a)
    if res is None:
        return False
    if res.get("nobag"):
        return True
    return bool(res.get("trip_slot")) and states[-1][1] >= res["trip_slot"] + a.sell_lag


def fetch_pool(rpc, j, a):
    """Pool states [bt, slot, quote SOL, base tokens] from the decision time to entry + --secs, same filters and rows
    as crewexit.fetch_path (saved format unchanged). 01-01 (Jerome: no cap, don't pay twice): the page cursor + states
    so far go to part-<pool>.json after EVERY page (a stop or crash resumes there); with --stop-at-exit (default on)
    the pool stops once SL / trail has tripped and its fill state is in (row 'cut' = those settings: a report at
    other settings that runs past the cut says so)."""
    pool, mint, entry_slot, t_dec = j["pool"], j["mint"], int(j["mig_slot"]) + 1, j["t"]
    pp = _part_path(a, pool)
    part = {}
    if os.path.exists(pp):
        try:
            part = json.load(open(pp))
        except Exception:  # noqa: BLE001
            part = {}
    states, tok = part.get("states") or [], part.get("tok")
    pages, t0, spent = part.get("pages") or 0, part.get("t0"), part.get("credits") or 0
    if part:
        print("  %s resuming at page %d (%d states, %d credits already spent)" % (pool[:8], pages, len(states), spent))
    cut, done = None, bool(part.get("done"))
    while not done and pages < a.max_pages:
        flt = {"status": "succeeded"}
        if t_dec:
            flt["blockTime"] = {"gte": int(t_dec) - 10}
        else:
            flt["slot"] = {"gte": int(entry_slot) - 4}
        opts = {"sortOrder": "asc", "filters": flt}
        if tok:
            opts["paginationToken"] = tok
        c0 = rpc.credits
        res = rpc.gtfa(pool, opts)
        if res is None:
            raise RuntimeError("pool history call failed")
        spent += rpc.credits - c0
        pages += 1
        data = res.get("data") or []
        for tx in data:
            st = gf.pool_state(tx, pool, mint)
            bt, sl = tx.get("blockTime"), tx.get("slot")
            if st and sl is not None and sl >= entry_slot - 4:
                states.append([bt, sl, round(st[0], 9), round(st[1], 6)])
            if t0 is None and sl is not None and sl >= entry_slot and bt:
                t0 = bt
            if t0 is not None and bt and bt > t0 + a.secs:
                done = True
                break
        tok = res.get("paginationToken")
        if not data or not tok:
            done = True
        if not done and a.stop_at_exit and pages % 5 == 0 and exit_seen(j, states, a):
            cut = {"sl": a.sl, "sl_delay": a.sl_delay, "trail": a.trail, "arm": a.arm, "size": a.size,
                   "lag": a.lag, "entry_pos": a.entry_pos, "sell_lag": a.sell_lag}
            done = True
        _save_atomic(pp, {"pool": pool, "tok": tok, "states": states, "pages": pages, "t0": t0, "credits": spent,
                          "done": done, "cut": cut})
        if pages % 50 == 0:
            print("    %s page %d, %d states, %d credits so far" % (pool[:8], pages, len(states), spent), flush=True)
    return states, pages, t0, spent, cut, pp


def cmd_fetch(a):
    cands, checks, _ = load(a)
    jobs = [job(r, True) for r in checks] + ([] if a.check_only else [job(r) for r in cands])
    if a.missed_only:
        # own file, so a fetch of the 66 running at the same time never shares crewreplay/paths.jsonl
        jobs, a.paths = [job(r) for r in a._missed], a.missed_paths
        print("missed group: %d pools -> %s" % (len(jobs), a.paths))
    have = {r.get("pool") for r in gf.read_jsonl(a.paths) if r.get("states") is not None}
    todo = [j for j in jobs if j["pool"] and j["mint"] and j["mig_slot"] and j["pool"] not in have]
    cap = a.max_credits if a.max_credits and a.max_credits > 0 else 10 ** 12
    print("pools %d, saved %d, to fetch %d (%s); credits counted at 10 per 100-tx page%s" % (
        len(jobs), len(jobs) - len(todo), len(todo), ("cap %d credits" % cap) if cap < 10 ** 12 else "no credit cap",
        ", each pool stops once its exit is in the path (--full = always to +%d s)" % a.secs if a.stop_at_exit else ""))
    if not a.go:
        print("nothing spent: add --go")
        return
    os.makedirs(os.path.dirname(os.path.abspath(a.paths)) or ".", exist_ok=True)
    rpc = gf.RPC(a.rps, cap)
    done = []
    with open(a.paths, "a") as fh:
        for j in todo:
            try:
                states, pages, t0, spent, cut, pp = fetch_pool(rpc, j, a)
            except gf.CapReached:
                print("credit cap reached; rerun the same command to continue (the pool in progress resumes from its "
                      "part file, saved pools are kept)")
                break
            except Exception as e:  # noqa: BLE001
                print("  ERR %s %s (part file kept, rerun resumes)" % (j["pool"][:8], str(e)[:120]))
                continue
            row = {"pool": j["pool"], "mint": j["mint"], "mig_slot": j["mig_slot"], "t0": t0, "states": states,
                   "pages": pages, "credits": spent}
            if cut:
                row["cut"] = cut
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            try:
                os.remove(pp)
            except OSError:
                pass
            done.append(spent)
            print("  %s %s states %d pages %d credits %d (run total %d)%s%s" % (
                (j["mint"] or "")[:8], j["pool"][:8], len(states), pages, spent, rpc.credits,
                "  stopped at exit" if cut else "", "  [CHECK]" if j["live"] else ""), flush=True)
    if done:
        left = len(todo) - len(done)
        print("done, %d credits this run, %.0f per pool; %d pools left ~%d credits at that rate" % (
            rpc.credits, stx.mean(done), left, left * stx.mean(done)))


# -- replay ----------------------------------------------------------------------------------------------------------
def replay(j, rec, a):
    """-> dict(res) or (None, why). States [bt, slot, quote SOL, base tokens (ui)]."""
    st = [s for s in rec.get("states") or [] if s[1] is not None and s[2] and s[3]]
    dec = int(j["mig_slot"])           # the shred migration we reacted to (may be a FAILED attempt)
    if not st:
        return None, "no pool state after the decision (pool never created in the window)"
    first = st[0]
    if first[1] < dec:
        return None, "pool older than the decision slot (state at %s < %s)" % (first[1], dec)
    if not 50 <= first[2] <= 100:
        return None, "first pool state %.1f SOL in the vault: not a fresh migration" % first[2]
    # 01-01: entry is measured from the SUCCESSFUL migration = the first pool state (the tx that created the pool),
    # not from the shred slot we reacted to; gap = real migration slot - decision slot (> 0 = we reacted to a failed
    # attempt first, live needs a wait for the pool to get this trade)
    mig = first[1]
    boost = POOL_OPEN_SOL - first[2] if 0 <= POOL_OPEN_SOL - first[2] <= 40 else a.boost
    f = a.fee_bps / 1e4
    own = None
    if j.get("live") and j.get("tokens_live") and j.get("landed_slot"):
        # 01-01: a live check trade's own buy IS in the saved states (the pool's history): find it by its token
        # delta in the landing slot and price at that exact position; later states already hold our buy
        want = float(j["tokens_live"]) / 10 ** a.decimals
        for i in range(1, len(st)):
            if st[i][1] == int(j["landed_slot"]) and abs((st[i - 1][3] - st[i][3]) - want) <= 0.005 * want:
                own = i
                break
    if own is not None:
        e = st[own - 1]
        tok = float(j["tokens_live"]) / 10 ** a.decimals
        dq = db = 0.0
        post = st[own:]
        entry_how = "our own buy found in the pool's history (slot %s, %d txs into the pool's life)" % (st[own][1], own)
    else:
        cut = mig + a.lag - (1 if a.entry_pos == "front" else 0)
        pre = [s for s in st if s[1] <= cut]
        if not pre:
            return None, "no state at entry"
        e = pre[-1]
        x = a.size * (1 - f)
        tok = e[3] * x / (e[2] + boost + x)
        if j.get("min_out") and tok * 10 ** a.decimals < float(j["min_out"]):
            return {"nobag": True, "pct": -a.nobag_fee / a.size * 100, "net": -a.nobag_fee, "tok": tok,
                    "boost": boost, "entry_slot": e[1], "gap": mig - dec, "mig": mig}, None
        # our buy moves the pool: later states carry the market's flow on top of the reserves after our buy
        dq, db = a.size * (1 - f), tok
        post = [s for s in st if s[1] > e[1]]
        entry_how = "rule entry (end of slot %s)" % e[1] if j.get("live") else None
    val = lambda s: (s[2] + dq + boost) * tok * (1 - f) / (max(s[3] - db, 1e-9) + tok * (1 - f))
    bt0 = e[0] or (post[0][0] if post else None)
    path = [(0.0, e[1], val(e))] + [((s[0] or bt0) - bt0, s[1], val(s)) for s in post]
    cover = path[-1][0]
    S = a.size
    peak, armed, trip = 0.0, False, None
    last = 0
    for i, (t, sl, v) in enumerate(path):
        if t > a.hold:
            break
        last = i
        if a.sl and t >= a.sl_delay and v <= S * (1 - a.sl / 100.0):
            trip = (i, "sl")
            break
        if a.trail and armed and v <= peak * (1 - a.trail / 100.0):
            trip = (i, "trail")
            break
        peak = max(peak, v)
        if not armed and peak >= S * (1 + a.arm / 100.0):
            armed = True
    best = max(v for t, sl, v in path if t <= a.hold)
    if trip:
        i, kind = trip
        tsl = path[i][1] + a.sell_lag
        k = next((m for m in range(i, len(path)) if path[m][1] >= tsl), len(path) - 1)
        v_fill, v_trip, t_exit = path[k][2], path[i][2], path[i][0]
        trip_slot = path[i][1]
    else:
        trip_slot = None
        if rec.get("cut") and cover < a.hold:
            return None, ("path was fetched only to the exit at other settings (%s): refetch this pool with "
                          "fetch --full" % ", ".join("%s %s" % kv for kv in sorted(rec["cut"].items())))
        kind = "hold" if cover >= a.hold else "hold (pool quiet, last state)"
        v_fill = v_trip = path[last][2]
        t_exit = path[last][0]
    net = v_fill - S - a.fixed
    return {"nobag": False, "pct": net / S * 100, "net": net, "pct_trip": (v_trip - S - a.fixed) / S * 100,
            "exit": kind, "t_exit": t_exit, "best_pct": (best - S) / S * 100, "tok": tok, "boost": boost,
            "entry_slot": e[1], "cover": cover, "armed": armed, "gap": mig - dec, "trip_slot": trip_slot, "mig": mig,
            "entry_how": entry_how}, None


def stats(lab, rs, a):
    if not rs:
        print("  %-34s n   0" % lab)
        return
    p = [r["pct"] for r in rs]
    n = len(p)
    net = [r["net"] for r in rs]
    tot = sum(net)
    top2 = sum(sorted(net, reverse=True)[:2])
    h = n // 2
    hm = lambda q: ("%+6.1f%% (%+.3f SOL)" % (stx.mean([r["pct"] for r in q]), sum(r["net"] for r in q))) if q else "n/a"
    print("  %-34s n %3d  win %3.0f%%  mean %+6.1f%%  median %+6.1f%%  total %+.3f SOL  top-2 %+.3f SOL (rest %+.3f)"
          "  h1 %s  h2 %s  no-bag %d" % (lab, n, 100.0 * sum(x > 0 for x in p) / n, stx.mean(p), stx.median(p), tot,
                                        top2, tot - top2, hm(rs[:h]), hm(rs[h:]), sum(r["nobag"] for r in rs)))


def cmd_report(a):
    cands, checks, _ = load(a)
    saved = {r["pool"]: r for r in gf.read_jsonl(a.paths) if r.get("states") is not None}
    print("== BUNDLE REPLAY since %s UTC: %g SOL, hold %g s, SL %g%% from +%gs, trail %g%% armed at +%g%%, TP off | "
          "entry end of slot mig+%d%s, fee %g bps, sell fill >= %d slots after the trip, fixed %.4f SOL/trade, "
          "no-bag fee %.4f" % (a.since, a.size, a.hold, a.sl, a.sl_delay, a.trail, a.arm, a.lag - (1 if a.entry_pos == "front" else 0),
                               " (front of +%d)" % a.lag if a.entry_pos == "front" else "", a.fee_bps, a.sell_lag,
                               a.fixed, a.nobag_fee))
    print("\n== CHECK: live winners replayed")
    for r in checks:
        j = job(r, True)
        rec = saved.get(j["pool"])
        if not rec:
            print("   %s path not fetched (fetch --check-only --go)" % (j["mint"] or "")[:8])
            continue
        res, why = replay(j, rec, a)
        if res is None:
            print("   %s %s" % ((j["mint"] or "")[:8], why))
            continue
        live_pct = (j["net_live"] or 0) / a.size * 100
        tl = (j["tokens_live"] or 0) / 10 ** a.decimals
        print("   %s live %+.1f%% (%+.4f SOL, landed slot %s = shred mig+%s, real mig gap %s)  replay %+.1f%% (%+.4f SOL) exit %s at %.0f s, "
              "best %+.0f%% | tokens replay %.0f vs live %.0f (%+.1f%%), entry state slot %s, boost %.2f | real migration (pool's first state) slot %s | %s" % (
                  (j["mint"] or "")[:8], live_pct, j["net_live"] or 0, j["landed_slot"],
                  (j["landed_slot"] or 0) - (j["mig_slot"] or 0), res.get("gap"), res["pct"], res["net"], res.get("exit"),
                  res.get("t_exit") or 0, res.get("best_pct") or 0, res["tok"], tl,
                  100 * (res["tok"] / tl - 1) if tl else 0, res["entry_slot"], res["boost"], res.get("mig"),
                  res.get("entry_how")))
        r2, w2 = replay(dict(j, live=False), rec, a)
        print("      same pool at the RULE entry (what the candidates get): %s" % (
            ("%+.1f%% (%+.4f SOL) exit %s at %.0f s, tokens %.0f, entry state slot %s" % (
                r2["pct"], r2["net"], r2.get("exit"), r2.get("t_exit") or 0, r2["tok"], r2["entry_slot"]))
            if r2 else w2))

    msaved = {r["pool"]: r for r in gf.read_jsonl(a.missed_paths) if r.get("states") is not None} \
        if os.path.exists(a.missed_paths) else {}
    mrows = []
    print("\n== MISSED 12-26/27 NO-BAGS the wait rule recovers (%d; outside the 66): entry from the real pool creation "
          "(the new rule fires on the attempt in that slot)" % len(a._missed))
    for r in a._missed:
        j = job(r)
        rec = msaved.get(j["pool"]) or saved.get(j["pool"])
        if not rec:
            print("   %s %-8s path not fetched (fetch --missed-only --go)" % (ts(j["t"]), (j["mint"] or "")[:8]))
            continue
        res, why = replay(j, rec, a)
        if res is None:
            print("   %s %-8s %s" % (ts(j["t"]), (j["mint"] or "")[:8], why))
            continue
        mrows.append(dict(j, **res))
        if res["nobag"]:
            print("   %s %-8s NO BAG (entry below the big-buy guard) %+.4f SOL" % (ts(j["t"]), (j["mint"] or "")[:8],
                                                                                 res["net"]))
        else:
            print("   %s %-8s creation slot %s (%s slots after our old fire) %+7.1f%% %+.4f SOL exit %-5s at %4.0f s "
                  "best %+6.0f%% top10 %s rts %s" % (ts(j["t"]), (j["mint"] or "")[:8], res.get("mig"), res.get("gap"),
                                                     res["pct"], res["net"], res["exit"][:5], res["t_exit"],
                                                     res["best_pct"], j.get("top10"), j.get("rts")))
    if mrows:
        stats("MISSED group", mrows, a)

    rows, miss = [], []
    for r in cands:
        j = job(r)
        rec = saved.get(j["pool"])
        if not rec:
            miss.append((j, "path not fetched"))
            continue
        res, why = replay(j, rec, a)
        if res is None:
            miss.append((j, why))
            continue
        rows.append(dict(j, **res))
    print("\n== CANDIDATES: %d, replayed %d, left out %d" % (len(cands), len(rows), len(miss)))
    for j, why in miss[:20]:
        print("   left out %s %s: %s" % (ts(j["t"]), (j["mint"] or "")[:8], why))
    if len(miss) > 20:
        print("   ... %d more left out" % (len(miss) - 20))
    stats("ALL (each trade on its own)", rows, a)
    stats("  real migration = the shred one (gap 0)", [r for r in rows if r["gap"] == 0], a)
    stats("  real migration 1-2 slots later", [r for r in rows if 1 <= r["gap"] <= 2], a)
    stats("  real migration > 2 slots later", [r for r in rows if r["gap"] > 2], a)
    print("   gap = slot of the pool's creating tx - slot of the shred migration we reacted to; > 0 = the first attempt "
          "failed (live shred fire would 3012 on those unless it waits for the pool)")
    # as live: one bag at a time, in time order, optional caps
    busy_until, live_rows, skipped, n_tr, loss = 0.0, [], 0, 0, 0.0
    for r in rows:
        if (r["t"] or 0) < busy_until:
            skipped += 1
            continue
        if a.max_trades and n_tr >= a.max_trades:
            break
        if a.max_loss and loss <= -a.max_loss:
            break
        live_rows.append(r)
        if not r["nobag"]:
            n_tr += 1
            busy_until = (r["t"] or 0) + (r.get("t_exit") or 0) + 5
        loss += r["net"]
    stats("AS LIVE (one bag at a time%s)" % (", caps %d trades / %.1f SOL" % (a.max_trades, a.max_loss)
                                             if (a.max_trades or a.max_loss) else ""), live_rows, a)
    print("   as live: %d candidates skipped because a bag was still open" % skipped)
    ex = {}
    for r in rows:
        ex[r.get("exit", "no bag")] = ex.get(r.get("exit", "no bag"), 0) + 1
    print("   exits: " + ", ".join("%s %d" % kv for kv in sorted(ex.items(), key=lambda kv: -kv[1])))
    trips = [r for r in rows if r.get("exit") in ("sl", "trail")]
    if trips:
        print("   stops/trails: fill %+.1f%% mean vs %+.1f%% if filled at the tripping state" % (
            stx.mean(r["pct"] for r in trips), stx.mean(r["pct_trip"] for r in trips)))
    print("\n   worst 8: " + ", ".join("%s %+.0f%% (%s)" % ((r["mint"] or "")[:8], r["pct"], r.get("exit", "no bag"))
                                     for r in sorted(rows, key=lambda r: r["pct"])[:8]))
    print("   best 5:  " + ", ".join("%s %+.0f%% (%s, best %+.0f%%)" % ((r["mint"] or "")[:8], r["pct"], r.get("exit"),
                                                                     r.get("best_pct") or 0)
                                     for r in sorted(rows, key=lambda r: -r["pct"])[:5]))
    print("\n== EVERY TRADE (time order)")
    for r in rows:
        if r["nobag"]:
            print("   %s %-8s NO BAG (entry below the big-buy guard) %+.4f SOL" % (ts(r["t"]), (r["mint"] or "")[:8],
                                                                                 r["net"]))
            continue
        print("   %s %-8s gap %3s %+7.1f%% %+.4f SOL  exit %-5s at %4.0f s  best %+6.0f%%  at-trip %+6.1f%%  covered %4.0f s  "
              "top10 %s rts %s" % (ts(r["t"]), (r["mint"] or "")[:8], r["gap"], r["pct"], r["net"], r["exit"][:5], r["t_exit"],
                                   r["best_pct"], r["pct_trip"], r["cover"], r.get("top10"), r.get("rts")))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("plan", "fetch", "report"))
    ap.add_argument("--rows", action="append", default=None)
    ap.add_argument("--since", default="2026-12-27T19:42")
    ap.add_argument("--check", default="B4pbkQGz,DRxutXhk")
    ap.add_argument("--paths", default="crewreplay/paths.jsonl")
    ap.add_argument("--secs", type=int, default=930)
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--missed", default="4eDi7sD9,FktyArJz,4hKBAWqB,AiXr5eWV,BARfMJoE,68WnYsWX",
                    help="01-01: mint prefixes of the 12-26/27 no-bags the wait rule recovers")
    ap.add_argument("--missed-paths", default="crewreplay/missed.jsonl")
    ap.add_argument("--missed-only", action="store_true", help="fetch only the missed group (own file)")
    ap.add_argument("--max-credits", type=int, default=0, help="0 = no cap (default, Jerome 01-01)")
    ap.add_argument("--max-pages", type=int, default=100000)
    ap.add_argument("--full", dest="stop_at_exit", action="store_false",
                    help="fetch every pool to entry + --secs (default: stop once the exit is in the path)")
    ap.add_argument("--rps", type=float, default=4.0)
    ap.add_argument("--size", type=float, default=0.5)
    ap.add_argument("--hold", type=float, default=900.0)
    ap.add_argument("--sl", type=float, default=25.0)
    ap.add_argument("--sl-delay", type=float, default=2.0)
    ap.add_argument("--trail", type=float, default=25.0)
    ap.add_argument("--arm", type=float, default=110.0)
    ap.add_argument("--lag", type=int, default=1)
    ap.add_argument("--entry-pos", choices=("front", "end"), default="front")
    ap.add_argument("--sell-lag", type=int, default=2)
    ap.add_argument("--fee-bps", type=float, default=125.0)
    ap.add_argument("--boost", type=float, default=17.6, help="used when the migration state is missing")
    ap.add_argument("--decimals", type=int, default=6)
    ap.add_argument("--fixed", type=float, default=0.0015)
    ap.add_argument("--nobag-fee", type=float, default=0.0005)
    ap.add_argument("--max-trades", type=int, default=0)
    ap.add_argument("--max-loss", type=float, default=0.0)
    a = ap.parse_args(argv)
    a.rows = a.rows or ["/root/ls/prev2/grad-ride.jsonl"]
    {"plan": cmd_plan, "fetch": cmd_fetch, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
