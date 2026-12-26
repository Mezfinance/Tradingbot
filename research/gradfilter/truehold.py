#!/usr/bin/env python3
"""12-26 Jerome: 'redo the backtest with the correct top holder counts and see if it changes the backtest results'.

The saved backtest (gradfilter pools.jsonl) counts holders from curve trades with ONE trader per tx, the same as the
live sniper did, so it has two gaps:
  gap 1  multi-buyer txs (launch bundles): every buyer but the biggest is lost.
  gap 2  wallet-to-wallet token transfers: never in the curve's own history.
The live fix reads real token balances by owner (curve account left out). This redoes the backtest gates the same
way, only for the coins that matter: the ride candidates at the live cap (reachable end-of-slot entry, no >= 5 SOL
buy in the migration slot, full-history rts <= --rts, the 120 s mark present), whatever their old top10 / top1 were,
because a corrected count can move a coin either way. RTS stays the old full-history count (live keeps it).

    plan    FREE. Candidate set, old top10 / top1, gap-1 coverage from the saved rows, and a credit ESTIMATE per coin
            from the saved fetch (curve pages) plus the verify reads. Spends nothing.
    fetch   PAID, nothing without --go. Per candidate: the MINT's whole history up to the entry slot
            (getTransactionsForAddress on the mint, full txs, newest first, checkpointed per page), which holds every
            curve trade with every buyer's token balance (fixes gap 1) and every transfer that lists the mint
            (transferChecked, ATA creations: most of gap 2). Then a verify read per token account at risk (the top
            --verify-top holders + every account last seen in a tx that was not a curve trade, <= --verify-max): its
            newest tx at or before the entry slot; a different balance there = a plain transfer the mint history
            missed, and the other accounts in that tx are added and verified too. -> DIR/<pool>.json, resumes.
            Key: HELIUS_API_KEY / HELIUS_MAIN_KEY from env (`. ~/.shredenv`), or --key-env NAME for another env var.
    report  FREE once fetched. Per coin old vs new top10 / top1 (+ tokens unaccounted, verify changes); results with
            the OLD gates vs the NEW gates at top10 / top1 limits around 0.30 / 0.10, both halves, without the best
            coin, at hold 120 / SL 30 from +2 s and at the live exit hold 900 / SL 25 from +2 s / trail 25 (pool path
            after the first ~100 pool txs is the 420 / 600 / 900 s marks only).

Run in /root/ls/gradfilter (needs gradfilter.new or gradfilter.py beside it; saved rows in --src d).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as stx
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _load_gf():
    """Prefer gradfilter.new (the box keeps the newest copy under that name), else gradfilter.py."""
    import importlib.machinery
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("gradfilter.new", "gradfilter.py"):
        path = os.path.join(here, name)
        if not os.path.exists(path):
            continue
        ld = importlib.machinery.SourceFileLoader("gradfilter", path)
        sp = importlib.util.spec_from_loader("gradfilter", ld)
        mod = importlib.util.module_from_spec(sp)
        sys.modules["gradfilter"] = mod
        ld.exec_module(mod)
        if all(hasattr(mod, fn) for fn in ("window_rows", "_exit_walk", "ride_path", "cover_at")):
            mod.LOADED_FROM = path
            return mod
    raise SystemExit("gradfilter beside truehold.py lacks window_rows / cover_at: copy the repo's gradfilter.py as "
                     "gradfilter.new")


gf = _load_gf()
SUPPLY = gf.SUPPLY
EXITS = (("hold120 SL30", 120, 30.0, 2.0, 0.0), ("hold900 SL25 trail25", 900, 25.0, 2.0, 25.0))


def ns(a, hold=120, sl=30.0):
    return types.SimpleNamespace(same_slot=False, fee_bps=125.0, hold=hold, sl=sl, fixed=a.fixed, size=1.0,
                                 big_sol=5.0)


def entry_index(p, cap):
    """Index of the trade the live WS push sees (end of the slot that first left <= cap); None if never reachable."""
    tr = p["trades"]
    i = next((k for k, r in enumerate(tr) if gf.REAL_END - gf.real_sol_from_ata(r[5]) <= cap), None)
    if i is None:
        return None
    s = tr[i][1]
    while i + 1 < len(tr) and tr[i + 1][1] == s:
        i += 1
    return i


def candidates(a):
    raw = [p for p in gf.latest_rows(gf.read_jsonl(os.path.join(a.src, "pools.jsonl"))).values()
           if p.get("trades") and p.get("reached_start")]
    raw.sort(key=lambda p: p["mig_bt"])
    out = []
    for p in raw:
        if not (p.get("marks") or {}).get("120"):
            continue
        w = gf.window_rows(p, a.cap, ns(a))
        if w is None or w[1][1]["big_c"] >= 5.0:
            continue
        f = w[0]
        r = f.get("round_trip_share")
        if r is None or r > a.rts:
            continue
        i = entry_index(p, a.cap)
        if i is None:
            continue
        cv = gf.cover_at(p, a.cap) or {}
        out.append({"p": p, "f": f, "S": w[1][0], "entry_slot": p["trades"][i][1], "entry_bt": p["trades"][i][0],
                    "curve_ata": p["trades"][i][5], "cov": cv.get("cov"), "n_pre": i + 1})
    return out


def est_credits(c, a):
    p = c["p"]
    pages = max(int(p.get("curve_pages") or 1), int(c["n_pre"] / 100) + 1)
    return int(pages * 10 * (1 + a.xfer_extra)) + 10 * a.verify_top + 10 * a.verify_guess


# -- plan ------------------------------------------------------------------------------------------------------------
def cmd_plan(a):
    cs = candidates(a)
    print("TRUE HOLDERS: plan (free). gradfilter = %s. Candidates at cap %.1f: reachable end-of-slot entry, no >= 5 SOL "
          "migration-slot buy, full-history rts <= %.2f, 120 s mark present; old top10 / top1 NOT used." % (
              gf.LOADED_FROM, a.cap, a.rts))
    if not cs:
        print("  no candidates")
        return
    n900 = sum(1 for c in cs if (c["p"].get("marks") or {}).get("900"))
    t10 = sorted(c["f"].get("top10") or 0 for c in cs)
    t1 = sorted(c["f"].get("top1") or 0 for c in cs)
    q = lambda v, x: v[min(len(v) - 1, int(x * len(v)))]
    print("  candidates %d (with the 900 s mark %d), %s .. %s UTC" % (
        len(cs), n900, time.strftime("%m-%d", time.gmtime(cs[0]["p"]["mig_bt"])),
        time.strftime("%m-%d", time.gmtime(cs[-1]["p"]["mig_bt"]))))
    print("  OLD top10 p10 %.3f med %.3f p90 %.3f; passing < %.2f: %d.  OLD top1 med %.3f p90 %.3f; passing <= %.2f: %d"
          % (q(t10, .1), q(t10, .5), q(t10, .9), a.max_top10, sum(1 for x in t10 if x < a.max_top10), q(t1, .5),
             q(t1, .9), a.max_top1, sum(1 for x in t1 if x <= a.max_top1)))
    cov = sorted(c["cov"] for c in cs if c["cov"] is not None)
    if cov:
        print("  GAP 1 in the saved rows (tokens credited / tokens sold at the buy): med %.3f p10 %.3f; coins < 0.95 "
              "%d, < 0.9 %d of %d. Gap 2 (transfers) is invisible in saved data." % (
                  q(cov, .5), q(cov, .1), sum(1 for x in cov if x < 0.95), sum(1 for x in cov if x < 0.9), len(cov)))
    est = [est_credits(c, a) for c in cs]
    big = sorted(zip(est, cs), key=lambda x: -x[0])[:8]
    print("  CREDIT ESTIMATE (gradfilter counter: 10 per history call; mint history ~ curve pages x (1 + %.0f%% "
          "transfer txs) + %d top-holder verify reads + ~%d at-risk account reads): total ~%d, per coin med %d max %d."
          % (a.xfer_extra * 100, a.verify_top, a.verify_guess, sum(est), int(stx.median(est)), max(est)))
    print("  busiest coins: " + ", ".join("%s %d tx ~%d cr" % (c["p"]["mint"][:8], c["n_pre"], e) for e, c in big))
    print("  The probe (fetch --probe 5 --go) measures the real cost per coin, the transfer share and how often a "
          "verify read finds a balance the mint history missed; rerun plan with --xfer-extra / --verify-guess from it.")


# -- fetch -----------------------------------------------------------------------------------------------------------
def tx_accounts(tx, mint):
    """{token account: (owner, pre, post)} for this mint's accounts in one tx."""
    meta = tx.get("meta") or {}
    keys = gf.keys_of(tx)
    out = {}
    for side, j in (("preTokenBalances", 1), ("postTokenBalances", 2)):
        for b in meta.get(side) or []:
            if b.get("mint") != mint:
                continue
            idx = b.get("accountIndex")
            acc = keys[idx] if isinstance(idx, int) and idx < len(keys) else None
            if not acc:
                continue
            cur = out.get(acc) or [b.get("owner"), 0.0, 0.0]
            cur[j] = gf.tok_amount(b)
            if b.get("owner"):
                cur[0] = b.get("owner")
            out[acc] = cur
    return out


