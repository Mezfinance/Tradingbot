#!/usr/bin/env python3
"""crewbags.py (2027-01-01, Jerome: 'check properly on the box' for the bundle trader's live trades).

Read-only, no RPC, no credits. Reads grad-ride.jsonl + grad-ride.log in /root/ls/prev2 (or --dir).

1. Every LIVE bundle (crew) trade that got a bag, oldest first: time, mint, net SOL / %, exit, hold s, peak / low %,
   and the settings in force. Each setting comes from the trade row (R) where the row holds it, else from the
   newest '[garm] CREW tester' / 'CREW GATES' start line printed before that trade's 'TRADE crew' log line (L),
   else '?' (not provable). Row vs log disagreements are printed.
2. Bags grouped by identical settings: count, win rate, mean %, total SOL, plus live no-bag attempts per group.
3. Paper (measure) results since --paper-since (default 2026-12-27 19:42 UTC) on the same settings as the two
   winners: count, win rate, mean / median %, total SOL at the paper size, both halves. If there are none, it says so.

Run: ~/sv/bin/python -u /root/ls/prev2/crewbags.py
"""
import argparse
import datetime as dt
import json
import os
import re
import statistics as stx

KEYS = ("size", "hold", "sl", "sl_delay", "tp", "trail", "arm", "rts", "top10", "top1", "shred")


def utc(t):
    try:
        return dt.datetime.fromtimestamp(float(t), dt.timezone.utc).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "?"


def num(x):
    try:
        return round(float(x), 4)
    except (TypeError, ValueError):
        return None


def parse_tester(line):
    """Settings from a '[garm] CREW tester:' start line (see grad_arm main)."""
    s = {}
    m = re.search(r"CREW tester: \S+.*? ([0-9.]+) SOL on the pool", line)
    if m:
        s["size"] = num(m.group(1))
    m = re.search(r"gates rts <= ([0-9.]+|off), top10 < ([0-9.]+|off)", line)
    if m:
        s["rts"] = num(m.group(1)) if m.group(1) != "off" else 0
        s["top10"] = num(m.group(2)) if m.group(2) != "off" else 0
    s["shred"] = "SHRED FIRE" in line
    m = re.search(r"hold ([0-9.]+) s from landing", line)
    if m:
        s["hold"] = num(m.group(1))
    m = re.search(r"SL (off|([0-9.]+)% from \+([0-9.]+)s)", line)
    if m:
        s["sl"], s["sl_delay"] = (0, 0) if m.group(1) == "off" else (num(m.group(2)), num(m.group(3)))
    m = re.search(r"trail (off|([0-9.]+)% \(([^)]*)\))", line)
    if m:
        if m.group(1) == "off":
            s["trail"], s["arm"] = 0, None
        else:
            s["trail"] = num(m.group(2))
            a = re.search(r"armed at \+([0-9.]+)%", m.group(3))
            s["arm"] = num(a.group(1)) if a else 0
    m = re.search(r"TP (off|\+([0-9.]+)%)", line)
    if m:
        s["tp"] = 0 if m.group(1) == "off" else num(m.group(2))
    return s


def parse_gates(line):
    s = {}
    m = re.search(r"top1 <= ([0-9.]+|off)", line)
    if m:
        s["top1"] = num(m.group(1)) if m.group(1) != "off" else 0
    return s


def log_settings(path):
    """mint8 -> list of settings dicts (log order) from the start lines in force at each 'TRADE crew' line."""
    out, cur = {}, {}
    if not os.path.exists(path):
        return out, 0
    starts = 0
    with open(path, errors="replace") as fh:
        for line in fh:
            if "[garm] CREW tester:" in line:
                cur = dict(cur, **parse_tester(line))
                starts += 1
            elif "[garm] CREW GATES:" in line:
                cur = dict(cur, **parse_gates(line))
            elif "[garm] TRADE crew " in line:
                m = re.search(r"TRADE crew (\S+)", line)
                if m:
                    out.setdefault(m.group(1)[:8], []).append(dict(cur))
    return out, starts


