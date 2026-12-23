#!/usr/bin/env python3
"""12-23 (coordinator, Jerome's top1 rule): why does the live sniper see coins with top1 >= 0.25 and top10 < 0.50
(63 ride triggers, 20 fired, 5 landed, top1 ~= top10) while the ride backtest (gradfilter top1, 1,296 pools to
12-14) never shows top1 above ~0.20?

Both use the same parser (grad_rts.curve_trade is a copy of gradfilter.curve_trade) and the same holders_of maths,
so the question is the INPUT: did the sniper's paged history count some txs twice (parallel chunk pages, retries,
restarts between a page's add and its checkpoint save), or are these real whales?

Part A (FREE, no RPC): for every curve with a ride trigger row that has top1, read the sniper's own checkpoint
(GRAD_RTS_DIR/<curve>.json: net curve tokens per wallet, final state after the tail) and check conservation:
every token that left the curve went to some trader, so the sum of ALL wallets' net tokens must equal the tokens
the curve sold (1e9 - curve token account). A completed curve sold exactly 793.1M. sum > sold = double counting;
sum < sold = tail stopped before completion (fine). Prints per curve: state, trades, pages, chunks, credits,
sum / sold, top 3 wallets (prefix + share), and whether the same top wallet shows up on several coins.

Part B (PAID, --refetch --go): reread the history of the flagged curves with the study's own fetch
(gradfilter.fetch_curve, up to the ride row's time) and recompute top1 / top10 / trades at the row, next to the
live row's values. Cost ~ the live history cost (rts_credits on the row), printed first; --max-credits caps it.

12-23 ~12:15 result of part A: no double counting on flagged coins (0 of 57 > 1.02, median 0.459): HALF the sold
tokens have no owner. Cause found in code: curve_trade credits ONE trader per tx (largest token change), so a tx
where several wallets buy (launch bundle) loses every buyer but the biggest. Part B rereads with the same parser,
so it shows the same gap; use part D instead.
Part C (FREE): live ride trades with a bag: coverage at the trigger (estimate), top10 with the unaccounted tokens as
one holder, and what guard A (that top10 >= 0.5) / guard B (coverage < 0.9) would have skipped.
Part D (PAID, small, --why --go): every tx on a few flagged curves that lost > 1% of supply: sig, slot after
launch, wallets that received tokens, top-level programs.

Read-only. Helius key from env (. ~/.shredenv), main key only, never on the command line.
  ~/sv/bin/python /root/ls/prev2/top1check.py                      # part A
  ~/sv/bin/python /root/ls/prev2/top1check.py --refetch            # part B estimate only
  ~/sv/bin/python /root/ls/prev2/top1check.py --refetch --go       # part B
  ~/sv/bin/python /root/ls/prev2/top1check.py --why [--go]         # part D
"""
from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import os
import sys
import time

SUPPLY = 1_000_000_000.0
VT0, VQ0, RT0 = 1_073_000_000.0, 30.0, 793_100_000.0
K = VT0 * VQ0
VT_END = VT0 - RT0
REAL_END = K / VT_END - VQ0
ATA_TO_VT = VT_END - (SUPPLY - RT0)


def sold_at(rem_sol):
    """Tokens the curve has sold with rem_sol SOL left (standard curve)."""
    vq = VQ0 + REAL_END - max(rem_sol, 0.0)
    return SUPPLY - (K / vq - ATA_TO_VT)


def load_rows(path, since):
    """Latest ride row per curve that carries top1 (a traded row wins over a trigger / skip row)."""
    trig, trades = {}, {}
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        c = r.get("curve")
        if not c or r.get("top1") is None or r.get("crew"):
            continue
        if not (r.get("mode") == "ride" or r.get("ride")):
            continue
        if since and (r.get("t") or 0) < since:
            continue
        if r.get("kind") == "garm_trade":
            trades[c] = r
            trig[c] = r
        elif c not in trades:
            trig[c] = r
    return trig, trades


def find_dir(arg):
    for d in ([arg] if arg else []) + [os.environ.get("GRAD_RTS_DIR"), "/root/ls/prev2/grad-rts",
                                       os.path.join(os.path.dirname(os.path.abspath(__file__)), "grad-rts")]:
        if d and os.path.isdir(d):
            return d
    return None


def tops(pos, n=3):
    v = sorted(((x, w) for w, x in pos.items() if x > 1.0), reverse=True)
    return v[:n], (sum(x for x, _ in v[:10]) / SUPPLY), (v[0][0] / SUPPLY if v else 0.0), len(v)


