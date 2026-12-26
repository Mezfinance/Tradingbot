#!/usr/bin/env python3
"""Capped coins split by the top 10 / top 1 holder figures alone (12-26, Jerome: 'let's see how the top10 and top 1
holder filter goes with capped coins'). Read-only, box, never trades.

Which coins: every curve whose ride trigger was skipped because its history is capped (row kind garm, mode ride,
rts_state 'capped') since --since (default: the first row that carries holder-check fields = the grad_arm 640b213a
install). One row per curve (the first capped skip: a capped skip is final, the curve never re-gates).

Holder figures: hold_top10 / hold_top1 on that skip row (the check grad_arm 640b213a + grad_rts de3c99af run in the
background, top 20 token accounts grouped by owner, curve left out). If the check was not ready at the trigger, the
newest garm_holders row of the curve BEFORE the trigger, else the first one after it (marked 'after', a later read).
RTS is ignored. --also 0.15,0.20 adds top10-alone splits (no top1). Split: PASS = top10 < --top10 (0.30) AND top1 <= --top1 (0.10), same as the live gate; else SKIP.

Price: what the ride would have made if it had bought, priced on chain exactly like gradlanded.py (imported from beside
this file): bag = the tokens the last S SOL of a standard curve buys, S = rem_sol at our WS push (the live buy takes the
remainder, up to the cap); pool = vault + boost, pool fee --fee-bps; times = pool blockTime from the migration tx. Live
exit: hold --hold 900 s, SL --sl 25 % only from --sl-delay 2 s, trail --trail 25 % once above cost, fill AT the
tripping read, minus --fixed SOL. Pool txs are paged only until the exit trips (or +hold), so a quick stop costs a page
or two. No prices are recorded for coins we skip (gradmarks / hold-after only cover our own trades), so this needs
reads.

Left out of the totals (listed apart): no migration found; migration in or before our push slot (the curve was already
done when we saw it, gap <= 0); remainder under --min-sol (dust, live skips it); remainder above --cap. NOT modelled:
the race (38nrHYJx and other bots completing first = no bag, fee only) and the one-trade-at-a-time lock (a pass while a
ride trade was open would have been a 'busy' skip; busy column shows whether one was open).

Credits: ~1 pool-first-txs call + 1 boost read + 1..N pool pages (10 credits per 100 txs) per coin. The first run
prints the estimate and stops; --go spends. Paced at --rps (default 1/s) so the live sniper keeps the free plan's 10/s.
Checkpoint gradcapped-cache.jsonl beside the log: a rerun only reads new coins (--refresh re-reads).
RPC from env (use the same backup-key subshell as the sniper).

usage: gradcapped.py [grad-ride.jsonl] [--since ISO|epoch] [--top10 0.30] [--top1 0.10] [--hold 900] [--sl 25]
                     [--sl-delay 2] [--trail 25] [--fixed 0.004] [--fee-bps 125] [--cap 4.0] [--min-sol 0.05]
                     [--max-pages 40] [--rps 1] [--also 0.15,0.20] [--go] [--refresh]
"""
import calendar
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gradlanded as gl  # noqa: E402

_rpc0 = gl.rpc
_last = [0.0]
RPS = [1.0]


def _paced_rpc(method, params, credits=10):
    gap = 1.0 / max(RPS[0], 0.05)
    w = _last[0] + gap - time.time()
    if w > 0:
        time.sleep(w)
    _last[0] = time.time()
    return _rpc0(method, params, credits)


gl.rpc = _paced_rpc


def parse_since(s):
    try:
        return float(s)
    except ValueError:
        return calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))


