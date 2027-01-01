#!/usr/bin/env python3
"""01-01 Jerome: 'considering an even longer hold to capture the 5x+ coins too'. Cheap first look at holds past 15 min
for the bundle candidates crewreplay.py already priced (paths stop ~930 s after entry).

One point read per mark (gradfilter.pool_point: newest successful pool tx at or before entry + mark, 1 history call,
counted at 10 credits) at --marks minutes after entry. Pools, in order: the trades still HELD at 900 s under the live
settings, the TRAIL exits, the 2 live winners (first); `--groups check,held,trail,sl` adds the stopped-out ones (what no SL
would have caught). Priced exactly like crewreplay.replay (vault + boost, pool fee, our buy left in the reserves).

    python crewlong.py fetch              (estimate only, nothing spent)
    python crewlong.py fetch --go         (saves after every mark: crewlong/part-<pool>.json, rows crewlong/marks.jsonl)
    python crewlong.py report

CAVEAT printed with the report: between marks nothing is seen, so an SL / trail after 15 min can't be priced; a 'hold
to X' row is a plain hold with no stop after 900 s.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as stx
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crewreplay as cr  # noqa: E402

gf = cr.gf
MARKS = (15, 20, 30, 45, 60, 90, 120, 180, 240, 360)


def base_args(o):
    return argparse.Namespace(rows=[o.rows], since=o.since, check="B4pbkQGz,DRxutXhk", missed="", size=0.5,
                              hold=900.0, sl=25.0, sl_delay=2.0, trail=25.0, arm=110.0, lag=1, entry_pos="front",
                              sell_lag=2, fee_bps=125.0, boost=17.6, decimals=6, fixed=0.0015, nobag_fee=0.0005,
                              max_trades=0, max_loss=0.0)


def entry_info(j, rec, a):
    """-> dict(res, group, bt0, val(state), path [(s, value)]) or None. Entry and pricing rebuilt exactly as
    crewreplay.replay does it (own buy found in the history for live check trades, else the rule entry)."""
    res, why = cr.replay(j, rec, a)
    if res is None:
        return None
    if res["nobag"]:
        return dict(res, group="nobag", j=j)
    st = [s for s in rec["states"] if s[1] is not None and s[2] and s[3]]
    tok, boost, f = res["tok"], res["boost"], a.fee_bps / 1e4
    if str(res.get("entry_how") or "").startswith("our own buy"):
        want = tok
        own = next(i for i in range(1, len(st)) if st[i][1] == int(j["landed_slot"])
                   and abs((st[i - 1][3] - st[i][3]) - want) <= 0.005 * want)
        e, post, dq, db = st[own - 1], st[own:], 0.0, 0.0
    else:
        e = [s for s in st if s[1] <= res["entry_slot"]][-1]
        post = [s for s in st if s[1] > e[1]]
        dq, db = a.size * (1 - f), tok
    bt0 = e[0] or (post[0][0] if post else None)
    if not bt0:
        return None
    val = lambda q, b: (q + dq + boost) * tok * (1 - f) / (max(b - db, 1e-9) + tok * (1 - f))
    path = [(0.0, val(e[2], e[3]))] + [((s[0] or bt0) - bt0, val(s[2], s[3])) for s in post]
    # as replay: the hold ends at the first state past --hold (a state with no blockTime counts as t 0, so a plain
    # s <= hold filter would let later ones back in)
    cutk = next((i for i, (s, _) in enumerate(path) if s > a.hold), len(path))
    path = path[:cutk]
    ex = res["exit"]
    group = "check" if j.get("live") else ("held" if ex.startswith("hold") else ex)
    return dict(res, group=group, bt0=bt0, val=val, path=path, j=j)


def trades(o):
    a = base_args(o)
    cands, checks, _ = cr.load(a)
    saved = {r["pool"]: r for r in gf.read_jsonl(o.paths) if r.get("states") is not None}
    out, seen = [], set()
    for r, live in [(r, True) for r in checks] + [(r, False) for r in cands]:
        j = cr.job(r, live)
        rec = saved.get(j["pool"])
        if not rec or j["pool"] in seen:
            continue
        t = entry_info(j, rec, a)
        if t:
            seen.add(j["pool"])
            out.append(t)
    return out, a, cands


def _save_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def cmd_fetch(o):
    ts, a, _ = trades(o)
    want = [g.strip() for g in o.groups.split(",") if g.strip()]
    os.makedirs(o.dir, exist_ok=True)
    rows_path = os.path.join(o.dir, "marks.jsonl")
    have = {r.get("pool") for r in gf.read_jsonl(rows_path)} if os.path.exists(rows_path) else set()
    todo, seen = [], set()
    for g in want:
        for t in ts:
            p = t["j"]["pool"] if "j" in t else None
            if t["group"] == g and p and p not in seen and t.get("bt0"):
                seen.add(p)
                todo.append(t)
    now = time.time()
    left = [t for t in todo if t["j"]["pool"] not in have]
    n_calls = sum(sum(1 for m in o.marks if t["bt0"] + m * 60 <= now) for t in left)
    by = {}
    for t in todo:
        by[t["group"]] = by.get(t["group"], 0) + 1
    print("pools %d (%s), saved %d, to fetch %d | marks %s min | %d point reads ~%d credits (10 per read), ~%d per pool"
          % (len(todo), ", ".join("%s %d" % kv for kv in by.items()), len(todo) - len(left), len(left),
             ",".join(str(m) for m in o.marks), n_calls, 10 * n_calls, 10 * n_calls / max(len(left), 1)))
    print("marks still in the future are skipped now; a rerun later adds them (--redo-future)")
    if not o.go:
        print("nothing spent: add --go")
        return
    rpc = gf.RPC(o.rps, o.max_credits if o.max_credits > 0 else 10 ** 12)
    with open(rows_path, "a") as fh:
        for t in left:
            pool, mint = t["j"]["pool"], t["j"]["mint"]
            pp = os.path.join(o.dir, "part-%s.json" % pool)
            part = json.load(open(pp)) if os.path.exists(pp) else {"marks": {}}
            try:
                for m in o.marks:
                    if str(m) in part["marks"] or t["bt0"] + m * 60 > time.time():
                        continue
                    part["marks"][str(m)] = gf.pool_point(rpc, pool, mint, int(t["bt0"] + m * 60))
                    _save_atomic(pp, part)
            except gf.CapReached:
                print("credit cap reached; rerun resumes")
                break
            except Exception as e:  # noqa: BLE001
                print("  ERR %s %s (part file kept, rerun resumes)" % (pool[:8], str(e)[:120]))
                continue
            fut = [m for m in o.marks if str(m) not in part["marks"]]
            row = {"pool": pool, "mint": mint, "bt0": t["bt0"], "marks": part["marks"], "future": fut}
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            os.remove(pp)
            print("  %s %-5s marks %d%s (run total %d credits)" % (
                (mint or "")[:8], t["group"], len(part["marks"]), "  future %s" % fut if fut else "", rpc.credits),
                flush=True)
    print("done, %d credits this run" % rpc.credits)


def _line(lab, net, S):
    n = len(net)
    if not n:
        return "  %-40s n  0" % lab
    s = sorted(net)
    return "  %-40s n %2d win %3.0f%% mean %+7.1f%% median %+7.1f%% total %+7.3f SOL  w/o best 2 %+7.3f" % (
        lab, n, 100.0 * sum(x > 0 for x in net) / n, 100 * stx.mean(net) / S, 100 * stx.median(net) / S, sum(net),
        sum(s[:-2]))


def _f(x):
    return "%.3f" % x if isinstance(x, (int, float)) else "?"


def cmd_report(o):
    ts, a, cands = trades(o)
    S, fx = a.size, a.fixed
    rows = {}
    rp = os.path.join(o.dir, "marks.jsonl")
    for r in gf.read_jsonl(rp) if os.path.exists(rp) else []:
        rows[r["pool"]] = r     # newest row per pool wins (a --redo-future rerun)
    got = [t for t in ts if t.get("j") and t["j"]["pool"] in rows]
    print("== LONGER HOLDS, bundle candidates (entry as crewreplay; 0.5 SOL; fee 125 bps; fixed %.4f SOL)" % fx)
    print("   CAVEAT: after 900 s only the marks below are seen (one pool read each): an SL or trail between marks can't "
          "be priced, and a peak between marks is missed. 'hold to X' = plain hold, no stop after 900 s.")
    if not got:
        print("no marks saved yet: fetch --go first")
        return
    ms = list(o.marks)

    def v900(t):
        p = [v for s, v in t["path"] if s <= 900]
        return p[-1] if p else None

    def vm(t, m):
        x = rows[t["j"]["pool"]]["marks"].get(str(m))
        return t["val"](x[2], x[3]) if x else None

    def peak(t):
        c = [(v, s) for s, v in t["path"] if s <= 900] + [(vm(t, m), m * 60) for m in ms if vm(t, m) is not None]
        return max(c, key=lambda x: (x[0], -x[1])) if c else (0.0, 0)

    print("\n== PER COIN (% net at 900 s from the saved path, then each mark; best = highest of path + marks)")
    print("   %-9s %-6s %8s %8s " % ("mint", "group", "live", "900s") + " ".join("%7s" % ("%dm" % m) for m in ms)
          + "   best")
    for t in got:
        vals = [vm(t, m) for m in ms]
        best = max([v for _, v in t["path"]] + [v for v in vals if v is not None])
        pc = lambda v: "%+6.0f%%" % (100 * (v - S - fx) / S) if v is not None else "    n/a"
        print("   %-9s %-6s %7.0f%% %8s " % ((t["j"]["mint"] or "")[:8], t["group"], t["pct"], pc(v900(t)))
              + " ".join(pc(v) for v in vals) + "  %s" % pc(best))

    print("\n== PEAK PER COIN seen (900 s path + marks; a peak between marks is missed), multiple of the 0.5 SOL in")
    for t in sorted(got, key=lambda t: (t["group"] != "check", -peak(t)[0])):
        pk, when = peak(t)
        print("   %-9s %-6s rts %-6s peak %5.2fx at %s" % ((t["j"]["mint"] or "")[:8], t["group"], _f(t["j"].get("rts")),
                                                     pk / S, "%.0f s" % when if when <= 900 else "%d min" % (when / 60)))

    print("\n== HOW MANY REACH 2x / 3x / 5x / 10x (value of the bag >= k x 0.5 SOL), first seen (900 s path first)")
    for k in (2, 3, 5, 10):
        hit = []
        for t in got:
            s = next((s for s, v in t["path"] if s <= 900 and v >= k * S), None)
            if s is None:
                s = next((m * 60 for m in ms if (vm(t, m) or 0) >= k * S), None)
            if s is not None:
                hit.append(s)
        print("   %2dx: %d of %d  (%s)" % (k, len(hit), len(got), ", ".join(
            "%.0fs" % s if s <= 900 else "%dm" % (s / 60) for s in sorted(hit)) or "-"))
    print("\n== DOWN 90% OR MORE at each mark (plain hold)")
    print("   " + "  ".join("%dm %d/%d" % (m, sum(1 for t in got if vm(t, m) is not None and vm(t, m) <= 0.1 * S),
                                           sum(1 for t in got if vm(t, m) is not None)) for m in ms))

    print("\n== TOTAL SOL BY HOLD (only coins with that mark saved)")
    for lab, fn in (("A plain hold from entry, no stops", None), ("B live rules to 900 s, then hold", "live")):
        print("  " + lab)
        for m in ms:
            net = []
            for t in got:
                v = vm(t, m)
                if v is None:
                    continue
                if fn == "live" and t["group"] != "held" and not (t["group"] == "check" and t["exit"].startswith("hold")):
                    net.append(t["net"])      # exited under the live rules before 900 s
                else:
                    net.append(v - S - fx)
            print(_line("   hold to %d min" % m, net, S))
        print(_line("   (live settings, same coins)", [t["net"] for t in got], S))
    print("  C split: sell HALF at the first 2x seen on the 900 s path, else at 900 s; ride the other half to the mark "
          "(no stops)")
    for m in ms:
        net = []
        for t in got:
            v = vm(t, m)
            if v is None:
                continue
            h = next((v2 for s, v2 in t["path"] if s <= 900 and v2 >= 2 * S), v900(t))
            net.append(0.5 * h + 0.5 * v - S - fx)
        print(_line("   half at 2x/15m, rest to %d min" % m, net, S))

    print("\n== BY RTS (coordinator: are the low-RTS coins the ones that run?). live = live rules as replayed; "
          "hold X = plain hold to that mark, no stops")
    bands = (("rts <= 0.05", lambda r: r is not None and r <= 0.05), ("0.05 < rts <= 0.12",
             lambda r: r is not None and 0.05 < r <= 0.12), ("rts > 0.12", lambda r: r is not None and r > 0.12),
             ("rts unknown", lambda r: r is None))
    for lab, ok in bands:
        q = [t for t in got if ok(t["j"].get("rts"))]
        if not q:
            continue
        hits = " ".join("%dx %d" % (k, sum(1 for t in q if peak(t)[0] >= k * S)) for k in (2, 3, 5, 10))
        print("  %s: n %d | peak reached %s" % (lab, len(q), hits))
        print(_line("     live", [t["net"] for t in q], S))
        for m in ms:
            net = [vm(t, m) - S - fx for t in q if vm(t, m) is not None]
            print(_line("     hold to %d min" % m, net, S))

    print("\n== ONE BAG AT A TIME: candidates a longer hold would block (all %d candidates in time order; coins held at "
          "900 s keep the bag to the mark, the rest exit as live)" % len(cands))
    held = {t["j"]["pool"] for t in ts if t.get("j") and (t["group"] == "held")}
    tex = {t["j"]["pool"]: (t.get("t_exit") or 0) for t in ts if t.get("j") and not t["j"].get("live")}
    for m in [15] + ms:
        busy, blocked, taken = 0.0, 0, 0
        for r in sorted(cands, key=lambda x: x.get("t") or 0):
            tt = r.get("t") or 0
            if tt < busy:
                blocked += 1
                continue
            taken += 1
            p = r.get("pool")
            busy = tt + (m * 60 if p in held else tex.get(p, 0)) + 5
        print("   hold %3d min: taken %d, blocked %d" % (m, taken, blocked))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("fetch", "report"))
    ap.add_argument("--rows", default="/root/ls/prev2/grad-ride.jsonl")
    ap.add_argument("--since", default="2026-12-27T19:42")
    ap.add_argument("--paths", default="crewreplay/paths.jsonl")
    ap.add_argument("--dir", default="crewlong")
    ap.add_argument("--groups", default="check,held,trail")
    ap.add_argument("--marks", default=",".join(str(m) for m in MARKS))
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--redo-future", action="store_true", help="refetch saved pools that had marks in the future")
    ap.add_argument("--rps", type=float, default=4.0)
    ap.add_argument("--max-credits", type=int, default=20000)
    o = ap.parse_args(argv)
    o.marks = [int(x) for x in o.marks.split(",") if x.strip()]
    if o.redo_future and o.cmd == "fetch":
        rp = os.path.join(o.dir, "marks.jsonl")
        if os.path.exists(rp):
            keep = [r for r in gf.read_jsonl(rp) if not r.get("future")]
            _save_atomic(rp + ".keep", keep)
            with open(rp + ".tmp", "w") as fh:
                fh.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in keep))
            os.replace(rp + ".tmp", rp)
    (cmd_fetch if o.cmd == "fetch" else cmd_report)(o)


if __name__ == "__main__":
    main()