def absorb(st, tx, mint, curve):
    """Desc-order walk: the first time an account is seen its post balance is the latest at or before the entry.
    A later-seen (= earlier) tx whose post differs from the pre we noted = a tx we never saw (missed transfer)."""
    if tx.get("slot") is None or tx["slot"] > st["entry_slot"]:
        return
    if (tx.get("meta") or {}).get("err") is not None:
        return
    accs = tx_accounts(tx, mint)
    trade = any(o == curve and abs(post - pre) > 1e-6 for o, pre, post in accs.values())
    st["n_tx"] += 1
    st["n_trade_tx"] += int(trade)
    for acc, (owner, pre, post) in accs.items():
        rec = st["acc"].get(acc)
        if rec is None:
            st["acc"][acc] = {"o": owner, "b": post, "s": tx["slot"], "tr": int(trade), "np": pre}
        else:
            if abs(rec["np"] - post) > 1e-3:
                st["gaps"] += 1
                rec["gap"] = 1
            rec["np"] = pre


def holders(accs, curve):
    own = {}
    for r in accs.values():
        if r["o"] == curve or r["o"] is None:
            continue
        own[r["o"]] = own.get(r["o"], 0.0) + r["b"]
    return sorted(((o, v) for o, v in own.items() if v > 1.0), key=lambda x: -x[1])