def walk(pool, mint, mig, S, a):
    """Page the pool from the migration and run the exit as reads arrive; stop once it trips or passes +hold."""
    tok = gl.curve_tokens(S, a["fee_bps"])
    if not tok:
        return {"why": "S too large for the curve maths"}
    boost = gl.boost_of(pool)
    if boost is None or boost < 0 or boost > 60:
        boost = max(0.0, gl.REAL_END - mig["seed_sol"])
    fee = a["fee_bps"] / 1e4
    hold, sl, sld, trail, fixed = a["hold"], a["sl"], a["sl_delay"], a["trail"], a["fixed"]
    peak, low, top, last, n, pages, tkn = None, None, None, None, 0, 0, None
    done = None

    def step(t, q, b):
        nonlocal peak, low, top, last, n, done
        v = min(q, (1 - fee) * (q + boost) * tok / (b + tok))
        n += 1
        if t > hold:
            done = (last - S - fixed, "hold") if last is not None else (v - S - fixed, "hold")
            return
        last = v
        low = v if low is None else min(low, v)
        top = v if top is None else max(top, v)
        if sl and t >= sld and v <= S * (1 - sl / 100.0):
            done = (v - S - fixed, "sl")
        elif trail and peak is not None and peak > S and v <= peak * (1 - trail / 100.0):
            done = (v - S - fixed, "trail")
        peak = v if peak is None else max(peak, v)

    step(0, mig["seed_sol"], mig["seed_tok"])
    t_end = None
    while done is None and pages < a["max_pages"]:
        o = {"sortOrder": "asc", "filters": {"blockTime": {"gte": int(mig["mig_bt"])}, "status": "succeeded"}}
        if tkn:
            o["paginationToken"] = tkn
        res = gl.gtfa(pool, o)
        pages += 1
        data = res.get("data") or []
        for tx in data:
            st = gl.pool_state(tx, pool, mint)
            if not st or tx.get("slot") == mig["mig_slot"] and tx.get("blockTime") == mig["mig_bt"] and n == 1 \
                    and abs(st[0] - mig["seed_sol"]) < 1e-9:
                continue
            t_end = (tx.get("blockTime") or 0) - mig["mig_bt"]
            step(t_end, st[0], st[1])
            if done:
                break
        tkn = res.get("paginationToken")
        if not tkn or not data:
            break
    out = {"reads": n, "pages": pages, "boost": boost, "open_pct": None,
           "peak_pct": (top / S - 1) * 100 if top else None, "low_pct": (low / S - 1) * 100 if low else None}
    if done is None:
        if pages >= a["max_pages"]:
            out["why"] = "hit --max-pages %d before the exit (last read +%ss)" % (a["max_pages"], t_end)
            out["partial_net"] = (last - S - fixed) if last is not None else None
            return out
        done = (last - S - fixed, "end of txs +%ss" % t_end) if last is not None else (None, None)
    out["net"], out["exit"], out["t_exit"] = done[0], done[1], t_end
    return out


