#!/usr/bin/env python3
"""12-22 Jerome: 'post mortem on the bundle measure. We have 40 trades now and it's not performing the way we
expected it to. Can you see if there are any rules that would have made money here and in the backtest?'

The bundle tester (grad_arm GRAD_CREW, dry) writes a garm_crew row per shred migration and, for every match that
passes its gates, a garm_crew_paper row: 0.5 SOL priced on the first readable pool state, one read after 300 s.
The backtest is gradfilter `bundled --bund-cell` (same gates, lag 1, plain 300 s hold). Read-only, stdlib, needs
gradfilter.py (or gradfilter.new) beside it.

    paper   FREE. Decision funnel (every garm_crew row since the first match, by outcome / skip reason), every paper
            trade with its live fields, summary + splits, and the backtest tester cell from --dir pools.jsonl with
            its period, so the two can be compared.
    fetch   PAID (Helius main key from env, ~150 credits per paper pool; prints the estimate and spends nothing
            without --go). Per paper pool: the migration tx, the curve's last 100 succeeded txs before it and the
            pool's first 100 txs + marks to +420 s, in pools.jsonl shape -> --live (resumes, one row per pool).
    report  FREE once fetched. A: same trade? paper % vs the backtest's own pricing of the SAME pool (lag 1, plain
            300 s), and whether the backtest would call it bundled (completing trade in the migration slot) / big
            buy. B: entry features (one function for both sets). C: rules picked on the paper trades (deciles, both
            sides), each scored on the backtest set by half; shuffled-outcome control of the whole search; then
            rules picked on backtest half 1, scored on half 2 and on paper. D: exit grid (hold x SL x trail x TP) on
            the backtest set by half and on the model path of the live pools.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _load_gf():
    """The box keeps the newest gradfilter as gradfilter.new beside an OLD gradfilter.py (no bund_info): prefer
    gradfilter.new when it exists, else gradfilter.py; refuse a copy without the functions this needs."""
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
        if all(hasattr(mod, fn) for fn in ("bund_info", "post_mig_path", "_exit_walk", "latest_rows")):
            mod.LOADED_FROM = path
            return mod
    import gradfilter as mod  # noqa: E402  (tests / repo checkout)
    if not hasattr(mod, "bund_info"):
        raise SystemExit("gradfilter beside crewpm.py has no bund_info: copy the repo's gradfilter.py as gradfilter.new")
    mod.LOADED_FROM = getattr(mod, "__file__", "?")
    return mod


gf = _load_gf()

POOL_OPEN = 85.005
LIVE_MARKS = (5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300, 420)
CREDITS_PER_POOL = 150


def _p(*a):
    print(*a, flush=True)


def _ts(t):
    return time.strftime("%m-%d %H:%M", time.gmtime(t)) if t else "?"


def _m(v):
    return "%+6.1f%%" % statistics.mean(v) if v else "    n/a"


def _md(v):
    return "%+6.1f%%" % statistics.median(v) if v else "    n/a"


def line(label, pcts, S=0.5):
    if not pcts:
        return "   %-40s n   0" % label
    return "   %-40s n %3d  mean %s  med %s  win %3.0f%%  SOL %+7.3f" % (
        label, len(pcts), _m(pcts), _md(pcts), 100 * sum(1 for x in pcts if x > 0) / len(pcts),
        sum(pcts) * S / 100)


# -- live rows --------------------------------------------------------------------------------------------------
def live_rows(paths):
    """(decisions, paper) from grad_arm rows. paper rows carry the matching garm_crew decision under 'dec'."""
    decs, paper = {}, []
    for path in paths:
        for r in gf.read_jsonl(path):
            k = r.get("kind")
            if k == "garm_crew" and r.get("curve"):
                decs.setdefault(r["curve"], r)
            elif k == "garm_crew_paper" and r.get("curve"):
                paper.append(r)
            elif k == "garm_trade" and r.get("mode") == "crew":
                r = dict(r, _armed=True)
                paper.append(r)
    out = []
    seen = set()
    for r in paper:
        if r["curve"] in seen:
            continue
        seen.add(r["curve"])
        d = decs.get(r["curve"]) or {}
        pct = r.get("paper_pct")
        if r.get("_armed"):
            pct = r.get("true_net_pct") if r.get("true_net_pct") is not None else (r.get("tp") or {}).get("last_pct")
        if pct is None:
            continue
        out.append(dict(r, dec=d, pct=float(pct), pool=d.get("pool") or r.get("pool"),
                        t_dec=d.get("t") if (d.get("t") or 0) > 1.6e9 else None))
    out.sort(key=lambda r: (r.get("t_dec") or 0, r.get("slot") or 0))
    return list(decs.values()), out


def _pin(r):
    """Net SOL already in the pool at the paper entry read = quote + boost - 85.005 (the tester's own big-buy measure)."""
    q, b = r.get("entry_quote_sol"), r.get("entry_boost_sol")
    return None if q is None or b is None else q + b - POOL_OPEN


def cmd_paper(a):
    decs, paper = live_rows(a.rows)
    if not decs:
        _p("no garm_crew rows in %s" % ", ".join(a.rows))
        return
    first = min((d.get("slot") or 0) for d in decs if d.get("match")) if any(d.get("match") for d in decs) else 0
    decs = [d for d in decs if (d.get("slot") or 0) >= first]
    why = {}
    for d in decs:
        k = d.get("skip") or "BUY"
        k = k.split(":")[0].split("(")[0].strip()
        why[k] = why.get(k, 0) + 1
    _p("== FUNNEL: %d shred migrations since the first match (slot %s); outcome / skip reason:" % (len(decs), first))
    for k, n in sorted(why.items(), key=lambda kv: -kv[1]):
        _p("   %5d  %s" % (n, k))
    _p("\n== PAPER TRADES (%d; 0.5 SOL, entry = first readable pool state, one read after 300 s, no tips / fees beyond "
       "the pool fee):" % len(paper))
    _p("   %-11s %-8s %7s  %5s %5s  %4s %6s  %3s %5s %6s %6s %6s  %s" % (
        "UTC", "mint", "pct", "rts", "top10", "buys", "bSOL", "big", "crew", "poolin", "lagr", "entlg", "in@entry"))
    for r in paper:
        d = r["dec"]
        _p("   %-11s %-8s %+6.1f%%  %5s %5s  %4s %6s  %3s %5s %6s %6s %6s  %s" % (
            _ts(r.get("t_dec")), (r.get("mint") or "")[:8], r["pct"],
            "%.2f" % d["rts"] if d.get("rts") is not None else "-",
            "%.2f" % d["top10"] if d.get("top10") is not None else "-", d.get("buys_in_slot", "-"),
            "%.2f" % (d.get("buy_sol_in_slot") or 0), d.get("big_buyers", "-"),
            "Y" if d.get("crew_hits") else "-", "%+.2f" % d["pool_in_sol"] if d.get("pool_in_sol") is not None else "-",
            d.get("pool_read_lag", "-"), r.get("entry_slots_after_mig", "-"),
            "%+.2f" % _pin(r) if _pin(r) is not None else "-"))
    pc = [r["pct"] for r in paper]
    _p("\n== PAPER SUMMARY")
    _p(line("all", pc))
    h = len(paper) // 2
    _p(line("first half (time)", pc[:h]))
    _p(line("second half (time)", pc[h:]))
    _p(line("ex worst 4", sorted(pc)[4:]))
    splits = [("crew wallet hit", lambda r: bool(r["dec"].get("crew_hits"))),
              ("curve buys in mig slot >= 2", lambda r: (r["dec"].get("buys_in_slot") or 0) >= 2),
              ("curve buy SOL in mig slot >= 3", lambda r: (r["dec"].get("buy_sol_in_slot") or 0) >= 3),
              ("big buyers (>= 2 SOL) >= 1", lambda r: (r["dec"].get("big_buyers") or 0) >= 1),
              ("migration payer bought the curve", lambda r: bool(r["dec"].get("mig_payer_bought"))),
              ("pool in at check >= 1 SOL", lambda r: (r["dec"].get("pool_in_sol") or 0) >= 1),
              ("pool in at PAPER ENTRY >= 5 SOL (backtest skips)", lambda r: _pin(r) is not None and _pin(r) >= 5),
              ("paper entry > 2 slots after the shred migration", lambda r: (r.get("entry_slots_after_mig") or 0) > 2),
              ("shred fire on (no pool check before paper)", lambda r: bool(r["dec"].get("shred_fire"))),
              ("rts <= 0.25", lambda r: (r["dec"].get("rts") or 9) <= 0.25),
              ("top10 < 0.35", lambda r: (r["dec"].get("top10") or 9) < 0.35)]
    _p("  splits (live fields; yes / no):")
    for lab, f in splits:
        yes = [r["pct"] for r in paper if f(r)]
        no = [r["pct"] for r in paper if not f(r)]
        _p(line(lab + "  YES", yes))
        _p(line(lab + "  no", no))
    if a.dir:
        _p("\n(gradfilter loaded from %s)" % gf.LOADED_FROM)
        st = study_set(a)
        if st:
            v = [x["pct"] for x in st]
            _p("\n== BACKTEST tester cell from %s (bundled, no >= %g SOL pool buy in the migration slot, rts_pre <= %.2f, "
               "top10 < %g, lag 1, plain %d s, %g SOL, fixed %.4f SOL): migrations %s .. %s UTC" % (
                   a.dir, a.big_sol, a.rts, a.top10, a.hold, a.size, a.fixed, _ts(st[0]["bt"]), _ts(st[-1]["bt"])))
            _p(line("backtest all", v, a.size))
            h = len(st) // 2
            _p(line("backtest half 1", v[:h], a.size))
            _p(line("backtest half 2", v[h:], a.size))
            _p(line("backtest ex worst 4", sorted(v)[4:], a.size))
            _p("   live paper period %s .. %s UTC" % (_ts(paper[0].get("t_dec")) if paper else "?",
                                                    _ts(paper[-1].get("t_dec")) if paper else "?"))
        backtest_splits(a, paper)


# the same yes/no splits on the backtest (free, pools.jsonl): field names map live -> backtest
BT_SPLITS = (
    ("migration payer bought the curve", "mig_payer_bought", lambda f: f["cranker_bought"] >= 1),
    ("curve buys in mig slot >= 2", "buys_in_slot", lambda f: f["slot_buyers"] >= 2),
    ("curve buy SOL in mig slot >= 3", "buy_sol_in_slot", lambda f: f["slot_buy_sol"] >= 3),
    ("pool in at entry >= 5 SOL", None, lambda f: (f["pool_in_entry"] or 0) >= 5),
    ("rts <= 0.25", None, lambda f: (f["rts"] if f["rts"] is not None else 9) <= 0.25),
    ("top10 < 0.35", None, lambda f: (f["top10"] if f["top10"] is not None else 9) < 0.35),
)


def backtest_splits(a, paper):
    """Every paper split that has a backtest twin, on BOTH time halves of the backtest. Set A = the tester cell
    (big pool buy skipped), set B = same gates WITHOUT the big-buy skip (what paper actually traded)."""
    for lab_set, st in (("A tester cell (big buy skipped)", study_set(a)),
                        ("B no big-buy skip (as paper traded)", study_set(a, skip_big=False))):
        if not st:
            continue
        h = len(st) // 2
        _p("\n== BACKTEST SPLITS, set %s, n %d (halves by migration time; SOL at %g SOL):" % (lab_set, len(st), a.size))
        for lab, _, f in BT_SPLITS:
            for yn, keep in (("YES", True), ("no", False)):
                pick = lambda xs: [x["pct"] for x in xs if bool(f(x["f"])) == keep]
                _p(line("%s  %s" % (lab, yn), pick(st), a.size))
                _p(line("     half 1", pick(st[:h]), a.size))
                _p(line("     half 2", pick(st[h:]), a.size))


def payer_sold(p, secs):
    """Did the migration payer (cranker) sell into the pool within secs of the migration? Read from the pool's first
    ~100 saved txs; None when those txs stop before mig + secs and show no sell (not covered)."""
    ck = (p.get("cranker") or "")[:12]
    mbt = p.get("mig_bt") or 0
    early = p.get("early") or []
    if not ck:
        return None
    for e in early:
        if (e[0] or 0) > mbt + secs:
            break
        if e[2] == ck and e[3] is not None and e[3] < 0:
            return True
    if early and (early[-1][0] or 0) >= mbt + secs:
        return False
    return None


def cmd_payer(a):
    """Jerome 12-22: 'migration payer bought the curve' on the backtest: tester cell yes vs no, halves, shuffle,
    with and without the >= big_sol pool-buy skip; plus whether that payer sold within the hold."""
    _p("(gradfilter loaded from %s)" % gf.LOADED_FROM)
    rnd = random.Random(7)
    for lab_set, st in (("A tester cell (>= %g SOL pool buy in mig slot skipped)" % a.big_sol, study_set(a)),
                        ("B no big-buy skip (as paper traded)", study_set(a, skip_big=False))):
        if not st:
            _p("\n== set %s: no rows" % lab_set)
            continue
        h = len(st) // 2
        miss = sum(1 for x in st if not x["p"].get("cranker"))
        _p("\n== set %s: n %d, migrations %s .. %s UTC, rows without a saved migration payer %d" % (
            lab_set, len(st), _ts(st[0]["bt"]), _ts(st[-1]["bt"]), miss))
        yes = lambda x: x["f"]["cranker_bought"] >= 1
        for part, xs in (("all", st), ("half 1", st[:h]), ("half 2", st[h:])):
            _p(line("payer bought  YES  %s" % part, [x["pct"] for x in xs if yes(x)], a.size))
            _p(line("payer bought  no   %s" % part, [x["pct"] for x in xs if not yes(x)], a.size))
        lab = [yes(x) for x in st]
        v = [x["pct"] for x in st]

        def gap(lb):
            y = [p for p, k in zip(v, lb) if k]
            n = [p for p, k in zip(v, lb) if not k]
            return (statistics.mean(y) - statistics.mean(n)) if y and n else 0.0
        g0 = gap(lab)
        sh = []
        for _ in range(a.shuffles):
            lb = lab[:]
            rnd.shuffle(lb)
            sh.append(gap(lb))
        pv = sum(1 for g in sh if g >= g0) / max(1, len(sh))
        _p("   mean gap YES - no %+.1f pts; shuffled labels (%d): p %.3f (share of shuffles with a gap >= this)" % (
            g0, a.shuffles, pv))
        _p("   did the payer SELL into the pool within %d s? (pool's first ~100 saved txs; 'unknown' = not covered)"
           % a.hold)
        for k, nm in ((True, "sold"), (False, "held"), (None, "unknown")):
            _p(line("   payer bought + %s" % nm, [x["pct"] for x in st if yes(x) and payer_sold(x["p"], a.hold) is k],
                    a.size))
        _p("   per trade (payer bought): UTC, mint, pct, payer, sold<=hold, slot buy SOL, pool in at entry")
        for x in st:
            if yes(x):
                _p("     %s %-8s %+7.1f%%  %-8s %-7s %7.2f %7s" % (
                    _ts(x["bt"]), (x["p"].get("mint") or "")[:8], x["pct"], (x["p"].get("cranker") or "")[:8],
                    {True: "sold", False: "held", None: "?"}[payer_sold(x["p"], a.hold)], x["f"]["slot_buy_sol"],
                    "%+.2f" % x["f"]["pool_in_entry"] if x["f"]["pool_in_entry"] is not None else "-"))



# -- features (one function for both sets) ------------------------------------------------------------------------
def feats(p, b, entry=None):
    """Entry features of a pool row (pools.jsonl shape) with its bund_info b. entry = (q0, boost) at the lag-1 entry
    read (from post_mig_path's seq); None -> recomputed."""
    tr = p.get("trades") or []
    w = p.get("wallets") or []
    wal = lambda r: w[r[2]] if r[2] < len(w) else ""
    ms, mbt = p.get("mig_slot"), p.get("mig_bt") or 0
    slot = [r for r in tr if r[1] == ms]
    buys = [r for r in slot if r[3] > 0]
    pre10 = [r for r in tr if r[3] > 0 and mbt - 10 <= (r[0] or 0) <= mbt and r[1] != ms]
    last60 = [r for r in tr if mbt - 60 <= (r[0] or 0) <= mbt]
    early = [e for e in p.get("early") or [] if e[4] and e[5]]
    mig_e = [e for e in early if e[1] == ms]
    pbuys = [e[3] for e in mig_e if e[3] and e[3] > 0]
    boost = p.get("boost")
    if boost is None or boost < 0 or boost > 60:
        boost = max(0.0, gf.REAL_END - (p.get("seed_sol") or 0))
    q0 = next((e[4] for e in early if e[1] is not None and e[1] >= ms + 1), None)
    ent_slot = next((e[1] for e in early if e[1] is not None and e[1] >= ms + 1), None)
    cranker = p.get("cranker") or ""
    return {
        "comp_sol": b.get("comp_sol"),
        "slot_buy_sol": round(sum(r[3] for r in buys), 4),
        "slot_buyers": len({wal(r) for r in buys}),
        "pre10_buy_sol": round(sum(r[3] for r in pre10), 4),
        "trades_60s": len(last60),
        "crew": 1.0 if b.get("crew") else 0.0,
        "cranker_bought": 1.0 if any(wal(r) == cranker for r in buys) else 0.0,
        "pool_mig_buy_sol": round(sum(pbuys), 4),
        "pool_mig_max": round(max(pbuys, default=0.0), 4),
        "pool_mig_txs": len(mig_e),
        "pool_in_entry": round(q0 + boost - POOL_OPEN, 4) if q0 is not None else None,
        "seed_sol": p.get("seed_sol"),
        "boost": round(boost, 4),
        "hour": time.gmtime(mbt).tm_hour if mbt else None,
        "entry_lag": (ent_slot - ms) if ent_slot is not None and ms is not None else None,
    }


FEATS = ("comp_sol", "slot_buy_sol", "slot_buyers", "pre10_buy_sol", "trades_60s", "crew", "cranker_bought",
         "pool_mig_buy_sol", "pool_mig_max", "pool_mig_txs", "pool_in_entry", "seed_sol", "boost", "hour",
         "entry_lag", "rts", "top10")


def model(p, a, S=None, hold=None, sl=0.0, trail=0.0, tp=0.0):
    """The backtest's own pricing (gradfilter post_mig_path, lag 1, next-read fill). Returns (pct, kind, path)."""
    S = S or a.size
    hold = hold or a.hold
    pp = gf.post_mig_path(p, S, a.fee_bps, 1)
    if not pp:
        return None
    path = pp[0]
    i, kind = gf._exit_walk(path, S, hold, sl, trail, 0.0, tp)
    if i is None:
        return None
    v = path[i][1]
    if kind != "hold" and i + 1 < len(path):
        v = path[i + 1][1]
    return (v - S - a.fixed) / S * 100, kind, path


def study_set(a, skip_big=True):
    raw = [p for p in gf.latest_rows(gf.read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    crew_pfx = [c.strip() for c in a.crew.split(",") if c.strip()]
    crew_sizes = [float(x) for x in a.crew_sizes.split(",") if x.strip()]
    out = []
    for p in raw:
        b = gf.bund_info(p, crew_pfx, crew_sizes)
        if not b or not b["bundled"]:
            continue
        if b["rts_pre"] is None or b["rts_pre"] > a.rts:
            continue
        if b["top10_pre"] is not None and b["top10_pre"] >= a.top10:
            continue
        if not (p.get("marks") or {}).get(str(a.hold)):
            continue
        big = max((e[3] for e in p.get("early") or [] if e[1] == p.get("mig_slot") and e[3] and e[3] > 0),
                  default=0.0)
        if skip_big and big >= a.big_sol:
            continue
        m = model(p, a)
        if not m:
            continue
        f = feats(p, b)
        f["rts"], f["top10"] = b["rts_pre"], b["top10_pre"]
        out.append({"p": p, "b": b, "f": f, "pct": m[0], "bt": p["mig_bt"], "big": big})
    return out


# -- fetch (paid) ---------------------------------------------------------------------------------------------------
def fetch_one(rpc, pool, curve):
    res = rpc.gtfa(pool, {"sortOrder": "asc", "filters": {"status": "succeeded"}})
    txs = (res or {}).get("data") or []
    ev = None
    for tx in txs[:10]:
        ev = gf.migration_row(tx)
        if ev and ev["pool"] == pool:
            break
        ev = None
    if not ev:
        return {"pool": pool, "curve": curve, "error": "no migrate_v2 in the pool's first txs"}
    mint, bt = ev["mint"], int(ev["bt"])
    r = rpc.gtfa(ev["curve"], {"sortOrder": "desc", "filters": {"blockTime": {"lte": bt + 1}, "status": "succeeded"}})
    rows = []
    for tx in (r or {}).get("data") or []:
        t = gf.curve_trade(tx, ev["curve"], mint)
        if t:
            rows.append([tx.get("blockTime"), tx.get("slot")] + list(t))
    rows.reverse()
    wallets, widx, trades = [], {}, []
    for x in rows:
        if x[2] not in widx:
            widx[x[2]] = len(wallets)
            wallets.append(x[2])
        trades.append([x[0], x[1], widx[x[2]], x[3], x[4], x[5]])
    early = []
    for tx in txs:
        st = gf.pool_state(tx, pool, mint)
        if not st:
            continue
        pre = gf.pool_state(tx, pool, mint, "preTokenBalances")
        d_sol = st[0] - pre[0] if pre else None
        early.append([tx.get("blockTime"), tx.get("slot"), ((gf.keys_of(tx) or [""])[0] or "")[:12],
                      round(d_sol, 6) if d_sol is not None else None, round(st[0], 6), round(st[1], 3)])
    marks = {}
    last_bt = early[-1][0] if early else bt
    for m in LIVE_MARKS:
        if bt + m <= last_bt:
            cand = [e for e in early if e[0] <= bt + m]
            if cand:
                e = cand[-1]
                marks[str(m)] = [e[0], e[1], e[4], e[5]]
                continue
        marks[str(m)] = gf.pool_point(rpc, pool, mint, bt + m)
    praw = rpc.accounts([pool]).get(pool)
    boost = int.from_bytes(praw[245:261], "little", signed=True) / 1e9 if praw and len(praw) >= 261 else None
    return {"pool": pool, "mint": mint, "curve": ev["curve"], "mig_sig": ev["sig"], "mig_slot": ev["slot"],
            "mig_bt": bt, "cranker": ev.get("cranker"), "seed_sol": ev["seed_sol"], "seed_tok": ev["seed_tok"],
            "reached_start": False, "wallets": wallets, "trades": trades, "early": early, "marks": marks,
            "boost": boost, "fetched": int(time.time())}


def cmd_fetch(a):
    _, paper = live_rows(a.rows)
    done = set(gf.latest_rows(gf.read_jsonl(a.live)).keys())
    todo = [r for r in paper if r.get("pool") and r["pool"] not in done]
    _p("paper trades %d, with a pool %d, fetched %d, to fetch %d; estimate ~%d credits (cap %d)" % (
        len(paper), sum(1 for r in paper if r.get("pool")), len(done), len(todo), len(todo) * CREDITS_PER_POOL,
        a.max_credits))
    if not a.go:
        _p("nothing spent: add --go to fetch")
        return
    os.makedirs(os.path.dirname(os.path.abspath(a.live)), exist_ok=True)
    rpc = gf.RPC(a.rps, a.max_credits)
    n = 0
    with open(a.live, "a") as fh:
        for r in todo:
            if rpc.credits + 300 > a.max_credits:
                _p("credit cap reached; rerun with a higher --max-credits to continue")
                break
            try:
                rec = fetch_one(rpc, r["pool"], r["curve"])
            except gf.CapReached:
                _p("credit cap reached")
                break
            except Exception as exc:  # noqa: BLE001
                _p("  ERR %s %s" % (r["pool"][:8], str(exc)[:120]))
                continue
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            fh.flush()
            n += 1
            _p("  %s %s trades %d early %d marks %d/%d credits %d" % (
                r["pool"][:8], rec.get("error") or "ok", len(rec.get("trades") or []), len(rec.get("early") or []),
                sum(1 for v in (rec.get("marks") or {}).values() if v), len(LIVE_MARKS), rpc.credits))
    _p("done: %d pools, %d credits" % (n, rpc.credits))


# -- report ---------------------------------------------------------------------------------------------------------
def _cuts(vals):
    v = sorted(x for x in vals if x is not None)
    if len(v) < 5:
        return []
    return sorted({v[int(q * (len(v) - 1))] for q in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)})


def _keep(f, rule):
    k, op, c = rule
    x = f.get(k)
    if x is None:
        return False
    return x >= c if op == ">=" else x <= c


def _search(rows, min_n):
    """Every decile keep-rule on rows [(f, pct)] -> list of (rule, n kept, kept mean, kept SOL-equivalent sum %)."""
    out = []
    for k in FEATS:
        for c in _cuts([f.get(k) for f, _ in rows]):
            for op in (">=", "<="):
                kept = [y for f, y in rows if _keep(f, (k, op, c))]
                if min_n <= len(kept) < len(rows):
                    out.append(((k, op, c), len(kept), statistics.mean(kept), sum(kept)))
    return out


def _fr(rule):
    return "%s %s %g" % rule


def cmd_report(a):
    _, paper = live_rows(a.rows)
    live = gf.latest_rows(gf.read_jsonl(a.live))
    crew_pfx = [c.strip() for c in a.crew.split(",") if c.strip()]
    crew_sizes = [float(x) for x in a.crew_sizes.split(",") if x.strip()]
    st = study_set(a)
    _p("== A. SAME TRADE? paper %% vs the backtest's pricing of the SAME pool (lag 1, plain %d s, %g SOL, fixed %.4f "
       "SOL), and the backtest's own labels" % (a.hold, a.size, a.fixed))
    _p("   rts / top10 gates: the live tracker's values (full curve history; every paper trade passed them). The "
       "fetch reads only the curve's last txs, so the backtest's own rts / top10 can't be recomputed here.")
    _p("   payer: chain = the successful migrate_v2's payer + did it buy the curve in the migration slot (successful "
       "txs); live = the shred migration payer + grad_arm's mig_payer_bought (forwarded curve buys, may be failed txs)")
    _p("   %-8s %7s %7s %6s  %-7s %6s %5s %6s %7s  %-8s %-3s %-8s %-3s %-4s %s" % (
        "mint", "paper", "model", "diff", "bundled", "compS", "big", "entlag", "poolin", "chainpay", "bgt",
        "livepay", "bgt", "bt?", "note"))
    lv, diffs, cls, pay = [], [], {}, {}
    for r in paper:
        p = live.get(r.get("pool") or "")
        if not p or p.get("error"):
            _p("   %-8s %+6.1f%%  (not fetched%s)" % ((r.get("mint") or "")[:8], r["pct"],
                                                    ": " + p["error"] if p and p.get("error") else ""))
            continue
        b = gf.bund_info(p, crew_pfx, crew_sizes) or {}
        m = model(p, a)
        f = feats(p, b)
        d = r["dec"]
        f["rts"], f["top10"] = d.get("rts"), d.get("top10")
        big = f["pool_mig_max"] >= a.big_sol
        bund = b.get("bundled")
        c = "bundled" if bund else ("not bundled" if b else "no completion in last 100 curve txs")
        if big:
            c += " + big buy"
        cls.setdefault(c, []).append(r["pct"])
        note = []
        if m and abs(m[0] - r["pct"]) > 10:
            note.append("model off by > 10 pts")
        if not bund:
            note.append("backtest would NOT trade (not bundled)")
        if big:
            note.append("backtest would NOT trade (big buy)")
        cpay = (p.get("cranker") or "")[:8]
        lpay = (d.get("mig_payer") or "")[:8]
        cb, lb = bool(f["cranker_bought"]), bool(d.get("mig_payer_bought"))
        takes = bool(bund) and not big
        if lpay and cpay and lpay != cpay:
            note.append("live payer != chain payer (failed attempt?)")
        pay.setdefault((lb, cb), []).append(r["pct"])
        _p("   %-8s %+6.1f%% %7s %6s  %-7s %6s %5s %6s %7s  %-8s %-3s %-8s %-3s %-4s %s" % (
            (r.get("mint") or "")[:8], r["pct"], "%+6.1f%%" % m[0] if m else "n/a",
            "%+5.1f" % (r["pct"] - m[0]) if m else "", "yes" if bund else "NO", "%.2f" % (b.get("comp_sol") or 0),
            "%.1f" % f["pool_mig_max"], f["entry_lag"], f["pool_in_entry"], cpay or "?", "Y" if cb else "n",
            lpay or "?", "Y" if lb else "n", "YES" if takes else "no", "; ".join(note)))
        if m:
            diffs.append(r["pct"] - m[0])
            lv.append({"p": p, "f": f, "pct": r["pct"], "model": m[0], "path": m[2], "bund": bund, "big": big})
    if not lv:
        _p("   no fetched live pools: run `fetch --go` first")
    else:
        _p("\n   model vs paper on %d pools: paper mean %s, model mean %s, mean diff %+.1f pts, median diff %+.1f pts" % (
            len(lv), _m([x["pct"] for x in lv]), _m([x["model"] for x in lv]), statistics.mean(diffs),
            statistics.median(diffs)))
        _p("   by the backtest's own label (paper %):")
        for k, v in sorted(cls.items()):
            _p(line(k, v))
        _p("   payer bought the curve, live field vs chain (paper %):")
        for (lb, cb), v in sorted(pay.items()):
            _p(line("live %s / chain %s" % ("YES" if lb else "no", "YES" if cb else "no"), v))
        same = [x for x in lv if x["bund"] and not x["big"]]
        _p(line("paper, only pools the backtest would trade", [x["pct"] for x in same]))
        _p(line("model, same pools", [x["model"] for x in same]))
    if st:
        v = [x["pct"] for x in st]
        h = len(st) // 2
        _p("\n   BACKTEST tester cell (%s .. %s UTC):" % (_ts(st[0]["bt"]), _ts(st[-1]["bt"])))
        _p(line("backtest all", v, a.size))
        _p(line("backtest half 1", v[:h], a.size))
        _p(line("backtest half 2", v[h:], a.size))
        fl = lambda k: [x["f"].get(k) for x in st if x["f"].get(k) is not None]
        fp = lambda k: [x["f"].get(k) for x in lv if x["f"].get(k) is not None]
        _p("\n== B. ENTRY FEATURES, median backtest vs live paper pools (a shift = a different market or universe):")
        for k in FEATS:
            _p("   %-18s backtest %8s   live %8s" % (
                k, "%.3g" % statistics.median(fl(k)) if fl(k) else "-", "%.3g" % statistics.median(fp(k)) if fp(k) else "-"))
    if not st or not lv:
        return
    h = len(st) // 2
    s1, s2 = st[:h], st[h:]
    P = [(x["f"], x["pct"]) for x in lv]
    B1 = [(x["f"], x["pct"]) for x in s1]
    B2 = [(x["f"], x["pct"]) for x in s2]
    base_p, base1, base2 = statistics.mean(y for _, y in P), statistics.mean(y for _, y in B1), \
        statistics.mean(y for _, y in B2)

    def score(rows, rule):
        k = [y for f, y in rows if _keep(f, rule)]
        return (len(k), statistics.mean(k) if k else None, sum(k) * a.size / 100)

    res = _search(P, a.min_n)
    _p("\n== C1. RULES PICKED ON THE PAPER TRADES (%d rules tried: %d features x decile cuts x keep >= / keep <=, kept "
       "n >= %d). Bar to 'hold in both': paper kept mean > 0 and > paper base %+.1f%%, AND backtest half 1 and half 2 "
       "kept mean > 0 and > their bases %+.1f%% / %+.1f%%." % (len(res), len(FEATS), a.min_n, base_p, base1, base2))
    res.sort(key=lambda x: -x[3])
    _p("   %-28s %-26s %-26s %-26s %s" % ("rule (keep)", "paper n / mean / SOL", "bt h1 n / mean / SOL",
                                         "bt h2 n / mean / SOL", "both?"))
    both = []
    for rule, n, mean, tot in res:
        r1, r2 = score(B1, rule), score(B2, rule)
        ok = (mean > 0 and mean > base_p and r1[1] is not None and r2[1] is not None and r1[1] > max(0, base1)
              and r2[1] > max(0, base2))
        if ok:
            both.append((rule, n, mean, r1, r2))
    fmt = lambda s: "%3d %7s %+7.3f" % (s[0], "%+6.1f%%" % s[1] if s[1] is not None else "n/a", s[2])
    for rule, n, mean, tot in res[:a.top]:
        r1, r2 = score(B1, rule), score(B2, rule)
        _p("   %-28s %-26s %-26s %-26s %s" % (_fr(rule), fmt((n, mean, tot * a.size / 100)), fmt(r1), fmt(r2),
                                             "YES" if any(b[0] == rule for b in both) else "-"))
    _p("   rules passing the both-sets bar: %d of %d" % (len(both), len(res)))
    for rule, n, mean, r1, r2 in both[:a.top]:
        _p("     %-28s paper %s | bt h1 %s | bt h2 %s" % (_fr(rule), fmt((n, mean, n * mean * a.size / 100)),
                                                         fmt(r1), fmt(r2)))
    rng = random.Random(7)
    real_best = max((x[3] for x in res), default=0) - sum(y for _, y in P)
    beats, nb = 0, 0
    real_both = len(both)
    for _ in range(a.shuffles):
        ys = [y for _, y in P]
        rng.shuffle(ys)
        Ps = [(f, y) for (f, _), y in zip(P, ys)]
        rs = _search(Ps, a.min_n)
        b_ = max((x[3] for x in rs), default=0) - sum(ys)
        beats += b_ >= real_best
        nb += sum(1 for rule, n, mean, tot in rs if mean > 0 and mean > base_p
                  and (lambda r1, r2: r1[1] is not None and r2[1] is not None and r1[1] > max(0, base1)
                       and r2[1] > max(0, base2))(score(B1, rule), score(B2, rule)))
    _p("   SHUFFLE (paper outcomes permuted x%d): best paper rule gain beaten or matched in %d (p %.2f); rules passing "
       "the both-sets bar per shuffle %.1f vs real %d" % (a.shuffles, beats, beats / max(a.shuffles, 1),
                                                          nb / max(a.shuffles, 1), real_both))
    res_b = _search(B1, a.min_n)
    res_b = [x for x in res_b if x[2] > max(0, base1)]
    res_b.sort(key=lambda x: -x[3])
    _p("\n== C2. RULES PICKED ON BACKTEST HALF 1 (%d tried, top %d by kept total), scored on half 2 and on paper:" % (
        len(_search(B1, a.min_n)), a.top))
    for rule, n, mean, tot in res_b[:a.top]:
        r2, rp = score(B2, rule), score(P, rule)
        _p("   %-28s h1 %s | h2 %s | paper %s" % (_fr(rule), fmt((n, mean, tot * a.size / 100)), fmt(r2), fmt(rp)))
    _p("\n== D. EXIT GRID (no entry rule). Backtest by half + the backtest's pricing of the live pools (model, n %d; "
       "the paper itself has one read at 300 s, so exits can only be priced on the model path):" % len(lv))
    cells = []
    for hold in (30, 60, 120, 180, 300):
        for sl in (0, 15, 30):
            for tr in (0, 15, 30):
                for tp in (0, 20, 50):
                    g = lambda xs: [m[0] for m in (model(x["p"], a, hold=hold, sl=sl, trail=tr, tp=tp) for x in xs) if m]
                    v1, v2, vl = g(s1), g(s2), g(lv)
                    if v1 and v2 and vl:
                        cells.append(((hold, sl, tr, tp), statistics.mean(v1), statistics.mean(v2),
                                      statistics.mean(vl), len(v1), len(v2), len(vl)))
    cells.sort(key=lambda c: -min(c[1], c[2], c[3]))
    _p("   %d cells; sorted by the worst of (h1, h2, live model):" % len(cells))
    _p("   %-5s %-4s %-5s %-4s  %8s %8s %8s" % ("hold", "SL", "trail", "TP", "bt h1", "bt h2", "live mdl"))
    for c in cells[:a.top]:
        _p("   %-5d %-4s %-5s %-4s  %+7.1f%% %+7.1f%% %+7.1f%%" % (c[0][0], c[0][1] or "-", c[0][2] or "-",
                                                                  c[0][3] or "-", c[1], c[2], c[3]))
    tester = next((c for c in cells if c[0] == (a.hold, 0, 0, 0)), None)
    if tester:
        _p("   tester now (%d s plain):  %+7.1f%% %+7.1f%% %+7.1f%%" % (a.hold, tester[1], tester[2], tester[3]))
    _p("   cells positive in all three: %d of %d" % (sum(1 for c in cells if min(c[1], c[2], c[3]) > 0), len(cells)))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("paper", "fetch", "report", "payer"))
    ap.add_argument("--rows", action="append", default=None, help="grad_arm rows (repeatable); default "
                    "/root/ls/prev2/grad-ride.jsonl")
    ap.add_argument("--dir", default="d", help="gradfilter data dir (pools.jsonl)")
    ap.add_argument("--live", default="crewpm/live.jsonl", help="fetched live pools")
    ap.add_argument("--go", action="store_true", help="fetch: spend credits")
    ap.add_argument("--max-credits", type=int, default=10000)
    ap.add_argument("--rps", type=float, default=6.0)
    ap.add_argument("--size", type=float, default=0.5)
    ap.add_argument("--hold", type=int, default=300)
    ap.add_argument("--rts", type=float, default=0.35)
    ap.add_argument("--top10", type=float, default=0.5)
    ap.add_argument("--big-sol", type=float, default=5.0)
    ap.add_argument("--fee-bps", type=float, default=125.0)
    ap.add_argument("--fixed", type=float, default=0.004)
    ap.add_argument("--crew", default="81miJpcp,AoYJAEAr,DnbG8GxY")
    ap.add_argument("--crew-sizes", default="2.986,3.484,3.583,4.777")
    ap.add_argument("--min-n", type=int, default=10)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--shuffles", type=int, default=200)
    a = ap.parse_args(argv)
    a.rows = a.rows or ["/root/ls/prev2/grad-ride.jsonl"]
    {"paper": cmd_paper, "fetch": cmd_fetch, "report": cmd_report, "payer": cmd_payer}[a.cmd](a)


if __name__ == "__main__":
    main()