def verify(rpc, st, mint, curve, a):
    """Newest tx at or before the entry on each at-risk token account; fix its balance, add the tx's other accounts."""
    done = set(st.get("verified") or [])
    changed = st.get("verify_changed", 0)
    rounds = 0
    while rounds < 4:
        rounds += 1
        own = holders(st["acc"], curve)
        top = {o for o, _ in own[:a.verify_top]}
        risk = [acc for acc, r in st["acc"].items() if r["o"] != curve and acc not in done and
                (r["o"] in top or not r.get("tr") or r.get("gap"))]
        risk.sort(key=lambda acc: -st["acc"][acc]["b"])
        risk = [acc for acc in risk if st["acc"][acc]["o"] in top or len(done) < a.verify_max]
        if not risk:
            break
        for acc in risk:
            res = rpc.gtfa(acc, {"sortOrder": "desc", "limit": 5,
                                 "filters": {"blockTime": {"lte": int(st["entry_bt"]) + 1}, "status": "succeeded"}})
            done.add(acc)
            for tx in (res or {}).get("data") or []:
                if tx.get("slot") is None or tx["slot"] > st["entry_slot"]:
                    continue
                accs = tx_accounts(tx, mint)
                if acc in accs:
                    b = accs[acc][2]
                    if abs(b - st["acc"][acc]["b"]) > 1e-3:
                        changed += 1
                        st["acc"][acc]["b"] = b
                        st["acc"][acc]["vfix"] = 1
                for o_acc, (owner, pre, post) in accs.items():
                    if o_acc not in st["acc"]:
                        st["acc"][o_acc] = {"o": owner, "b": post, "s": tx["slot"], "tr": 0, "np": pre, "vnew": 1}
                        changed += 1
                break
    st["verified"] = sorted(done)
    st["verify_changed"] = changed