def main(argv):
    path = next((x for x in argv if not x.startswith("--") and x.endswith(".jsonl")), "grad-ride.jsonl")

    def opt(k, d):
        return type(d)(argv[argv.index(k) + 1]) if k in argv else d
    a = {"top10": opt("--top10", 0.30), "top1": opt("--top1", 0.10), "hold": opt("--hold", 900.0),
         "sl": opt("--sl", 25.0), "sl_delay": opt("--sl-delay", 2.0), "trail": opt("--trail", 25.0),
         "fixed": opt("--fixed", 0.004), "fee_bps": opt("--fee-bps", 125.0), "cap": opt("--cap", 4.0),
         "min_sol": opt("--min-sol", 0.05), "max_pages": opt("--max-pages", 40)}
    RPS[0] = opt("--rps", 1.0)
    since = parse_since(argv[argv.index("--since") + 1]) if "--since" in argv else None
    go, refresh = "--go" in argv, "--refresh" in argv

    capped, holders, pools, trades = {}, {}, {}, []
    first_hold_t, n_capped_old = None, 0
    for line in open(path, errors="replace"):
        if '"garm' not in line:
            continue
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        k, t = r.get("kind"), r.get("t") or 0
        if k == "garm_holders" and r.get("curve"):
            holders.setdefault(r["curve"], []).append(r)
            first_hold_t = first_hold_t or t
        elif k in ("garm_shred_mig", "garm_ride", "garm_ride_after") and r.get("curve") and r.get("pool"):
            pools.setdefault(r["curve"], (r["pool"], r.get("mint")))
        elif k == "garm_trade" and r.get("ride") and r.get("tokens"):
            trades.append(r)
        elif k == "garm" and r.get("mode") == "ride" and r.get("rts_state") == "capped" and r.get("skip"):
            has = "hold_state" in r
            if has:
                first_hold_t = min(first_hold_t or t, t)
            elif since is None:
                n_capped_old += 1
                continue
            if since is not None and t < since:
                continue
            capped.setdefault(r["curve"], r)
    print("== gradcapped: capped ride skips split by top10 < %.2f and top1 <= %.2f alone (RTS ignored)" % (
        a["top10"], a["top1"]))
    if first_hold_t is None:
        print("   NO holder-check rows in %s: the running grad_arm does not log holder figures. Install grad_arm "
              "640b213a + grad_rts de3c99af with GRAD_HOLDERS=log, then rerun after some capped coins." % path)
        if n_capped_old:
            print("   (%d capped skips from the older version have no holder figures and can't be split)" % n_capped_old)
        return 0
    print("   holder rows from %s UTC; %d capped curves%s; exit: hold %gs, SL %g%% from +%gs, trail %g%%, fixed %.4f "
          "SOL" % (time.strftime("%m-%d %H:%M", time.gmtime(first_hold_t)), len(capped),
                   (" (%d older capped skips without holder figures left out)" % n_capped_old) if n_capped_old else "",
                   a["hold"], a["sl"], a["sl_delay"], a["trail"], a["fixed"]))

    cache_path = os.path.join(os.path.dirname(os.path.abspath(path)), "gradcapped-cache.jsonl")
    cache = {}
    if os.path.exists(cache_path) and not refresh:
        for line in open(cache_path):
            try:
                x = json.loads(line)
                if x.get("net") is not None or x.get("final"):
                    cache[x["curve"]] = x
            except Exception:  # noqa: BLE001
                continue
    rows = []
    for curve, r in sorted(capped.items(), key=lambda kv: kv[1].get("t") or 0):
        t = r.get("t") or 0
        h10, h1, src = r.get("hold_top10"), r.get("hold_top1"), "row"
        if h10 is None:
            hs = holders.get(curve) or []
            before = [x for x in hs if (x.get("t") or 0) <= t]
            after = [x for x in hs if (x.get("t") or 0) > t]
            pick, src = (before[-1], "before") if before else ((after[0], "after") if after else (None, "none"))
            if pick:
                h10, h1 = pick.get("top10"), pick.get("top1")
        S = float(r.get("rem_sol") or 0)
        cls = None if h10 is None else ("PASS" if h10 < a["top10"] and h1 <= a["top1"] else "SKIP")
        busy = any((tr.get("t") or 0) - 960 <= t <= (tr.get("t") or 0) for tr in trades)
        rows.append({"curve": curve, "r": r, "t": t, "S": S, "h10": h10, "h1": h1, "src": src, "cls": cls,
                     "busy": busy, "p": cache.get(curve)})
    todo = [x for x in rows if x["p"] is None and x["cls"] and a["min_sol"] <= x["S"] <= a["cap"]]
    est = len(todo) * (10 + 1 + 10 * 4)
    worst = len(todo) * (10 + 1 + 10 * a["max_pages"])
    print("   to read: %d coins (cached %d); credits est ~%d (4 pages each), worst ~%d (%d pages each), paced %.1f/s" % (
        len(todo), sum(1 for x in rows if x["p"]), est, worst, a["max_pages"], RPS[0]))
    if todo and not go:
        print("   nothing spent: rerun with --go to read them")
    if go:
        for x in todo:
            curve, r = x["curve"], x["r"]
            pool, mint = pools.get(curve, (None, r.get("mint")))
            mint = mint or r.get("mint") or (holders.get(curve) or [{}])[0].get("mint")
            if not pool and mint:
                pool = gl.derive_pool(mint)
            p = {"curve": curve, "final": True}
            if not (pool and mint):
                p["why"] = "no pool / mint (no box row, no solders)"
            else:
                mig, why = gl.migration_from_pool(pool, mint)
                if not mig:
                    p["why"] = why
                else:
                    p.update({k: mig[k] for k in ("pool", "mint", "mig_bt", "mig_slot", "seed_sol")})
                    if r.get("slot") and mig.get("mig_slot") and mig["mig_slot"] <= r["slot"]:
                        p["why"] = "migrated in/before our push slot (gap %d)" % (mig["mig_slot"] - r["slot"])
                    else:
                        p.update(walk(pool, mint, mig, x["S"], a))
                        if p.get("net") is None and "max-pages" in (p.get("why") or ""):
                            p["final"] = False
            x["p"] = p
            cache[curve] = p
            tmp = cache_path + ".tmp"
            with open(tmp, "w") as fh:
                for v in cache.values():
                    fh.write(json.dumps(v) + "\n")
            os.replace(tmp, cache_path)
            print("   read %s %s: %s" % (curve[:8], x["cls"], ("net %.4f %s" % (p["net"], p["exit"]))
                                       if p.get("net") is not None else p.get("why")), flush=True)

    print("\n   time UTC        curve    rem SOL  top10  top1  hold src  class busy  gap  peak%  low%  exit        "
          "net SOL   net%")
    out = {"PASS": [], "SKIP": []}
    apart = []
    for x in rows:
        r, p, S = x["r"], x["p"] or {}, x["S"]
        f = lambda v, w=6, d=1: ("%*.*f" % (w, d, v)) if v is not None else " " * (w - 1) + "-"  # noqa: E731
        gap = (p["mig_slot"] - r["slot"]) if p.get("mig_slot") and r.get("slot") else None
        head = "   %s %-8s %7.3f %s %s %-6s %-5s %-4s %4s" % (
            time.strftime("%m-%d %H:%M:%S", time.gmtime(x["t"])), x["curve"][:8], S, f(x["h10"], 6, 3),
            f(x["h1"], 5, 3), x["src"], x["cls"] or "-", "yes" if x["busy"] else "", gap if gap is not None else "-")
        why = None
        if x["cls"] is None:
            why = "no holder figures (check never ran / errored)"
        elif S < a["min_sol"]:
            why = "dust remainder"
        elif S > a["cap"]:
            why = "remainder above cap"
        elif p.get("net") is None:
            why = p.get("why") or ("not read (run with --go)" if not p else "no price path")
        if why:
            apart.append(x)
            print(head + "  out: " + why)
            continue
        out[x["cls"]].append((p["net"], S, x))
        print(head + " %s %s  %-10s %8.4f %6.1f" % (f(p.get("peak_pct")), f(p.get("low_pct")), p["exit"][:10],
                                                   p["net"], p["net"] / S * 100))
    print()
    for cls in ("PASS", "SKIP"):
        v = out[cls]
        if not v:
            print("   %s: 0 coins" % cls)
            continue
        nets, pct = [n for n, _, _ in v], [n / s * 100 for n, s, _ in v]
        nb = [n for n, _, x in v if not x["busy"]]
        print("   %s: %d coins  SUM %+.4f SOL  mean %+.1f%%  median %+.1f%%  wins %d/%d  (no trade open at the time: "
              "%d, %+.4f SOL)" % (cls, len(v), sum(nets), statistics.mean(pct), statistics.median(pct),
                                  sum(1 for n in nets if n > 0), len(v), len(nb), sum(nb)))
    priced = out["PASS"] + out["SKIP"]
    for cut in [float(c) for c in opt("--also", "0.15,0.20").split(",") if c]:
        for lab, sel in (("top10 < %.2f alone" % cut, lambda h: h < cut), ("top10 >= %.2f" % cut, lambda h: h >= cut)):
            v = [(n, s_) for n, s_, x in priced if sel(x["h10"])]
            if not v:
                print("   %-20s 0 coins" % lab)
                continue
            pct = [n / s_ * 100 for n, s_ in v]
            print("   %-20s %d coins  SUM %+.4f SOL  mean %+.1f%%  median %+.1f%%  wins %d/%d" % (
                lab, len(v), sum(n for n, _ in v), statistics.mean(pct), statistics.median(pct),
                sum(1 for n, _ in v if n > 0), len(v)))
    print("   left out of the totals: %d (listed above with 'out:')" % len(apart))
    print("   not modelled: the race to complete (rival first = no bag, fee only), trades by the live sizing headroom")
    print("credits ~%d this run (cache %s)" % (gl.CREDITS[0], cache_path))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