def row_settings(r):
    ex = r.get("crew_exit") or {}
    tp = r.get("tp") if isinstance(r.get("tp"), dict) else {}
    s = {}
    if r.get("cost_lam"):
        s["size"] = round(r["cost_lam"] / 1e9, 1)      # what the buy cost (rounded to 0.1 SOL)
    for k, src in (("hold", "hold_s"), ("sl", "sl"), ("sl_delay", "sl_delay"), ("tp", "tp"), ("trail", "trail")):
        if ex.get(src) is not None:
            s[k] = num(ex[src])
    if "trail_arm_pct" in tp:
        s["arm"] = num(tp["trail_arm_pct"])
    for k, src in (("rts", "crew_rts_cut"), ("top10", "crew_top10_cut"), ("top1", "crew_top1_cut")):
        if src in r:
            s[k] = num(r[src]) or 0
    if "shred_fire" in r:
        s["shred"] = bool(r["shred_fire"])
    return s


def merged(r, logs):
    rs = row_settings(r)
    ls = logs.pop(0) if logs else {}
    s, src, diff = {}, {}, []
    for k in KEYS:
        if k in rs:
            s[k], src[k] = rs[k], "R"
            if k in ls and ls[k] is not None and rs[k] is not None and k != "size" and abs((ls[k] or 0) - (rs[k] or 0)) > 1e-6:
                diff.append("%s row %s vs log %s" % (k, rs[k], ls[k]))
        elif k in ls:
            s[k], src[k] = (round(ls[k], 1) if k == "size" and ls[k] is not None else ls[k]), "L"
        else:
            s[k], src[k] = None, "?"
    return s, src, diff