def part_a(a, trig, trades, d):
    print("PART A (free): sniper checkpoints in %s, %d curves with a ride row carrying top1 (%d traded)" % (
        d, len(trig), len(trades)))
    print("  sum/sold = all wallets' net curve tokens / tokens the curve sold (793.1M once complete). 1.00 = every "
          "token counted once; > 1.02 = txs counted twice; < 1 = tail stopped early.\n")
    rows, top_owner = [], {}
    for c, r in trig.items():
        f = os.path.join(d, c + ".json")
        if not os.path.exists(f):
            rows.append((r, None))
            continue
        try:
            h = json.load(open(f))
        except (OSError, ValueError):
            rows.append((r, None))
            continue
        rows.append((r, h))
        pos = h.get("pos") or {}
        tp, _t10, _t1, _n = tops(pos, 1)
        if tp:
            top_owner.setdefault(tp[0][1], []).append(c)
    groups = {"row top1 >= %.2f and top10 < 0.50" % a.flag: [], "rest": []}
    print("  %-11s %-8s %5s %5s %5s %-6s %6s %6s %6s %5s %7s %6s  %s" % (
        "row time", "curve", "top1", "top10", "rem", "state", "trades", "pages", "chunks", "cred", "sum/sold",
        "ck1", "top wallets (share of supply)"))
    for r, h in sorted(rows, key=lambda x: -(x[0].get("top1") or 0)):
        flag = (r.get("top1") or 0) >= a.flag and (r.get("top10") or 1) < 0.5
        key = "row top1 >= %.2f and top10 < 0.50" % a.flag if flag else "rest"
        t = r.get("t") or 0
        ts = time.strftime("%m-%d %H:%M", time.gmtime(t)) if t else "?"
        if h is None:
            if flag or a.all:
                print("  %-11s %-8s %5.3f %5.3f %5.2f  (no checkpoint)" % (ts, r["curve"][:8], r.get("top1") or 0,
                                                                         r.get("top10") or 0, r.get("rem_sol") or 0))
            continue
        pos = h.get("pos") or {}
        net = sum(pos.values())
        sold = RT0           # completed curves; a curve still open shows < 1 here
        ratio = net / sold
        groups[key].append(ratio)
        tp, t10, t1, nh = tops(pos)
        ch = h.get("chunks") or []
        done = sum(1 for x in ch if x.get("done"))
        cp = sum(x.get("pages", 0) for x in ch)
        if flag or a.all or ratio > 1.02:
            print("  %-11s %-8s %5.3f %5.3f %5.2f %-6s %6s %6s %6s %5s %7.3f %6.3f  %s%s" % (
                ts, r["curve"][:8], r.get("top1") or 0, r.get("top10") or 0, r.get("rem_sol") or 0,
                (h.get("state") or "?")[:6], h.get("trades"), h.get("pages"), "%d/%d:%d" % (done, len(ch), cp),
                h.get("credits"), ratio, t1,
                "  ".join("%s %.3f%s" % (w[:6], x / SUPPLY, "*" if len(top_owner.get(w, [])) > 1 else "")
                          for x, w in tp), "  <-- DOUBLE?" if ratio > 1.02 else ""))
    print("\n  ck1 = top1 from the checkpoint now (final, after the tail); row top1 = at the ride trigger. "
          "* = this wallet is the top holder on more than one curve.")
    for k, v in groups.items():
        if not v:
            print("  %-36s n 0" % k)
            continue
        v = sorted(v)
        hi = sum(1 for x in v if x > 1.02)
        print("  %-36s n %3d  sum/sold median %.3f  p90 %.3f  max %.3f  > 1.02 on %d (%.0f%%)" % (
            k, len(v), v[len(v) // 2], v[int(len(v) * 0.9)], v[-1], hi, 100.0 * hi / len(v)))
    multi = {w: cs for w, cs in top_owner.items() if len(cs) > 1}
    if multi:
        print("  top holder on several curves: " + "; ".join("%s x%d" % (w[:8], len(cs)) for w, cs in
                                                            sorted(multi.items(), key=lambda x: -len(x[1]))[:10]))
    else:
        print("  no wallet is the top holder on more than one curve")


def load_gradfilter(path):
    for p in (path, "/root/ls/gradfilter/gradfilter.new", "/root/ls/gradfilter/gradfilter.py"):
        if p and os.path.exists(p):
            import importlib.machinery
            loader = importlib.machinery.SourceFileLoader("gf", p)
            spec = importlib.util.spec_from_loader("gf", loader)
            m = importlib.util.module_from_spec(spec)
            loader.exec_module(m)
            return m
    sys.exit("gradfilter not found (--gradfilter PATH)")


def part_b(a, trig, d):
    flagged = [r for r in trig.values() if (r.get("top1") or 0) >= a.flag and (r.get("top10") or 1) < 0.5]
    flagged.sort(key=lambda r: -(r.get("kind") == "garm_trade"))
    flagged = flagged[:a.n]
    ctrl = [r for r in trig.values() if r.get("kind") == "garm_trade" and (r.get("top1") or 1) < 0.05][:a.controls]
    todo = flagged + ctrl
    est = sum(int(r.get("rts_credits") or 600) for r in todo)
    print("\nPART B (paid): refetch %d flagged + %d control curves with gradfilter.fetch_curve up to the row time; "
          "estimate ~%d credits (live history cost on the rows), cap --max-credits %d." % (
              len(flagged), len(ctrl), est, a.max_credits))
    if not a.go:
        print("  estimate only: add --go to run")
        return
    gf = load_gradfilter(a.gradfilter)
    rpc = gf.RPC(rps=a.rps, credits_cap=a.max_credits)
    print("  %-8s %-4s %6s %6s | %6s %6s | %7s %7s %6s  %s" % ("curve", "set", "row t1", "row10", "re t1", "re t10",
                                                                  "row trd", "re trd", "cred", "top wallet"))
    for r in todo:
        c, m = r["curve"], r.get("mint")
        t = int(r.get("t") or time.time())
        if not m:
            print("  %-8s no mint on the row" % c[:8])
            continue
        try:
            c0 = rpc.credits
            rows, reached, creator, created, pages = gf.fetch_curve(rpc, c, m, t, 1000)
        except Exception as e:  # noqa: BLE001
            print("  %-8s fetch failed: %r" % (c[:8], e))
            if type(e).__name__ == "CapReached":
                break
            continue
        pos = {}
        for x in rows:
            if x[0] is not None and x[0] > t:
                continue
            pos[x[2]] = pos.get(x[2], 0.0) + (x[4] or 0.0)
        tp, t10, t1, nh = tops(pos, 1)
        print("  %-8s %-4s %6.3f %6.3f | %6.3f %6.3f | %7s %7d %6d  %s%s" % (
            c[:8], "flag" if r in flagged else "ctrl", r.get("top1") or 0, r.get("top10") or 0, t1, t10,
            r.get("rts_trades"), sum(1 for x in rows if x[0] is None or x[0] <= t), rpc.credits - c0,
            "%s %.3f" % (tp[0][1][:8], tp[0][0] / SUPPLY) if tp else "-", "" if reached else "  (not reached start)"))
    print("  total credits %d" % rpc.credits)


def pct_of(r):
    tp = r.get("tp") if isinstance(r.get("tp"), dict) else {}
    cost = tp.get("cost_sol") or ((r.get("cost_lam") or 0) / 1e9) or None
    net = r.get("true_net_sol")
    return (net / cost * 100) if (net is not None and cost) else None


def live_cover(r, h):
    """Estimated coverage AT THE TRIGGER from the final checkpoint: unaccounted tokens M = 793.1M - sum(pos) (the
    curve completed), taken to be lost BEFORE the trigger (launch bundles); tokens sold at the trigger from rem_sol.
    Returns (cov_t, miss share of supply, top10_adj, top1_adj) or None."""
    if not h or (h.get("state") != "ready"):
        return None
    pos = h.get("pos") or {}
    miss = max(RT0 - sum(pos.values()), 0.0)
    st = sold_at(r.get("rem_sol") or 0.0)
    cov = max(0.0, 1.0 - miss / st) if st > 0 else None
    t10, t1 = r.get("top10"), r.get("top1")
    t10a = None if t10 is None else min(1.0, t10 + miss / SUPPLY)
    t1a = None if t1 is None else max(t1, miss / SUPPLY)
    return cov, miss / SUPPLY, t10a, t1a


def part_c(a, trig, trades, d):
    """Free: what each guard would have done to the LIVE ride trades with a bag."""
    names = [x for x in (a.mints or "").split(",") if x]
    print("\nPART C (free): live ride trades with a bag, estimated coverage at the trigger. cov_t = 1 - unaccounted / "
          "tokens sold at the trigger (unaccounted = 793.1M - sum of the final checkpoint, assumed lost before the "
          "trigger, e.g. a launch tx where several wallets bought and only the biggest was credited). t10a = row top10 "
          "+ unaccounted as one holder.")
    rows = []
    for c, r in trades.items():
        if r.get("true_net_sol") is None:
            continue
        h = None
        f = os.path.join(d, c + ".json") if d else None
        if f and os.path.exists(f):
            try:
                h = json.load(open(f))
            except (OSError, ValueError):
                h = None
        rows.append((r, h, live_cover(r, h)))
    rows.sort(key=lambda x: x[0].get("t") or 0)
    print("  %-11s %-8s %-8s %5s %5s %5s %6s %5s %5s %7s %8s  %s" % (
        "time", "curve", "mint", "top1", "top10", "rem", "cov_t", "miss", "t10a", "net %", "net SOL", "guards (A t10a>=0.5, B cov<0.9)"))
    for r, h, cv in rows:
        p = pct_of(r)
        ga = cv is not None and cv[2] is not None and cv[2] >= 0.5
        gb = cv is not None and cv[0] is not None and cv[0] < 0.9
        hit = any((r.get("mint") or "").startswith(n) or r["curve"].startswith(n) for n in names)
        print("  %-11s %-8s %-8s %5s %5s %5.2f %6s %5s %5s %7s %+8.4f  %s%s" % (
            time.strftime("%m-%d %H:%M", time.gmtime(r.get("t") or 0)), r["curve"][:8], (r.get("mint") or "")[:8],
            "%.3f" % r["top1"] if r.get("top1") is not None else "  ?", "%.3f" % r["top10"] if r.get("top10") is not None else "  ?",
            r.get("rem_sol") or 0, "%.3f" % cv[0] if cv and cv[0] is not None else "  ?",
            "%.3f" % cv[1] if cv else "  ?", "%.3f" % cv[2] if cv and cv[2] is not None else "  ?",
            "%+6.1f%%" % p if p is not None else "   ?", r.get("true_net_sol") or 0.0,
            ("A " if ga else "  ") + ("B" if gb else " "), "   <-- named" if hit else ""))

    def summ(sel, label):
        x = [pct_of(r) for r, _h, _c in sel if pct_of(r) is not None]
        sol = sum(r.get("true_net_sol") or 0.0 for r, _h, _c in sel)
        if not x:
            return "   %-34s n %3d  SOL %+.4f" % (label, len(sel), sol)
        return "   %-34s n %3d  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL %+.4f" % (
            label, len(sel), sum(x) / len(x), sorted(x)[len(x) // 2], 100 * sum(1 for v in x if v > 0) / len(x), sol)
    print(summ(rows, "ALL"))
    print(summ([x for x in rows if x[2] is None], "coverage unknown (no ready checkpoint)"))
    for lab, test in (("A skips (t10a >= 0.5)", lambda c: c[2] is not None and c[2] >= 0.5),
                      ("B skips (cov_t < 0.9)", lambda c: c[0] is not None and c[0] < 0.9),
                      ("B skips (cov_t < 0.8)", lambda c: c[0] is not None and c[0] < 0.8),
                      ("B skips (cov_t < 0.95)", lambda c: c[0] is not None and c[0] < 0.95)):
        sk = [x for x in rows if x[2] is not None and test(x[2])]
        print(summ(sk, lab))
        print(summ([x for x in rows if x not in sk], "   kept"))
    print("  rows above 1.02 (Part A) with the curve's mayhem flag from the sniper rows:")
    for c, r in trig.items():
        f = os.path.join(d, c + ".json") if d else None
        if not f or not os.path.exists(f):
            continue
        try:
            h = json.load(open(f))
        except (OSError, ValueError):
            continue
        ratio = sum((h.get("pos") or {}).values()) / RT0
        if ratio > 1.02:
            mx = max((h.get("pos") or {}).values() or [0])
            print("     %-8s sum/sold %.3f  top wallet %.3f of supply  mayhem %s  cashback %s  trades %s" % (
                c[:8], ratio, mx / SUPPLY, r.get("mayhem"), r.get("cashback"), h.get("trades")))


def part_d(a, trig, trades):
    """Paid, small: page the history of a few flagged curves and print every tx whose curve token change is not
    matched by the credited trader (> 1% of supply lost): signature, slot, wallets with a positive token change and
    their shares, top-level programs."""
    flagged = [r for r in trig.values() if (r.get("top1") or 0) >= a.flag and (r.get("top10") or 1) < 0.5]
    flagged.sort(key=lambda r: (-(r.get("kind") == "garm_trade"), r.get("rts_credits") or 999))
    flagged = flagged[:a.n]
    est = sum(int(r.get("rts_credits") or 200) for r in flagged)
    print("\nPART D (paid): lost-token txs on %d flagged curves, estimate ~%d credits (cap %d)." % (len(flagged), est, a.max_credits))
    if not a.go:
        print("  estimate only: add --go to run")
        return
    gf = load_gradfilter(a.gradfilter)
    rpc = gf.RPC(rps=a.rps, credits_cap=a.max_credits)
    for r in flagged:
        c, m = r["curve"], r.get("mint")
        if not m:
            continue
        print("  curve %s mint %s (row top1 %.3f top10 %.3f rem %.2f)" % (c[:10], m[:10], r.get("top1") or 0,
                                                                          r.get("top10") or 0, r.get("rem_sol") or 0))
        tok, pages, txs = None, 0, []
        try:
            while pages < 60:
                opts = {"sortOrder": "asc", "filters": {"status": "succeeded"}}
                if tok:
                    opts["paginationToken"] = tok
                res = rpc.gtfa(c, opts)
                pages += 1
                data = (res or {}).get("data") or []
                txs.extend(data)
                tok = (res or {}).get("paginationToken")
                if not data or not tok or (data and (data[-1].get("blockTime") or 0) > (r.get("t") or 9e18)):
                    break
        except Exception as e:  # noqa: BLE001
            print("    fetch failed: %r" % (e,))
            if type(e).__name__ == "CapReached":
                break
            continue
        slot0 = txs[0].get("slot") if txs else None
        shown = 0
        for tx in txs:
            pre, post = gf.balances(tx, "preTokenBalances"), gf.balances(tx, "postTokenBalances")
            c0, c1 = pre.get((c, m)), post.get((c, m))
            if c1 is None:
                continue
            dc = c1 - (c0 if c0 is not None else SUPPLY)
            t = gf.curve_trade(tx, c, m)
            cred = abs(t[2]) if t else 0.0
            if abs(dc) - cred <= 0.01 * SUPPLY:
                continue
            ups = sorted(((v - pre.get((o, mm), 0.0), o) for (o, mm), v in post.items() if mm == m and o != c
                          and v - pre.get((o, mm), 0.0) > 1.0), reverse=True)
            keys = gf.keys_of(tx)
            msg = ((tx.get("transaction") or {}).get("message") or {})
            progs = []
            for ins in msg.get("instructions") or []:
                pi = ins.get("programIdIndex")
                pid = ins.get("programId") or (keys[pi] if isinstance(pi, int) and pi < len(keys) else None)
                if pid and pid not in progs:
                    progs.append(pid)
            sig = ((tx.get("transaction") or {}).get("signatures") or [""])[0]
            print("    slot +%s  curve -%.3f of supply, credited %.3f to %s; %d wallets got tokens: %s" % (
                (tx.get("slot") or 0) - (slot0 or 0), -dc / SUPPLY, cred / SUPPLY, (t[0] or "?")[:8] if t else "-",
                len(ups), "  ".join("%s %.3f" % (o[:6], v / SUPPLY) for v, o in ups[:6])))
            print("      sig %s  programs %s" % (sig, " ".join(x[:6] for x in progs)))
            shown += 1
        print("    %d txs read (%d pages), %d with lost tokens" % (len(txs), pages, shown))
    print("  total credits %d" % rpc.credits)


def part_e(a, trig, trades):
    """Paid, small (12-23, coordinator: is DY3qzeTQ really >= 0.50, is 8U4XNuWg really ~0.79?): page each named
    curve from creation to the ride row's time and recount holders with gradfilter.curve_trades (every wallet in a
    tx credited, the parser fix) -> true top1 / top10 / holders / rts at the trigger next to the row's values."""
    want = [x.strip() for x in a.true.split(",") if x.strip()]
    rows = []
    for w in want:
        r = next((r for r in list(trades.values()) + list(trig.values())
                  if (r.get("mint") or "").startswith(w) or (r.get("curve") or "").startswith(w)), None)
        if r is None:
            print("  %s: no ride row with top1 found" % w)
        else:
            rows.append(r)
    est = sum(int(r.get("rts_credits") or 200) for r in rows)
    print("\nPART E (paid): true holders at the trigger with every wallet credited, %d curves, estimate ~%d credits "
          "(cap %d)." % (len(rows), est, a.max_credits))
    if not a.go or not rows:
        print("  estimate only: add --go to run")
        return
    gf = load_gradfilter(a.gradfilter)
    if not hasattr(gf, "curve_trades"):
        sys.exit("gradfilter has no curve_trades: copy the 12-23 gradfilter.py as gradfilter.new first")
    rpc = gf.RPC(rps=a.rps, credits_cap=a.max_credits)
    for r in rows:
        c, m, t = r["curve"], r.get("mint"), r.get("t") or 9e18
        tok, pages, txs = None, 0, []
        try:
            while pages < 200:
                opts = {"sortOrder": "asc", "filters": {"status": "succeeded"}}
                if tok:
                    opts["paginationToken"] = tok
                res = rpc.gtfa(c, opts)
                pages += 1
                data = (res or {}).get("data") or []
                txs.extend(x for x in data if (x.get("blockTime") or 0) <= t)
                tok = (res or {}).get("paginationToken")
                if not data or not tok or (data[-1].get("blockTime") or 0) > t:
                    break
        except Exception as e:  # noqa: BLE001
            print("  %s fetch failed: %r" % (c[:8], e))
            if type(e).__name__ == "CapReached":
                break
            continue
        pos, old, bits, lost = {}, {}, {}, 0
        for tx in txs:
            legs = gf.curve_trades(tx, c, m)
            for who, sol, tk, _c1 in legs:
                pos[who] = pos.get(who, 0.0) + tk
                bits[who] = bits.get(who, 0) | (1 if tk > 0 else 2)
            if legs:
                who, _s, tk, _c = legs[0]
                old[who] = old.get(who, 0.0) + tk
                lost += len(legs) > 1
        top, t10, t1, nh = tops(pos)
        _o, o10, o1, _on = tops(old)
        both = sum(1 for b in bits.values() if b == 3)
        print("  %s mint %s  %d txs (%d pages, %d multi-wallet)  row top1 %.3f top10 %.3f rts %s  | recount old way "
              "top1 %.3f top10 %.3f | ALL WALLETS top1 %.3f top10 %.3f holders %d rts %.3f  net %s" % (
                  c[:8], (m or "")[:8], len(txs), pages, lost, r.get("top1") or 0, r.get("top10") or 0,
                  r.get("rts"), o1, o10, t1, t10, nh, both / max(len(bits), 1),
                  ("%+.1f%%" % pct_of(r)) if pct_of(r) is not None else "?"))
        print("      top holders: " + "  ".join("%s %.3f" % (w[:6], x / SUPPLY) for x, w in top))
    print("  total credits %d" % rpc.credits)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", default="/root/ls/prev2/grad-ride.jsonl")
    ap.add_argument("--dir", default=None, help="GRAD_RTS_DIR (default env, then /root/ls/prev2/grad-rts)")
    ap.add_argument("--since", default=None, help="YYYY-MM-DDTHH:MM UTC")
    ap.add_argument("--flag", type=float, default=0.25)
    ap.add_argument("--all", action="store_true", help="print every curve, not only flagged / suspect ones")
    ap.add_argument("--refetch", action="store_true")
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--n", type=int, default=6, help="flagged curves to refetch (traded first)")
    ap.add_argument("--controls", type=int, default=2)
    ap.add_argument("--max-credits", type=int, default=15000)
    ap.add_argument("--rps", type=float, default=6.0)
    ap.add_argument("--gradfilter", default=None)
    ap.add_argument("--mints", default="3KHHP43q,8U4XNuWg", help="part C: mark these curve / mint prefixes")
    ap.add_argument("--why", action="store_true", help="part D (paid): print the txs that lost tokens")
    ap.add_argument("--true", default="", help="part E (paid): curve / mint prefixes to recount with every wallet "
                                                "credited, e.g. DY3qzeTQ,8U4XNuWg")
    a = ap.parse_args()
    since = None
    if a.since:
        since = time.mktime(time.strptime(a.since, "%Y-%m-%dT%H:%M")) - time.timezone
    trig, trades = load_rows(a.rows, since)
    d = find_dir(a.dir)
    if d is None:
        print("no grad-rts checkpoint dir found (--dir)")
    else:
        part_a(a, trig, trades, d)
        part_c(a, trig, trades, d)
    if a.why:
        part_d(a, trig, trades)
    if a.true:
        part_e(a, trig, trades)
    if a.refetch:
        part_b(a, trig, d)


if __name__ == "__main__":
    main()