def fetch_one(rpc, c, a, out_dir):
    p = c["p"]
    pool, mint, curve = p["pool"], p["mint"], p["curve"]
    final = os.path.join(out_dir, pool + ".json")
    part = os.path.join(out_dir, pool + ".part.json")
    if os.path.exists(final):
        return None
    st = None
    if os.path.exists(part):
        try:
            with open(part) as fh:
                st = json.load(fh)
        except ValueError:
            st = None
    if st is None:
        st = {"pool": pool, "mint": mint, "curve": curve, "entry_slot": c["entry_slot"], "entry_bt": c["entry_bt"],
              "acc": {}, "tok": None, "pages": 0, "n_tx": 0, "n_trade_tx": 0, "gaps": 0, "credits": 0,
              "hist_done": False}
    c0 = rpc.credits
    while not st["hist_done"]:
        opts = {"sortOrder": "desc", "filters": {"blockTime": {"lte": int(c["entry_bt"]) + 1}, "status": "succeeded"}}
        if st["tok"]:
            opts["paginationToken"] = st["tok"]
        res = rpc.gtfa(mint, opts)
        if res is None:
            raise RuntimeError("mint history call failed")
        st["pages"] += 1
        for tx in res.get("data") or []:
            absorb(st, tx, mint, curve)
        st["tok"] = res.get("paginationToken")
        if not res.get("data") or not st["tok"]:
            st["hist_done"] = True
        st["credits"] += rpc.credits - c0
        c0 = rpc.credits
        gf.save_atomic(part, st)
    verify(rpc, st, mint, curve, a)
    st["credits"] += rpc.credits - c0
    own = holders(st["acc"], curve)
    curve_bal = sum(r["b"] for r in st["acc"].values() if r["o"] == curve)
    sold = SUPPLY - curve_bal
    tracked = sum(v for _, v in own)
    rec = {"pool": pool, "mint": mint, "entry_slot": c["entry_slot"], "pages": st["pages"], "n_tx": st["n_tx"],
           "n_trade_tx": st["n_trade_tx"], "gaps": st["gaps"], "verified": len(st.get("verified") or []),
           "verify_changed": st.get("verify_changed", 0), "credits": st["credits"],
           "curve_bal": round(curve_bal, 3), "curve_bal_saved": round(c["curve_ata"], 3),
           "sold": round(sold, 3), "tracked": round(tracked, 3), "holders": len(own),
           "top": [[o, round(v, 3)] for o, v in own[:60]],
           "top1": own[0][1] / SUPPLY if own else 0.0, "top10": sum(v for _, v in own[:10]) / SUPPLY,
           "fetched": int(time.time())}
    gf.save_atomic(final, rec)
    if os.path.exists(part):
        os.remove(part)
    return rec