def fmt(s, src):
    def v(k):
        x = s.get(k)
        off = x in (0, False) and k in ("sl", "tp", "trail", "rts", "top10", "top1", "shred")
        return ("?" if x is None else "off" if off else "on" if x is True else "%g" % x) + \
            ("" if src.get(k) == "R" else "(%s)" % src.get(k).lower() if src.get(k) == "L" else "")
    return ("size %s hold %s SL %s from %ss TP %s trail %s arm +%s | rts<=%s top10<%s top1<=%s shred %s" %
            tuple(v(k) for k in KEYS))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/root/ls/prev2")
    ap.add_argument("--paper-since", default="2026-12-27 19:42")
    a = ap.parse_args()
    rows = []
    with open(os.path.join(a.dir, "grad-ride.jsonl"), errors="replace") as fh:
        for line in fh:
            if '"crew"' not in line and "garm_crew" not in line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    logs, starts = log_settings(os.path.join(a.dir, "grad-ride.log"))
    live = [r for r in rows if r.get("kind") == "garm_trade" and r.get("crew")]
    live.sort(key=lambda r: r.get("t") or 0)
    print("== 1. LIVE bundle trades (garm_trade crew): %d rows, %d with a bag | log start lines seen %d" % (
        len(live), sum(1 for r in live if r.get("tokens")), starts))
    print("   settings source: no mark = trade row, (l) = start line before the trade in grad-ride.log, ? = not provable")
    groups = {}
    for r in live:
        m8 = (r.get("mint") or "")[:8]
        s, src, diff = merged(r, logs.get(m8))
        key = fmt(dict(s, size=s.get("size")), {k: "R" for k in KEYS})
        g = groups.setdefault(key, {"bags": [], "nobag": 0})
        if not r.get("tokens"):
            g["nobag"] += 1
            print("   %s %s NO BAG (%s) net %+.4f SOL" % (utc(r.get("t")), m8, r.get("landed_err") or
                                                          ("not landed" if r.get("landed") is None and not r.get("landed_sig") else "landed, no tokens"),
                                                          r.get("true_net_sol") or 0))
            continue
        cost = (r.get("cost_lam") or 0) / 1e9
        net = r.get("true_net_sol") or 0
        pct = 100 * net / cost if cost else None
        tp = r.get("tp") if isinstance(r.get("tp"), dict) else {}
        held = tp.get("s_to_hit") if tp.get("hit") else (r.get("crew_exit") or {}).get("hold_s")
        g["bags"].append((net, pct))
        print("   %s %s net %+.4f SOL = %s | exit %s held %s s | peak %s%% at %s s, low %s%% | land +%s slots after mig" % (
            utc(r.get("t")), r.get("mint"), net, ("%+.1f%%" % pct) if pct is not None else "?", r.get("exit"), held,
            tp.get("best_pct"), tp.get("best_s"), tp.get("worst_pct"), r.get("land_slots_after_mig")))
        print("      %s%s" % (fmt(s, src), (" | DIFF " + "; ".join(diff)) if diff else ""))
    print("\n== 2. bags by identical settings")
    for k, g in groups.items():
        b = g["bags"]
        w = sum(1 for n, _ in b if n > 0)
        ps = [p for _, p in b if p is not None]
        print("   bags %d  wins %d  mean %s  total %+.4f SOL  | live no-bags %d\n      %s" % (
            len(b), w, ("%+.1f%%" % (sum(ps) / len(ps))) if ps else "-", sum(n for n, _ in b), g["nobag"], k))
    # 3. paper since
    t0 = dt.datetime.strptime(a.paper_since, "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
    tc = {r.get("curve"): r.get("t") for r in rows if r.get("kind") in ("garm_crew", "garm_trade") and r.get("t")}
    allp = [r for r in rows if r.get("kind") == "garm_crew_paper"]
    for r in allp:
        r.setdefault("t", tc.get(r.get("curve")))     # paper rows carry no time: take the curve's decision row
    pap = [r for r in allp if (r.get("t") or 0) >= t0]
    print("\n== 3. PAPER (garm_crew_paper) rows: %d in the file, %d since %s UTC (newest paper row %s)" % (
        len(allp), len(pap), a.paper_since, utc(max((r.get("t") or 0) for r in allp)) if allp else "none"))
    dec = [r for r in rows if r.get("kind") == "garm_crew" and (r.get("t") or 0) >= t0]
    ok = [r for r in dec if r.get("match") and not str(r.get("skip") or "").startswith(("rts", "top10", "top1"))]
    print("   crew decisions since then: %d migrations, %d bundled, %d passed rts/top10/top1 (would have bought on "
          "the running gates; no paper price for them unless a paper row exists)" % (
              len(dec), sum(1 for r in dec if r.get("match")), len(ok)))
    done = [r for r in pap if r.get("paper_pct") is not None and not r.get("paper_refused")]
    if not done:
        print("   NO paper results in that period (GRAD_CREW_PAPER off): nothing to score, no estimate made.")
        return
    done.sort(key=lambda r: r.get("t") or 0)
    ps = [r["paper_pct"] for r in done]
    sol = [r.get("paper_net_sol") or 0 for r in done]
    h = len(done) // 2
    print("   filled paper trades %d (refused %d): win %d%%  mean %+.1f%%  median %+.1f%%  total %+.4f SOL" % (
        len(done), sum(1 for r in pap if r.get("paper_refused")), 100 * sum(1 for p in ps if p > 0) // len(ps),
        sum(ps) / len(ps), stx.median(ps), sum(sol)))
    for nm, part in (("half 1", done[:h]), ("half 2", done[h:])):
        if part:
            q = [r["paper_pct"] for r in part]
            print("     %s n %d mean %+.1f%% median %+.1f%%" % (nm, len(q), sum(q) / len(q), stx.median(q)))
    print("   paper pricing: GRAD_CREW_SOL at the first readable pool state at or after the migration slot (vaults + "
          "boost, pool fee), same exit watch as live (SL / trail / TP on pool reads; a stop books the NEXT pool state), "
          "refused when min_out would fail, entry > max lag or an older pool; entry lag per row:")
    print("   paper entry lag slots (median) %s vs live bags land +slots %s" % (
        stx.median([r["entry_slots_after_mig"] for r in done if r.get("entry_slots_after_mig") is not None]) if any(r.get("entry_slots_after_mig") is not None for r in done) else "?",
        [r.get("land_slots_after_mig") for r in live if r.get("tokens")]))


if __name__ == "__main__":
    main()
