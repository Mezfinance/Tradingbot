#!/usr/bin/env python3
"""12-23 Jerome on the bundle tester (grad_arm GRAD_CREW, paper): 'replay those for me. I'm considering two things:
hold of 120 and 30% SL, or a combination of both.'

Replays the FILLED paper trades (garm_crew_paper paper_v 2, decisions since --since under --top10-cut) under other
exits, on the pool's real successive states, and runs the same exits on the backtest's bundled set.

Paper rows keep no price path (plain 300 s hold = one read at the end), so the pool path is fetched:

    fetch   PAID (Helius main key from env, ~10 credits per 100 pool txs; a pool's first ~5 min is a few hundred to a
            few thousand txs). Prints the pools and a credit estimate and spends nothing without --go; --max-credits
            caps the run; one row per pool in --paths (resumes, skips pools already saved).
    report  FREE. Per paper trade: entry = the paper's own tokens (row 'tokens', 0.5 SOL in), bag valued on every
            later pool state (vault + the paper's boost, pool fee --fee-bps) = paper's own pricing, time measured from
            the entry slot. Check A first: 300 s plain hold vs the booked paper_pct, per trade and in sum.
            Cells: hold 60 / 120 / 180 / 300 s x SL off / 30 % (SL armed from +2 s, as the ride). SL fills at the NEXT
            pool state after the one that trips it (these pools gap); the fill AT the tripping state is shown apart.
            Sets: all filled, top10 < 0.30. Then every trade on a line. Then (with --dir) the backtest's bundled set
            (gradfilter pools.jsonl, same gates as the tester: bundled, rts <= --rts, skip >= --big-sol buy in the
            migration slot, lag 1) at top10 < 0.5 / 0.35 / 0.30, same cells; its path is the first ~100 pool txs then
            the +5..+300 s marks, so a stop past the first 100 txs trips on a mark (counted).

Run in /root/ls/gradfilter (needs crewpm.py and gradfilter.new / gradfilter.py beside it).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import statistics as stx
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crewpm  # noqa: E402

gf = crewpm.gf
HOLDS = (60, 120, 180, 300)
SLS = (0.0, 30.0)
CREDITS_PER_POOL_EST = 150


def ts(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%m-%d %H:%M") if t else "-"


def boot90(xs, n=5000, seed=7):
    if len(xs) < 2:
        return None, None
    rnd = random.Random(seed)
    k = len(xs)
    ms = sorted(sum(rnd.choice(xs) for _ in range(k)) / k for _ in range(n))
    return ms[int(0.05 * n)], ms[int(0.95 * n) - 1]


def summ(lab, pcts, size, fixed, extra=""):
    if not pcts:
        return "  %-28s n   0" % lab
    n = len(pcts)
    lo, hi = boot90(pcts)
    ex = sorted(pcts)[:-1]
    h = n // 2
    hm = lambda q: ("%+6.1f%%" % stx.mean(q)) if q else "   n/a"
    sol = sum(size * p / 100.0 for p in pcts) - fixed * n
    return ("  %-28s n %3d  win %3.0f%%  mean %+6.1f%%  med %+6.1f%%  90%% [%s, %s]  ex-best %s  SOL after fixed %+.3f"
            "  h1 %s h2 %s  worst %+.0f%%%s" % (
                lab, n, 100.0 * sum(p > 0 for p in pcts) / n, stx.mean(pcts), stx.median(pcts),
                "%+.1f" % lo if lo is not None else "-", "%+.1f" % hi if hi is not None else "-",
                ("%+.1f%%" % stx.mean(ex)) if ex else "-", sol, hm(pcts[:h]) if h else "   n/a",
                hm(pcts[h:]) if h else "   n/a", min(pcts), extra))


# -- paper trades ---------------------------------------------------------------------------------------------------
def paper_trades(paths, since, cut):
    decs, papers = {}, {}
    for p in paths:
        for r in gf.read_jsonl(p):
            c = r.get("curve")
            if not c:
                continue
            if r.get("kind") == "garm_crew":
                decs.setdefault(c, r)
            elif r.get("kind") == "garm_crew_paper" and r.get("paper_v") == 2:
                papers.setdefault(c, r)
    out = []
    for c, d in decs.items():
        if (d.get("t") or 0) < since or not d.get("match"):
            continue
        if cut > 0 and (d.get("crew_top10_cut") is None or abs(float(d["crew_top10_cut"]) - cut) > 1e-9):
            continue
        p = papers.get(c)
        if not p or p.get("paper_refused") or p.get("paper_pct") is None:
            continue
        out.append({"curve": c, "pool": d.get("pool") or p.get("pool"), "mint": d.get("mint") or p.get("mint"),
                    "t": d.get("t"), "top10": d.get("top10"), "rts": d.get("rts"), "mig_slot": d.get("slot"),
                    "entry_slot": p.get("entry_slot"), "tokens": p.get("tokens"), "q0": p.get("entry_quote_sol"),
                    "boost": p.get("entry_boost_sol") or 0.0, "paper_pct": float(p["paper_pct"]),
                    "pool_in": p.get("pool_in_sol")})
    out.sort(key=lambda r: r["t"] or 0)
    return out


# -- fetch ----------------------------------------------------------------------------------------------------------
def fetch_path(rpc, pool, mint, entry_slot, secs, t_dec=None):
    """Pool states [bt, slot, quote SOL, base tokens] from just before the entry slot to entry + secs. Filter on
    blockTime (decision time - 10 s; the filter this repo already uses), slots before entry_slot - 4 dropped."""
    states, tok, pages, t0 = [], None, 0, None
    while pages < 400:
        flt = {"status": "succeeded"}
        if t_dec:
            flt["blockTime"] = {"gte": int(t_dec) - 10}
        else:
            flt["slot"] = {"gte": int(entry_slot) - 4}
        opts = {"sortOrder": "asc", "filters": flt}
        if tok:
            opts["paginationToken"] = tok
        res = rpc.gtfa(pool, opts)
        if res is None:
            raise RuntimeError("pool history call failed")
        pages += 1
        data = res.get("data") or []
        done = False
        for tx in data:
            st = gf.pool_state(tx, pool, mint)
            bt, sl = tx.get("blockTime"), tx.get("slot")
            if st and sl is not None and sl >= entry_slot - 4:
                states.append([bt, sl, round(st[0], 9), round(st[1], 6)])
            if t0 is None and sl is not None and sl >= entry_slot and bt:
                t0 = bt
            if t0 is not None and bt and bt > t0 + secs:
                done = True
                break
        tok = res.get("paginationToken")
        if done or not data or not tok:
            break
    return states, pages, t0


def cmd_fetch(a):
    since = dt.datetime.strptime(a.since, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
    tr = paper_trades(a.rows, since, a.top10_cut)
    have = {r.get("pool") for r in gf.read_jsonl(a.paths) if r.get("states")}
    todo = [r for r in tr if r["pool"] and r["mint"] and r["entry_slot"] and r["pool"] not in have]
    print("filled paper trades %d, path saved %d, to fetch %d; estimate ~%d credits (~%d per pool, real cost = 10 per "
          "100 pool txs, busy pools more); cap %d" % (len(tr), len(tr) - len(todo), len(todo),
                                                       len(todo) * CREDITS_PER_POOL_EST, CREDITS_PER_POOL_EST,
                                                       a.max_credits))
    for r in todo:
        print("   %s %s pool %s entry slot %s" % (ts(r["t"]), (r["mint"] or "")[:8], r["pool"][:8], r["entry_slot"]))
    if not a.go:
        print("nothing spent: add --go to fetch")
        return
    os.makedirs(os.path.dirname(os.path.abspath(a.paths)) or ".", exist_ok=True)
    rpc = gf.RPC(a.rps, a.max_credits)
    with open(a.paths, "a") as fh:
        for r in todo:
            c0 = rpc.credits
            try:
                states, pages, t0 = fetch_path(rpc, r["pool"], r["mint"], r["entry_slot"], a.secs, r["t"])
            except gf.CapReached:
                print("credit cap reached; rerun with a higher --max-credits to continue (saved pools are kept)")
                break
            except Exception as e:  # noqa: BLE001
                print("  ERR %s %s" % (r["pool"][:8], str(e)[:120]))
                continue
            fh.write(json.dumps({"pool": r["pool"], "mint": r["mint"], "entry_slot": r["entry_slot"], "t0": t0,
                                 "states": states, "pages": pages}, separators=(",", ":")) + "\n")
            fh.flush()
            print("  %s states %d pages %d credits %d (total %d)" % (r["pool"][:8], len(states), pages,
                                                                       rpc.credits - c0, rpc.credits))
    print("done, %d credits" % rpc.credits)


# -- exits ----------------------------------------------------------------------------------------------------------
def walk(path, S, hold, sl, sl_delay):
    """path [(t s after entry, value SOL)] -> (pct at next-state fill, pct at trigger state, kind, t)."""
    last = None
    for i, (t, v) in enumerate(path):
        if t > hold:
            break
        last = i
        if sl and t >= sl_delay and v <= S * (1 - sl / 100.0):
            nv = path[i + 1][1] if i + 1 < len(path) else v
            return (nv - S) / S * 100, (v - S) / S * 100, "sl", t
    if last is None:
        return None
    v = path[last][1]
    return (v - S) / S * 100, (v - S) / S * 100, "hold", path[last][0]


def paper_path(r, rec, a):
    """Bag value path from the saved pool states, same pricing as the paper (tokens bought at entry, sold into
    vault quote + boost at the pool fee). Returns (path, entry state check dict) or (None, why)."""
    st = rec.get("states") or []
    es = r["entry_slot"]
    pre = [s for s in st if s[1] is not None and s[1] <= es]
    post = [s for s in st if s[1] is not None and s[1] > es]
    if not post:
        return None, "no pool state after the entry slot"
    t0 = rec.get("t0") or post[0][0]
    tok = (r["tokens"] or 0) / 10 ** a.decimals
    if tok <= 0:
        return None, "no tokens"
    f = a.fee_bps / 1e4
    vq = r["boost"] or 0.0
    val = lambda q, b: (q + vq) * tok * (1 - f) / (b + tok * (1 - f))
    path = [(0.0, val(pre[-1][2], pre[-1][3]))] if pre else []
    path += [(s[0] - t0, val(s[2], s[3])) for s in post if s[3] > 0]
    chk = {"q_chain": pre[-1][2] if pre else None, "q_paper": r["q0"]}
    return path, chk


def cells(a):
    return [(h, s) for s in SLS for h in HOLDS]


def lab(h, s):
    return "hold %3d s, %s" % (h, ("SL %g%% from +%gs" % (s, SL_DELAY[0])) if s else "no SL")


SL_DELAY = [2.0]


def cmd_report(a):
    SL_DELAY[0] = a.sl_delay
    since = dt.datetime.strptime(a.since, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
    tr = paper_trades(a.rows, since, a.top10_cut)
    saved = {r["pool"]: r for r in gf.read_jsonl(a.paths) if r.get("states")}
    print("== BUNDLE TESTER exit replay: filled paper trades (paper_v 2) since %s UTC, top10 cut %s: %d; path saved %d"
          % (a.since, a.top10_cut or "any", len(tr), sum(1 for r in tr if r["pool"] in saved)))
    print("   %g SOL, pool fee %g bps, fixed %.4f SOL/trade in 'SOL after fixed'; SL armed from +%gs, fills at the next "
          "pool state after the trip ('at trip' = fill at the tripping state)." % (a.size, a.fee_bps, a.fixed,
                                                                                  a.sl_delay))
    rows, miss = [], []
    for r in tr:
        rec = saved.get(r["pool"])
        if not rec:
            miss.append((r, "path not fetched"))
            continue
        path, chk = paper_path(r, rec, a)
        if path is None:
            miss.append((r, chk))
            continue
        res = {(h, s): walk(path, a.size, h, s, a.sl_delay) for h, s in cells(a)}
        if any(v is None for v in res.values()):
            miss.append((r, "path too short"))
            continue
        cover = path[-1][0]
        rows.append(dict(r, res=res, chk=chk, cover=cover))
    for r, why in miss:
        print("   left out %s %s: %s" % (ts(r["t"]), (r["mint"] or "")[:8], why))

    # check A = 300 s plain hold vs the booked paper %
    print("\n== CHECK: replayed 300 s plain hold vs the booked paper_pct (paper read once at entry + ~300 s)")
    dif = [r["res"][(300, 0.0)][0] - r["paper_pct"] for r in rows]
    if dif:
        big = [r for r, d in zip(rows, dif) if abs(d) > a.check_tol]
        print("   n %d  mean diff %+.2f pts  median %+.2f  max |diff| %.1f  over %.0f pts: %d  (paper sum %+.1f%% vs "
              "replay %+.1f%%)" % (len(dif), stx.mean(dif), stx.median(dif), max(abs(x) for x in dif), a.check_tol,
                                   len(big), sum(r["paper_pct"] for r in rows),
                                   sum(r["res"][(300, 0.0)][0] for r in rows)))
        qd = [r["chk"]["q_chain"] - r["chk"]["q_paper"] for r in rows
              if r["chk"].get("q_chain") is not None and r["chk"].get("q_paper") is not None]
        if qd:
            print("   entry vault SOL chain - paper: median %+.3f, max |.| %.3f (entry state match)" % (
                stx.median(qd), max(abs(x) for x in qd)))
        short = [r for r in rows if r["cover"] < 300]
        if short:
            print("   path ends before +300 s on %d pools (pool went quiet: last state carried)" % len(short))
        if big:
            print("   MISMATCH rows: " + ", ".join("%s paper %+.1f replay %+.1f" % (
                (r["mint"] or "")[:8], r["paper_pct"], r["res"][(300, 0.0)][0]) for r in big))

    for name, sel in (("all filled", rows),
                      ("top10 < 0.30", [r for r in rows if r.get("top10") is not None and r["top10"] < 0.30])):
        print("\n== %s (n %d), per exit:" % (name.upper(), len(sel)))
        print(summ("booked paper (A as logged)", [r["paper_pct"] for r in sel], a.size, a.fixed))
        for h, s in cells(a):
            p = [r["res"][(h, s)][0] for r in sel]
            extra = ""
            if s:
                k = [r["res"][(h, s)] for r in sel]
                trips = [x for x in k if x[2] == "sl"]
                extra = "  [stops %d; mean if stops fill at the trip state %+.1f%%]" % (len(trips), stx.mean([x[1] for x in k])) if k else ""
            tag = {(300, 0.0): "A ", (120, 0.0): "B ", (300, 30.0): "C ", (120, 30.0): "D "}.get((h, s), "  ")
            print(summ(tag + lab(h, s), p, a.size, a.fixed, extra))

    print("\n== EVERY TRADE (%): paper booked | A 300 | B 120 | C 300+SL30 | D 120+SL30 (stop: t s, at-trip %) | "
          "60 | 180 | top10")
    for r in rows:
        R = r["res"]
        st = R[(300, 30.0)]
        stop = "stop %3.0fs at-trip %+5.0f" % (st[3], st[1]) if st[2] == "sl" else "no stop" + " " * 15
        print("   %s %-8s %+7.1f | %+7.1f | %+7.1f | %+7.1f | %+7.1f  (%s) | %+7.1f | %+7.1f | %s" % (
            ts(r["t"]), (r["mint"] or "")[:8], r["paper_pct"], R[(300, 0.0)][0], R[(120, 0.0)][0], st[0],
            R[(120, 30.0)][0], stop, R[(60, 0.0)][0], R[(180, 0.0)][0],
            "%.2f" % r["top10"] if r.get("top10") is not None else "n/a"))
    bad = [r for r in rows if r["res"][(300, 0.0)][0] < -60]
    if bad:
        print("\n   worse than -60%% at 300 s: %d; under D: %s" % (
            len(bad), ", ".join("%s %+.0f" % ((r["mint"] or "")[:8], r["res"][(120, 30.0)][0]) for r in bad)))

    if a.dir:
        backtest(a)


def backtest(a):
    raw = [p for p in gf.latest_rows(gf.read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("\nbacktest: no pools in %s" % a.dir)
        return
    crew_pfx = [c.strip() for c in a.crew.split(",") if c.strip()]
    crew_sizes = [float(x) for x in a.crew_sizes.split(",") if x.strip()]
    base = []
    for p in raw:
        b = gf.bund_info(p, crew_pfx, crew_sizes)
        if not b or not b["bundled"] or b["rts_pre"] is None or b["rts_pre"] > a.rts:
            continue
        big = max((e[3] for e in p.get("early") or [] if e[1] == p.get("mig_slot") and e[3] and e[3] > 0),
                  default=0.0)
        if big >= a.big_sol or not (p.get("marks") or {}).get("300"):
            continue
        pp = gf.post_mig_path(p, a.size, a.fee_bps, 1)
        if not pp:
            continue
        path, _src, t0 = pp
        early = [e for e in p.get("early") or [] if e[4] and e[5]]
        early_end = (early[-1][0] - t0) if early else 0
        base.append((p, b, path, early_end))
    print("\n== BACKTEST bundled set (gradfilter %s/pools.jsonl): bundled, rts<=%.2f, no buy >= %g SOL in the migration "
          "slot, lag 1, %g SOL, fee %g bps; SL from +%gs, next-read fill; path = first ~100 pool txs then marks "
          "(+5,10,15,20,30,45,60,90,120,180,240,300 s), so later stops trip on a coarse mark. Halves = time order."
          % (a.dir, a.rts, a.big_sol, a.size, a.fee_bps, a.sl_delay))
    for g in (0.5, 0.35, 0.30):
        sel = [x for x in base if x[1]["top10_pre"] is None or x[1]["top10_pre"] < g]
        print("  top10 < %g (n %d):" % (g, len(sel)))
        for h, s in cells(a):
            pcts, trips, on_mark = [], 0, 0
            for p, b, path, ee in sel:
                w = walk(path, a.size, h, s, a.sl_delay)
                if w is None:
                    continue
                pcts.append(w[0] - a.fixed / a.size * 100)
                if w[2] == "sl":
                    trips += 1
                    on_mark += w[3] > ee
            tag = {(300, 0.0): "A ", (120, 0.0): "B ", (300, 30.0): "C ", (120, 30.0): "D "}.get((h, s), "  ")
            extra = "  [stops %d, %d on a mark]" % (trips, on_mark) if s else ""
            # fixed already in pcts here: pass fixed 0 to summ
            print(summ(tag + lab(h, s), pcts, a.size, 0.0, extra))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("fetch", "report"))
    ap.add_argument("--rows", action="append", default=None)
    ap.add_argument("--since", default="2026-12-22T13:23")
    ap.add_argument("--top10-cut", type=float, default=0.35, help="decision's crew_top10_cut (0 = any)")
    ap.add_argument("--paths", default="crewexit/paths.jsonl")
    ap.add_argument("--secs", type=int, default=330, help="fetch: pool states to entry + this many s")
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--max-credits", type=int, default=6000)
    ap.add_argument("--rps", type=float, default=6.0)
    ap.add_argument("--size", type=float, default=0.5)
    ap.add_argument("--fee-bps", type=float, default=125.0)
    ap.add_argument("--decimals", type=int, default=6)
    ap.add_argument("--fixed", type=float, default=0.004)
    ap.add_argument("--sl-delay", type=float, default=2.0)
    ap.add_argument("--check-tol", type=float, default=3.0)
    ap.add_argument("--dir", default="", help="report: gradfilter data dir for the backtest set (e.g. d)")
    ap.add_argument("--rts", type=float, default=0.35)
    ap.add_argument("--big-sol", type=float, default=5.0)
    ap.add_argument("--crew", default="81miJpcp,AoYJAEAr,DnbG8GxY")
    ap.add_argument("--crew-sizes", default="2.986,3.484,3.583,4.777")
    a = ap.parse_args(argv)
    a.rows = a.rows or ["/root/ls/prev2/grad-ride.jsonl"]
    (cmd_fetch if a.cmd == "fetch" else cmd_report)(a)


if __name__ == "__main__":
    main()