def cmd_fetch(a):
    cs = candidates(a)
    os.makedirs(a.out, exist_ok=True)
    todo = [c for c in cs if not os.path.exists(os.path.join(a.out, c["p"]["pool"] + ".json"))]
    # probe = a fair spread: every k-th coin by migration time, busy and quiet alike
    if a.probe:
        k = max(1, len(todo) // a.probe)
        todo = todo[::k][:a.probe]
    est = sum(est_credits(c, a) for c in todo)
    print("TRUE HOLDERS fetch: %d candidates, %d done, %d to fetch now, estimate ~%d credits (cap %d)." % (
        len(cs), len(cs) - len([c for c in cs if not os.path.exists(os.path.join(a.out, c["p"]["pool"] + ".json"))]),
        len(todo), est, a.max_credits), flush=True)
    if not a.go:
        print("Nothing spent: add --go to fetch.")
        return
    if a.key_env:
        os.environ["HELIUS_API_KEY"] = os.environ.get(a.key_env, "")
        if not os.environ["HELIUS_API_KEY"]:
            raise SystemExit("env %s is empty" % a.key_env)
    rpc = gf.RPC(a.rps, a.max_credits)
    t0, n = time.time(), 0
    for c in todo:
        if rpc.credits + est_credits(c, a) > a.max_credits:
            print("credit cap would be passed by %s (~%d); stopping. Rerun with a higher --max-credits to continue." % (
                c["p"]["mint"][:8], est_credits(c, a)), flush=True)
            break
        try:
            rec = fetch_one(rpc, c, a, a.out)
        except gf.CapReached:
            print("credit cap reached (progress saved, rerun resumes)", flush=True)
            break
        except Exception as exc:  # noqa: BLE001
            print("  ERR %s %s" % (c["p"]["mint"][:8], str(exc)[:160]), file=sys.stderr, flush=True)
            continue
        if rec is None:
            continue
        n += 1
        print("  %s txs %d (curve trades %d, other %d) pages %d gaps %d verify %d changed %d | old top10 %.3f top1 %.3f "
              "-> new %.3f / %.3f | credits %d est %d | total %d coins %d credits %.0f s" % (
                  rec["mint"][:8], rec["n_tx"], rec["n_trade_tx"], rec["n_tx"] - rec["n_trade_tx"], rec["pages"],
                  rec["gaps"], rec["verified"], rec["verify_changed"], c["f"].get("top10") or 0, c["f"].get("top1") or 0,
                  rec["top10"], rec["top1"], rec["credits"], est_credits(c, a), n, rpc.credits, time.time() - t0),
              flush=True)
    print("done this run: %d coins, %d credits (%.0f per coin), %d calls" % (n, rpc.credits, rpc.credits / max(n, 1),
                                                                             rpc.calls))


# -- report ----------------------------------------------------------------------------------------------------------
def net_at(c, a, hold, sl, delay, trail):
    p = c["p"]
    if not (p.get("marks") or {}).get(str(hold)):
        return None
    path = gf.ride_path(p, c["S"], 125.0)
    if not path:
        return None
    i, kind = gf._exit_walk(path, c["S"], hold, sl, trail, delay, 0.0)
    if i is None:
        return None
    v = path[i][1]
    if kind != "hold" and i + 1 < len(path):
        v = path[i + 1][1]
    return v - c["S"] - a.fixed


def line(rows, mid):
    if not rows:
        return "n   0"
    pct = [r[1] / r[0] * 100 for r in rows]
    sol = sum(r[1] for r in rows)
    best = max(range(len(rows)), key=lambda k: rows[k][1])
    ex = sol - rows[best][1]
    h1 = [r for r in rows if r[2] < mid]
    h2 = [r for r in rows if r[2] >= mid]
    hs = lambda h: ("%+.1f%% %+.2f" % (stx.mean([r[1] / r[0] * 100 for r in h]), sum(r[1] for r in h))) if h else "-"
    return "n %3d mean %+6.1f%% med %+6.1f%% win %3.0f%% SOL %+7.2f ex-best %+7.2f | h1 %s | h2 %s" % (
        len(rows), stx.mean(pct), stx.median(pct), 100 * sum(1 for x in pct if x > 0) / len(pct), sol, ex, hs(h1), hs(h2))


def cmd_report(a):
    cs = candidates(a)
    got = []
    for c in cs:
        path = os.path.join(a.out, c["p"]["pool"] + ".json")
        if os.path.exists(path):
            with open(path) as fh:
                c["new"] = json.load(fh)
            got.append(c)
    print("TRUE HOLDERS report. Candidates at cap %.1f (rts <= %.2f, no old top gates): %d, fetched %d." % (
        a.cap, a.rts, len(cs), len(got)))
    if not got:
        return
    print("  credits used %d (%.0f per coin); txs per coin med %d, non-trade txs med %d; desc-walk gaps (missed tx "
          "signs) coins with any %d; verify reads med %d, coins where a verify read changed a balance / found an account "
          "%d" % (sum(c["new"]["credits"] for c in got), stx.mean([c["new"]["credits"] for c in got]),
                  stx.median([c["new"]["n_tx"] for c in got]),
                  stx.median([c["new"]["n_tx"] - c["new"]["n_trade_tx"] for c in got]),
                  sum(1 for c in got if c["new"]["gaps"]), stx.median([c["new"]["verified"] for c in got]),
                  sum(1 for c in got if c["new"]["verify_changed"])))
    bad = [c for c in got if abs(c["new"]["curve_bal"] - c["new"]["curve_bal_saved"]) > 1e3]
    print("  check: curve token balance at the entry, mint history vs saved rows, differ > 1k tokens in %d coins%s" % (
        len(bad), (" (" + ", ".join(c["p"]["mint"][:8] for c in bad[:6]) + ")") if bad else ""))
    print("  unaccounted tokens (sold - holders found) / supply: med %.4f max %.4f" % (
        stx.median([(c["new"]["sold"] - c["new"]["tracked"]) / SUPPLY for c in got]),
        max((c["new"]["sold"] - c["new"]["tracked"]) / SUPPLY for c in got)))
    d10 = [c["new"]["top10"] - (c["f"].get("top10") or 0) for c in got]
    d1 = [c["new"]["top1"] - (c["f"].get("top1") or 0) for c in got]
    print("\nOLD vs NEW per coin: top10 change med %+.3f p10 %+.3f p90 %+.3f (up > 0.02: %d, down > 0.02: %d); top1 "
          "change med %+.3f p90 %+.3f (up > 0.02: %d)" % (
              stx.median(d10), sorted(d10)[int(.1 * len(d10))], sorted(d10)[min(len(d10) - 1, int(.9 * len(d10)))],
              sum(1 for x in d10 if x > .02), sum(1 for x in d10 if x < -.02), stx.median(d1),
              sorted(d1)[min(len(d1) - 1, int(.9 * len(d1)))], sum(1 for x in d1 if x > .02)))
    mid = got[len(got) // 2]["p"]["mig_bt"]
    for name, hold, sl, dl, tr in EXITS:
        for c in got:
            c[name] = net_at(c, a, hold, sl, dl, tr)
    print("  %-9s %-8s %6s %6s %6s %6s %6s %6s %8s %8s %s" % ("mint", "date", "old10", "new10", "old1", "new1",
                                                               "unacct", "vfix", "net120", "net900", "gate old/new"))
    for c in sorted(got, key=lambda c: -(c["new"]["top10"] - (c["f"].get("top10") or 0))):
        o10, o1, n10, n1 = c["f"].get("top10") or 0, c["f"].get("top1") or 0, c["new"]["top10"], c["new"]["top1"]
        go = "pass" if (o10 < a.max_top10 and o1 <= a.max_top1) else "skip"
        gn = "pass" if (n10 < a.max_top10 and n1 <= a.max_top1) else "skip"
        f = lambda v: ("%+7.1f%%" % (v / c["S"] * 100)) if v is not None else "      -"
        print("  %-9s %-8s %6.3f %6.3f %6.3f %6.3f %6.3f %6d %8s %8s %s/%s%s" % (
            c["p"]["mint"][:8], time.strftime("%m-%d", time.gmtime(c["p"]["mig_bt"])), o10, n10, o1, n1,
            (c["new"]["sold"] - c["new"]["tracked"]) / SUPPLY, c["new"]["verify_changed"], f(c[EXITS[0][0]]),
            f(c[EXITS[1][0]]), go, gn, "  <-- flips" if go != gn else ""))
    t10s = [float(x) for x in a.top10_list.split(",")]
    t1s = [float(x) for x in a.top1_list.split(",")]
    for name, hold, sl, dl, tr in EXITS:
        print("\nRESULTS %s (from +%g s, next-read fill; coins with the %d s mark only). Halves split at %s UTC." % (
            name, dl, hold, time.strftime("%m-%d %H:%M", time.gmtime(mid))))
        base = [(c["S"], c[name], c["p"]["mig_bt"]) for c in got if c[name] is not None]
        print("  no top gates (rts only)          " + line(base, mid))
        for t10 in t10s:
            for t1 in t1s:
                tag = "top10 < %.2f top1 <= %s" % (t10, ("%.2f" % t1) if t1 < 1 else "off ")
                old = [(c["S"], c[name], c["p"]["mig_bt"]) for c in got if c[name] is not None and
                       (c["f"].get("top10") or 0) < t10 and (c["f"].get("top1") or 0) <= t1]
                new = [(c["S"], c[name], c["p"]["mig_bt"]) for c in got if c[name] is not None and
                       c["new"]["top10"] < t10 and c["new"]["top1"] <= t1]
                mark = "  *live*" if abs(t10 - a.max_top10) < 1e-9 and abs(t1 - a.max_top1) < 1e-9 else ""
                print("  %s%s\n     OLD  %s\n     NEW  %s" % (tag, mark, line(old, mid), line(new, mid)))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("plan", "fetch", "report"))
    ap.add_argument("--src", default="d", help="gradfilter dir with pools.jsonl")
    ap.add_argument("--out", default="th", help="true-holder files (one json per coin)")
    ap.add_argument("--cap", type=float, default=4.0)
    ap.add_argument("--rts", type=float, default=0.35)
    ap.add_argument("--max-top10", type=float, default=0.30)
    ap.add_argument("--max-top1", type=float, default=0.10)
    ap.add_argument("--top10-list", default="0.25,0.30,0.35,0.40,0.50")
    ap.add_argument("--top1-list", default="0.08,0.10,0.12,0.15,1")
    ap.add_argument("--fixed", type=float, default=0.004)
    ap.add_argument("--verify-top", type=int, default=20, help="verify the top N holders' token accounts")
    ap.add_argument("--verify-max", type=int, default=60, help="at most this many other at-risk accounts per coin")
    ap.add_argument("--verify-guess", type=int, default=10, help="plan: assumed at-risk reads per coin")
    ap.add_argument("--xfer-extra", type=float, default=0.15, help="plan: mint-history txs beyond curve trades")
    ap.add_argument("--probe", type=int, default=0, help="fetch only N coins spread over time")
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--max-credits", type=int, default=5000)
    ap.add_argument("--rps", type=float, default=4.0)
    ap.add_argument("--key-env", default="", help="env var holding the Helius key (default HELIUS_API_KEY/MAIN)")
    a = ap.parse_args()
    {"plan": cmd_plan, "fetch": cmd_fetch, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
