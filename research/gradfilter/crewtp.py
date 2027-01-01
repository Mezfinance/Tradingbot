#!/usr/bin/env python3
"""01-01 Jerome (bundle trader live, overnight +100% then a runner that peaked ~10x): 'can we capture more of the move
with a longer backstop hold? even 3x would make us net positive at a 30% win rate'. crewlong.py only read the pool at a
few marks after 900 s; this script gets the FULL price path after 900 s and scores TP x backstop on it.

Rules scored (everything else as live / crewreplay.replay: entry, pricing, 2-slot sell lag, fixed cost):
    TP      sell once the bag is worth >= k x the 0.5 SOL in: k = 2.5 / 3 / 4 / 5 (none = no TP)
    back    backstop hold 15 / 20 / 30 / 45 / 60 min after entry
    SL      25 % from +2 s as live; after 900 s ON or OFF
    trail   live (25 % off the peak once +110 %) or OFF (the trail sold ADzS8EyQ at +57 % before it ran to 12.7x)
Live now = TP none, back 15 min, SL on, trail live. First report line = CHECK that this equals crewreplay.replay on
every trade.

Trades: the crewreplay candidates (crewreplay/paths.jsonl), the 2 live winners (--check), and every live bundle trade
since --live-since (default 2027-01-01T04:00, the wait-rule run; --pools adds more by pool address).

    fetch   PAID (Helius key from env). Without --go: which pools need more prices for which rules, and a credit
            estimate per pool (the pool's own credits-per-second in its saved crewreplay path x the seconds still
            needed; the end is 60 min, or the first crewlong mark where the coin was down >= 90 %). --go: pages the
            pool's history (getTransactionsForAddress, asc, 100 txs / 10 credits) from the end of the saved path
            (from the migration for pools with none) and stops once every rule has its exit in the path, or the coin
            is dead (last 20 prices <= -90 % after 900 s), or 60 min + 30 s. Checkpoint after every page
            (crewtp/part-<pool>.json), finished pools appended to crewtp/ext.jsonl, a rerun skips them.
            --no-trail-off skips pools needed only for trail-off rules (the trail exits).
    report  FREE.

Run in /root/ls/gradfilter next to crewreplay.py (and crewlong.py for the estimate).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics as stx
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crewreplay as cr  # noqa: E402

gf = cr.gf
TPS = (0, 2.5, 3, 4, 5)
BACKS = (15, 20, 30, 45, 60)
MODES = ((True, True), (True, False), (False, True), (False, False))   # (trail live?, SL after 900 s?)
DEAD = 0.10           # bag worth <= 10 % of the 0.5 SOL = dead
DEAD_N = 20


def base_args(o):
    return argparse.Namespace(rows=[o.rows], since=o.since, check=o.check, missed="", size=0.5, hold=900.0, sl=25.0,
                              sl_delay=2.0, trail=25.0, arm=110.0, lag=1, entry_pos="front", sell_lag=2,
                              fee_bps=125.0, boost=17.6, decimals=6, fixed=0.0015, nobag_fee=0.0005, max_trades=0, slip_bps=getattr(o, "slip_bps", 3000),
                              max_loss=0.0)


def cells():
    for tr, sla in MODES:
        for k in TPS:
            for b in BACKS:
                yield (k, b, sla, tr)


LIVE = (0, 15, True, True)


def cname(c):
    return "TP %-4s back %2d min, SL after 900 s %-3s, trail %s" % (
        ("%gx" % c[0]) if c[0] else "none", c[1], "on" if c[2] else "off", "live" if c[3] else "off")


# -- trades ----------------------------------------------------------------------------------------------------------
def live_rows(o):
    since = cr.since_ts(o.live_since)
    want = [p.strip() for p in (o.pools or "").split(",") if p.strip()]
    out, seen = [], set()
    for r in gf.read_jsonl(o.rows):
        if r.get("kind") != "garm_trade" or not r.get("crew") or not r.get("pool"):
            continue
        if (r.get("t") or 0) >= since or any(r["pool"].startswith(w) for w in want):
            if r["pool"] not in seen:
                seen.add(r["pool"])
                out.append(r)
    return sorted(out, key=lambda x: x.get("t") or 0)


def merged(base, ext):
    """Saved crewreplay states + the extension (states after the last saved slot)."""
    if not ext:
        return base
    st = list((base or {}).get("states") or [])
    last = st[-1][1] if st else -1
    st += [s for s in ext.get("states") or [] if s[1] is not None and s[1] > last]
    rec = {"states": st, "ext_done": ext.get("done")}
    return rec                      # no 'cut': the extension carries on past where crewreplay stopped


def value_path(j, rec, a):
    """-> (t, None) or (None, why). t: res (replay at live settings), V / T / L (bag value, s after entry, slot) on
    every state from the entry on, built exactly as crewreplay.replay prices them."""
    if j.get("force_nobag"):
        # a live bundle buy that landed with no bag (e.g. 6040): the fee is the whole result under every rule
        res = {"nobag": True, "net": -a.nobag_fee, "pct": -a.nobag_fee / a.size * 100, "exit": "no bag"}
        return dict(j, res=res, nobag=True, base=res["net"], final=True, done="no bag"), None
    res, why = cr.replay(j, rec, a)
    if res is None:
        return None, why
    t = dict(j, res=res, nobag=res["nobag"], base=res["net"])
    if res["nobag"]:
        return t, None
    st = [s for s in rec["states"] if s[1] is not None and s[2] and s[3]]
    tok, boost, f, S = res["tok"], res["boost"], a.fee_bps / 1e4, a.size
    if str(res.get("entry_how") or "").startswith("our own buy"):
        own = next(i for i in range(1, len(st)) if st[i][1] == int(j["landed_slot"])
                   and abs((st[i - 1][3] - st[i][3]) - tok) <= 0.005 * tok)
        e, post, dq, db = st[own - 1], st[own:], 0.0, 0.0
    else:
        e = [s for s in st if s[1] <= res["entry_slot"]][-1]
        post = [s for s in st if s[1] > e[1]]
        dq, db = S * (1 - f), tok
    bt0 = e[0] or (post[0][0] if post else None)
    V, T, L = [], [], []
    for n, s in enumerate([e] + post):
        V.append((s[2] + dq + boost) * tok * (1 - f) / (max(s[3] - db, 1e-9) + tok * (1 - f)))
        T.append(0.0 if n == 0 else (s[0] or bt0) - bt0)
        L.append(s[1])
    # SOL the market put into the pool between the migration and our entry (what the min_out guard reacts to)
    t["ahead"] = e[2] - st[0][2]
    # tokens we got vs what the seed (migration) state gives = what grad_arm's min_out compares
    q0, b0 = st[0][2] + boost, st[0][3]
    t["fill_ratio"] = tok / (b0 * S * (1 - f) / (q0 + S * (1 - f)))
    t.update(V=V, T=T, L=L, N=len(V), bt0=bt0, cut=bool(rec.get("cut")), final=bool(rec.get("ext_done")),
             done=rec.get("ext_done"), val=lambda q, b: (q + dq + boost) * tok * (1 - f) / (max(b - db, 1e-9) + tok * (1 - f)))
    return t, None


GUARD_LIMITS = (5, 10, 15, 20, 0)      # GRAD_CREW_BIG_SOL values to score (0 = guard off)


def guard_ratio(L, a, q0=85.005, b0=206.9e6):
    """grad_arm min_out / expected tokens at GRAD_CREW_BIG_SOL = L (crew_big_guard on the seed state), floored by
    GRAD_CREW_SLIP_BPS (--slip-bps, live 3000)."""
    f, S = a.fee_bps / 1e4, a.size
    floor = 1 - a.slip_bps / 1e4
    if not L:
        return floor

    def out(q, b, x):
        x *= (1 - f)
        return b * x / (q + x)
    g = out(q0, b0, L)
    return max(floor, out(q0 + L * (1 - f), b0 - g, S) / out(q0, b0, S))


def sim(t, c, a):
    """-> (net SOL, exit kind, exit s) or None = needs prices past the saved path."""
    if t["nobag"]:
        return -a.nobag_fee, "no bag", 0.0
    k, back, sla, trail = c
    back_s = back * 60.0
    V, T, L, N, S = t["V"], t["T"], t["L"], t["N"], a.size
    peak, armed, trip, last = 0.0, False, None, 0
    for i in range(N):
        if T[i] > back_s:
            break
        last = i
        if a.sl and T[i] >= a.sl_delay and (sla or T[i] <= a.hold) and V[i] <= S * (1 - a.sl / 100.0):
            trip = (i, "sl")
            break
        if trail and armed and V[i] <= peak * (1 - a.trail / 100.0):
            trip = (i, "trail")
            break
        if k and V[i] >= k * S:
            trip = (i, "tp")
            break
        if V[i] > peak:
            peak = V[i]
        if not armed and peak >= S * (1 + a.arm / 100.0):
            armed = True
    if trip:
        i, kind = trip
        m = next((m for m in range(i, N) if L[m] >= L[i] + a.sell_lag), None)
        if m is None:
            if not t["final"]:
                return None
            m = N - 1
        return V[m] - S - a.fixed, kind, T[i]
    if T[N - 1] < back_s:
        # the path ends before the backstop: fine when the extension finished (dead / quiet / 60 min), or inside 900 s
        # on an uncut crewreplay path (replay uses the last state there: pool quiet)
        if not (t["final"] or (not t["cut"] and back_s <= a.hold)):
            return None
        return V[last] - S - a.fixed, ("dead" if t.get("done") == "dead" else "hold (last state)"), T[last]
    return V[last] - S - a.fixed, "hold", min(back_s, T[last])


def dead_now(t, a):
    V, T = t["V"], t["T"]
    if t["N"] < DEAD_N or T[-1] <= a.hold:
        return False
    return all(v <= DEAD * a.size for v in V[-DEAD_N:])


def load_all(o):
    a = base_args(o)
    cands, checks, _ = cr.load(a)
    saved = {r["pool"]: r for r in gf.read_jsonl(o.paths) if r.get("states") is not None}
    ext = {}
    ep = os.path.join(o.dir, "ext.jsonl")
    for r in gf.read_jsonl(ep) if os.path.exists(ep) else []:
        ext[r["pool"]] = r
    items, seen = [], set()
    for r, grp in [(r, "check") for r in checks] + [(r, "live") for r in live_rows(o)] + [(r, "cand") for r in cands]:
        live = grp != "cand"
        j = cr.job(r, live)
        if not j["pool"] or j["pool"] in seen or not j["mint"] or not j["mig_slot"]:
            continue
        seen.add(j["pool"])
        j["kind"], j["row"] = grp, r
        if grp == "live" and not (r.get("tokens") or 0):
            j["force_nobag"] = True
        items.append((j, saved.get(j["pool"]), ext.get(j["pool"])))
    # 01-01 coordinator: the buys the min_out guard refused (no bag: >= ~5 SOL went in ahead of us), priced as if
    # the guard were off, at the rule entry (front of migration + 1 = where our buy lands). Kept apart from totals.
    for j, base, ext in list(items):
        nob = bool(j.get("force_nobag"))
        if not nob and j["kind"] == "cand" and base:
            r0 = cr.replay(j, base, a)[0]
            nob = bool(r0 and r0.get("nobag"))
        if nob:
            # 01-01 ~20:30: why it had no bag. live: the landing error (6040 = the min_out guard, 3012 = pool not
            # created yet: no guard setting changes that one); replay: crewreplay's min_out check on the row
            err = nobag_err(j["row"]) if j.get("force_nobag") else "replay min_out"
            g = dict(j, kind="guard", of=j["kind"], min_out=None, live=False, tokens_live=None, landed_slot=None,
                     force_nobag=False, nobag_err=err, guard_cause=(err in ("6040", "replay min_out")))
            items.append((g, base, ext))
    return a, items


def nobag_err(r):
    """Landing error of a live no-bag row as the pump code ('6040', '3012', ...) or a short text."""
    e = r.get("landed_err")
    if not e:
        return "none logged"
    try:
        i, c = e.get("InstructionError")
        return str(c.get("Custom", c)) if isinstance(c, dict) else str(c)
    except Exception:  # noqa: BLE001
        return str(e)[:30]


def group_of(j, t0):
    if j["kind"] == "guard":
        return "guard"
    if j["kind"] != "cand":
        return j["kind"]
    if t0 is None:
        return "?"
    if t0["nobag"]:
        return "nobag"
    ex = t0["res"]["exit"]
    return "held" if ex.startswith("hold") else ex


# -- fetch -----------------------------------------------------------------------------------------------------------
def _save_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def needs(j, base, a, no_trail_off=False):
    """Which rules can't be priced on the saved path: (set of cells, state of the check)."""
    if j.get("force_nobag"):
        return set(), None
    if not base:
        return set(cells()), "no saved path"
    t, why = value_path(j, base, a)
    if t is None:
        return set(), why
    out = set()
    for c in cells():
        if no_trail_off and not c[3]:
            continue
        if sim(t, c, a) is None:
            out.add(c)
    return out, None


def est_end(t, marks, a):
    """Seconds after entry where the fetch likely stops: the first crewlong mark down >= 90 %, else 60 min."""
    if t and marks and t.get("val"):
        for m in sorted(int(x) for x in marks):
            s = marks.get(str(m))
            if s and t["val"](s[2], s[3]) <= DEAD * a.size:
                return m * 60.0
    return max(BACKS) * 60.0 + 30


def cmd_fetch(o):
    a, items = load_all(o)
    marks = {}
    mp = os.path.join(o.marks_dir, "marks.jsonl")
    for r in gf.read_jsonl(mp) if os.path.exists(mp) else []:
        marks[r["pool"]] = r.get("marks") or {}
    os.makedirs(o.dir, exist_ok=True)
    rates, plan = [], []
    for j, base, ext in items:
        if base and base.get("credits") and base.get("states"):
            st = [s for s in base["states"] if s[0]]
            span = (st[-1][0] - st[0][0]) if len(st) > 1 else 0
            if span > 60:
                rates.append(base["credits"] / span)
    rate0 = stx.median(rates) if rates else 2.0
    for j, base, ext in items:
        t0 = value_path(j, base, a)[0] if base or j.get("force_nobag") else None
        grp = group_of(j, t0)
        need, why = needs(j, base, a, o.no_trail_off)
        if not need:
            continue
        only_trail_off = all(not c[3] for c in need)
        cover = t0["T"][-1] if t0 and not t0["nobag"] else 0.0
        st = [s for s in (base or {}).get("states") or [] if s[0]]
        span = (st[-1][0] - st[0][0]) if len(st) > 1 else 0
        rate = base["credits"] / span if base and base.get("credits") and span > 60 else rate0
        end = min(est_end(t0, marks.get(j["pool"]), a), o.upto_min * 60.0 + 30)
        gap = max(0.0, min(a.hold, end) - cover) * rate if only_trail_off else 0.0
        after = max(0.0, end - max(cover, a.hold if only_trail_off else cover)) * rate
        plan.append(dict(j=j, base=base, ext=ext, grp=grp, only_trail_off=only_trail_off, cover=cover, end=end,
                         gap=gap, est=gap + after if only_trail_off else max(0.0, end - cover) * rate, rate=rate))
    byp = {}
    for p in plan:
        q = byp.get(p["j"]["pool"])
        if q is None or (q["only_trail_off"] and not p["only_trail_off"]) or p["est"] > q["est"]:
            byp[p["j"]["pool"]] = p
    plan = list(byp.values())
    if o.only:
        plan = [p for p in plan if p["grp"] in o.only.split(",")]
    todo = [p for p in plan if not p["ext"]]
    print("== crewtp fetch: %d trades, %d need prices past the saved path (%d already fetched), %d to fetch" % (
        len(items), len(plan), len(plan) - len(todo), len(todo)))
    print("   estimate = the pool's own credits per second in its crewreplay path (median %.1f/s for pools with none) x "
          "seconds still needed (to the first crewlong mark down >= 90 %%, else 60 min). Trading slows after the first "
          "minutes, so this is the high end." % rate0)
    tot = {}
    for p in todo:
        key = "trail exits (trail-off rules only)" if p["only_trail_off"] else p["grp"]
        tot[key] = tot.get(key, 0.0) + p["est"]
        print("   %-8s %-6s %s saved to %4.0f s, likely end %4.0f s, %5.1f credits/s -> ~%6.0f credits%s" % (
            (p["j"]["mint"] or "")[:8], p["grp"], (p["j"]["pool"] or "")[:8], p["cover"], p["end"], p["rate"], p["est"],
            ("  (of which %.0f = the gap from its trail exit to 900 s)" % p["gap"]) if p["only_trail_off"] else ""))
    for k, v in sorted(tot.items(), key=lambda kv: -kv[1]):
        print("   total %-38s ~%7.0f credits" % (k, v))
    print("   ALL ~%.0f credits%s" % (sum(tot.values()), "" if o.no_trail_off else
                                      "  (--no-trail-off drops the trail exits)"))
    if not o.go:
        print("nothing spent: add --go")
        return
    rpc = gf.RPC(o.rps, o.max_credits if o.max_credits > 0 else 10 ** 12)
    ep = os.path.join(o.dir, "ext.jsonl")
    with open(ep, "a") as fh:
        for p in todo:
            try:
                row = fetch_one(rpc, p, a, o)
            except gf.CapReached:
                print("credit cap reached; rerun the same command to continue (part files resume)")
                break
            except Exception as e:  # noqa: BLE001
                print("  ERR %s %s (part file kept, rerun resumes)" % ((p["j"]["pool"] or "")[:8], str(e)[:160]))
                continue
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            try:
                os.remove(os.path.join(o.dir, "part-%s.json" % p["j"]["pool"]))
            except OSError:
                pass
            print("  %s %-6s +%d states, %d pages, %d credits, stop: %s (run total %d)" % (
                (p["j"]["mint"] or "")[:8], p["grp"], len(row["states"]), row["pages"], row["credits"], row["done"],
                rpc.credits), flush=True)
    print("done, %d credits this run" % rpc.credits)


def fetch_one(rpc, p, a, o):
    j, base = p["j"], p["base"]
    pool, mint = j["pool"], j["mint"]
    pp = os.path.join(o.dir, "part-%s.json" % pool)
    part = json.load(open(pp)) if os.path.exists(pp) else {}
    states, tok = part.get("states") or [], part.get("tok")
    pages, spent = part.get("pages") or 0, part.get("credits") or 0
    if part:
        print("  %s resuming at page %d (%d states)" % (pool[:8], pages, len(states)))
    bst = (base or {}).get("states") or []
    last = bst[-1][1] if bst else None
    entry_slot = int(j["mig_slot"]) + 1
    done = None
    while not done:
        flt = {"status": "succeeded"}
        if last is not None:
            flt["slot"] = {"gte": int(last) + 1}
        elif j.get("t"):
            flt["blockTime"] = {"gte": int(j["t"]) - 10}
        else:
            flt["slot"] = {"gte": entry_slot - 4}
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
            s = gf.pool_state(tx, pool, mint)
            bt, sl = tx.get("blockTime"), tx.get("slot")
            if s and sl is not None and (last is not None or sl >= entry_slot - 4):
                states.append([bt, sl, round(s[0], 9), round(s[1], 6)])
        tok = res.get("paginationToken")
        if not data or not tok:
            done = "end of history"
        elif pages % 5 == 0 or len(data) < 100:
            done = stop_reason(j, base, states, a, o)
        _save_atomic(pp, {"pool": pool, "tok": tok, "states": states, "pages": pages, "credits": spent,
                          "done": done})
        if pages % 50 == 0:
            print("    %s page %d, %d states, %d credits so far" % (pool[:8], pages, len(states), spent), flush=True)
    return {"pool": pool, "mint": mint, "states": states, "pages": pages, "credits": spent, "done": done,
            "from_slot": (last + 1) if last is not None else None}


def stop_reason(j, base, states, a, o):
    rec = merged(base, {"states": states, "done": None})
    t, why = value_path(j, rec, a)
    if t is None:
        return None
    if t["nobag"]:
        return "no bag"
    if t["T"][-1] > min(max(BACKS), o.upto_min) * 60.0 + 30:
        return "%g min" % min(max(BACKS), o.upto_min)
    if all(sim(t, c, a) is not None for c in cells() if not (o.no_trail_off and not c[3])):
        return "every rule exited"
    if dead_now(t, a):
        return "dead"
    return None


# -- report ----------------------------------------------------------------------------------------------------------
def build(o):
    a, items = load_all(o)
    out, left = [], []
    for j, base, ext in items:
        if not base and not ext and not j.get("force_nobag"):
            left.append((j, "no price path (fetch --go)"))
            continue
        t0 = value_path(j, base, a)[0] if base or j.get("force_nobag") else None
        rec = merged(base, ext) if ext else base
        t, why = value_path(j, rec, a)
        if t is None:
            left.append((j, why))
            continue
        t["grp"] = group_of(j, t0) if j["kind"] == "cand" else j["kind"]
        t["base_net"] = t0["res"]["net"] if t0 else None
        t["R"] = {c: sim(t, c, a) for c in cells()}
        out.append(t)
    return a, out, left


def _tot(rs):
    return sum(r[0] for r in rs)


def line(lab, net, S):
    n = len(net)
    if not n:
        return "  %-58s n  0" % lab
    s, h = sorted(net), n // 2
    return ("  %-58s n %2d win %3.0f%% mean %+7.1f%% total %+7.3f SOL  w/o best 2 %+7.3f  halves %+6.3f / %+6.3f" % (
        lab, n, 100.0 * sum(x > 0 for x in net) / n, 100 * sum(net) / n / S, sum(net), sum(s[:-2]), sum(net[:h]),
        sum(net[h:])))


def one_bag(ts_, c, a):
    free, out = 0.0, []
    for t in sorted(ts_, key=lambda x: x.get("t") or 0):
        if (t.get("t") or 0) < free:
            continue
        r = t["R"][c]
        out.append(r[0])
        if not t["nobag"]:
            free = (t.get("t") or 0) + r[2] + 5
    return out


def ts(x):
    return dt.datetime.fromtimestamp(x, dt.timezone.utc).strftime("%m-%d %H:%M") if x else "-"


def peak_of(t, a):
    if t["nobag"]:
        return 0.0, 0.0
    i = max(range(t["N"]), key=lambda k: (t["V"][k], -t["T"][k]))
    return t["V"][i] / a.size, t["T"][i]


def cmd_report(o):
    a, tr, left = build(o)
    S = a.size
    cand = sorted([t for t in tr if t["kind"] == "cand"], key=lambda x: x.get("t") or 0)
    livet = [t for t in tr if t["kind"] in ("check", "live")]
    print("== TP x BACKSTOP on full price paths (bundle trader, 0.5 SOL, entry / pricing / 2-slot sell lag / fixed %.4f "
          "SOL as crewreplay). SL 25 %% from +2 s, trail 25 %% armed at +110 %% unless 'off'." % a.fixed)
    bad = [t["mint"][:8] for t in tr if t["R"][LIVE] is None or abs(t["R"][LIVE][0] - t["base"]) > 1e-6]
    print("CHECK live settings on the longer paths vs crewreplay.replay: %d of %d identical%s" % (
        len(tr) - len(bad), len(tr), ("  MISMATCH " + " ".join(bad) + "  -> do not use the numbers below") if bad else ""))
    print("   candidates %d, live-traded %d (2 winners + live since %s UTC), left out %d" % (
        len(cand), len(livet), o.live_since, len(left)))
    for j, why in left:
        print("   left out %s %-8s %s: %s" % (j["kind"], (j["mint"] or "")[:8], (j["pool"] or "")[:8], why))
    dn = {}
    for t in tr:
        k = t.get("done") or ("(saved path only)" if not t["nobag"] else "no bag")
        dn[k] = dn.get(k, 0) + 1
    print("   price paths end: " + ", ".join("%s %d" % kv for kv in sorted(dn.items(), key=lambda kv: -kv[1])))
    na = {c: sum(t["R"][c] is None for t in cand) for c in cells()}
    if any(na.values()):
        print("   %d rules can't be scored on every candidate yet (prices not fetched that far): shown as n/a" %
              sum(1 for v in na.values() if v))

    def ok(c, ts_):
        return all(t["R"][c] is not None for t in ts_)

    def net(c, ts_):
        return [t["R"][c][0] for t in ts_]

    print("\n== LIVE NOW (candidates)\n" + line(cname(LIVE), net(LIVE, cand), S))
    print(line("  one bag at a time", one_bag(cand, LIVE, a), S))
    h = len(cand) // 2
    for tr_on, sla in MODES:
        print("\n== CANDIDATES, trail %s, SL after 900 s %s: total SOL (w/o best 2) | halves | one bag at a time" % (
            "LIVE" if tr_on else "OFF", "ON" if sla else "OFF"))
        print("   %-7s " % "TP" + "  ".join("%-34s" % ("back %d min" % b) for b in BACKS))
        for k in TPS:
            cs = []
            for b in BACKS:
                c = (k, b, sla, tr_on)
                if not ok(c, cand):
                    cs.append("%-34s" % ("n/a (%d not fetched)" % na[c]))
                    continue
                n_ = net(c, cand)
                s_ = sorted(n_)
                cs.append("%-34s" % ("%+6.2f (%+6.2f) %+5.2f/%+5.2f 1b %+6.2f" % (
                    sum(n_), sum(s_[:-2]), sum(n_[:h]), sum(n_[h:]), sum(one_bag(cand, c, a)))))
            print("   %-7s " % (("%gx" % k) if k else "none") + "  ".join(cs))
    sc = {c: net(c, cand) for c in cells() if ok(c, cand)}
    if sc:
        top = sorted(sc, key=lambda c: sum(sc[c]), reverse=True)
        rob = sorted(sc, key=lambda c: min(sum(sc[c][:h]), sum(sc[c][h:])), reverse=True)
        print("\n== TOP 8 BY TOTAL")
        for c in top[:8]:
            print(line(cname(c), sc[c], S))
        print("\n== TOP 8 BY THE WORSE HALF")
        for c in rob[:8]:
            print(line(cname(c), sc[c], S))
        print("\n== LUCK CHECK (picked on one half of the candidates, scored on the other; live beside it)")
        for lab, p, q in (("picked on 1st half, scored on 2nd", 0, 1), ("picked on 2nd half, scored on 1st", 1, 0)):
            hs = lambda c: (sum(sc[c][:h]), sum(sc[c][h:]))
            c = max(sc, key=lambda c: hs(c)[p])
            print("  %s: %s | picked half %+.2f, OTHER HALF %+.2f SOL (live %+.2f, average of all rules %+.2f)" % (
                lab, cname(c), hs(c)[p], hs(c)[q], hs(LIVE)[q], sum(hs(k)[q] for k in sc) / len(sc)))
    show = [LIVE, (3, 30, True, True), (3, 60, True, True), (3, 60, False, True), (3, 60, True, False),
            (5, 60, True, True), (5, 60, False, False)]
    if sc:
        show += [x for x in (top[0], rob[0]) if x not in show]

    def cell_s(t, c):
        r = t["R"][c]
        return "%+5.0f%% %-5s" % (100 * r[0] / S, r[1][:5]) if r else "  n/a      "

    print("\n== PER COIN (dense path): peak multiple of the 0.5 SOL and when; % net under each rule")
    for i, c in enumerate(show):
        print("   R%d = %s" % (i, cname(c)))
    print("   %-8s %-6s %-11s %6s %7s " % ("mint", "group", "time", "peak", "at") +
          " ".join("%-12s" % ("R%d" % i) for i in range(len(show))) + " path end")
    for t in sorted(tr, key=lambda x: ({"live": 0, "check": 1}.get(x["kind"], 2), x.get("t") or 0)):
        if t["grp"] in ("sl", "nobag") and not o.all_coins:
            continue
        pk, at = peak_of(t, a)
        print("   %-8s %-6s %-11s %5.2fx %6.0fs " % ((t["mint"] or "")[:8], t["grp"], ts(t.get("t")), pk, at) +
              " ".join(cell_s(t, c) for c in show) + "  %s" % (t.get("done") or ("%.0f s" % t["T"][-1] if t.get("T") else "-")))
    if not o.all_coins:
        print("   (SL exits and no-bags left out of this table: their result is the same under every rule; --all-coins "
              "lists them)")

    print("\n== LIVE-TRADED (2 winners + every live bundle trade since %s UTC)" % o.live_since)
    for t in sorted(livet, key=lambda x: x.get("t") or 0):
        r = t["row"]
        pk, at = peak_of(t, a)
        print("   %s %-8s %-5s real %+.4f SOL (%s) | replay live %+.4f | peak %.2fx at %.0f s | %s" % (
            ts(t.get("t")), (t["mint"] or "")[:8], t["kind"], r.get("true_net_sol") or 0,
            "BAG" if r.get("tokens") else "NO BAG", t["R"][LIVE][0] if t["R"][LIVE] else float("nan"), pk, at,
            "  ".join("%s %s" % ("R%d" % i, cell_s(t, c).strip()) for i, c in enumerate(show[1:6], 1))))
    if livet:
        for c in show[:6]:
            if ok(c, livet):
                print(line("live-traded: " + cname(c), net(c, livet), S))
    gd = sorted([t for t in tr if t["kind"] == "guard"], key=lambda x: x.get("t") or 0)
    gl = [(j, why) for j, why in left if j["kind"] == "guard"]
    print("\n== NO-BAG CAUSES (01-01 ~20:30): what made each no-bag, and the order's min_out vs the tokens the rule "
          "entry gives. crewreplay used the row's min_out for candidates; a min_out above what 0.5 SOL gets at the "
          "seed state means the row was built for another size or seed, not a real guard refusal")
    for t in gd + [j for j, why in gl]:
        r = t.get("row") or {}
        mo, ex, cs = r.get("min_out"), r.get("exp_tokens"), r.get("crew_sol")
        tk = (t.get("res") or {}).get("tok")
        why = next((w for j, w in gl if j is t), None)
        print("   %s %-8s (%s) cause %-14s row crew_sol %s exp %s min_out %s (min/exp %s) big_guard %s | 0.5 SOL at rule "
              "entry %s tokens -> min_out / ours %s | ratio vs seed %s%s" % (
                  ts(t.get("t")), (t.get("mint") or "")[:8], t.get("of"), t.get("nobag_err"), cs,
                  "%.4g" % ex if ex else "-", "%.4g" % float(mo) if mo else "-",
                  ("%.3f" % (float(mo) / ex)) if mo and ex else "-", r.get("big_guard"),
                  ("%.4g" % (tk * 10 ** a.decimals)) if tk else "-",
                  ("%.3f" % (float(mo) / (tk * 10 ** a.decimals))) if mo and tk else "-",
                  ("%.3f" % t["fill_ratio"]) if t.get("fill_ratio") else "-",
                  (" | NOT PRICED: " + why) if why else ""))
    fake = [t for t in gd if t.get("of") == "cand" and (t.get("fill_ratio") or 0) >= guard_ratio(5, a)]
    if fake:
        print("   REPLAY CORRECTION: %d candidate no-bag(s) the live 5 SOL guard would have LET THROUGH at the rule entry "
              "(ratio >= %.3f): crewreplay booked them at the fee, live would have bought them. Live-rule result on "
              "them %+.3f SOL vs %+.4f booked (%s)" % (
                  len(fake), guard_ratio(5, a), sum(t["R"][LIVE][0] for t in fake if t["R"][LIVE]),
                  -a.nobag_fee * len(fake), ", ".join((t["mint"] or "")[:8] for t in fake)))
    gl = [j for j, why in gl]
    print("\n== MIN_OUT GUARD: the buys it refused (no bag; live 6040 = pumpswap BuySlippageBelowMinBaseAmountOut, "
          "min_out = tokens after %.0f SOL went in ahead on the seed state), priced as if the guard were off at the "
          "rule entry (front of migration + 1) | %d priced, %d not priced (%s)" % (
              5, len(gd), len(gl), ", ".join((j["mint"] or "")[:8] for j in gl) or "-"))
    gshow = [LIVE, (3, 30, True, True), (3, 60, True, True), (3, 60, True, False)]
    for t in gd:
        pk, at = peak_of(t, a)
        print("   %s %-8s (%s) SOL in ahead %5.2f | peak %.2fx at %.0f s | %s | path end %s" % (
            ts(t.get("t")), (t["mint"] or "")[:8], t.get("of"), t.get("ahead") or 0, pk, at,
            "  ".join("%s %s" % (lab, cell_s(t, c).strip()) for lab, c in zip(("live", "3x/30", "3x/60", "3x/60 trail off"),
                                                                              gshow)),
            t.get("done") or ("%.0f s" % t["T"][-1] if t.get("T") else "-")))
    for lab, c in zip(("live", "3x/30", "3x/60", "3x/60 trail off"), gshow):
        if gd and ok(c, gd):
            n_ = net(c, gd)
            print(line("guard off, %s" % lab, n_, S) + "  vs guard on %+.4f SOL (fees)" % (-a.nobag_fee * len(gd)))
        elif gd:
            print("   guard off, %s: n/a (prices not fetched that far for %d)" % (lab, sum(t["R"][c] is None for t in gd)))
    # 01-01 20:00 coordinator: looser guard limits x exits, over every candidate + live trade
    allt = [t for t in cand + livet]
    gby = {t["pool"]: t for t in gd if t.get("guard_cause")}
    print("\n== GUARD LIMIT x EXIT over all %d candidates + live trades (refused = no bag, %.4f SOL; a buy is refused "
          "when its tokens / seed-state tokens < the limit's min_out ratio; GRAD_CREW_SLIP_BPS %d floors it at %.3f)" % (
              len(allt), a.nobag_fee, a.slip_bps, 1 - a.slip_bps / 1e4))
    shows = [(lab, c) for lab, c in (("live exits", LIVE), ("3x / 15 min", (3, 15, True, True)),
                                     ("3x / 30 min", (3, 30, True, True)), ("3x / 60 min", (3, 60, True, True)),
                                     ("3x / 60 trail off", (3, 60, True, False)))]
    print("   %-24s " % "GRAD_CREW_BIG_SOL" + "".join("%-30s" % lab for lab, c in shows) + "refused")
    for L in GUARD_LIMITS:
        r = guard_ratio(L, a)
        row, nref = [], 0
        for lab, c in shows:
            tot, miss, tot_live = 0.0, 0, 0.0
            nref = 0
            for t in allt:
                g = gby.get(t["pool"])
                if g is None:                       # the guard let it through live / in the replay
                    v, vl = t["R"][c], t["R"][LIVE]
                elif (g.get("fill_ratio") or 0) < r:
                    nref += 1
                    v = vl = (-a.nobag_fee,)
                else:
                    v, vl = g["R"][c], g["R"][LIVE]
                if v is None:
                    miss += 1
                else:
                    tot += v[0]
                    tot_live += vl[0] if vl else 0.0
            # 01-01 ~20:30 coordinator: a column with n/a sums fewer coins: show live exits on the SAME coins beside it
            row.append("%-30s" % (("%+7.2f" % tot) + (" (live %+.2f, %d n/a)" % (tot_live, miss) if miss else "")))
        print("   %-24s " % ("%s (ratio %.3f)" % (L or "0 = off", r)) + "".join(row) + str(nref))
    print("   guard coins: " + "  ".join("%s ahead %.1f SOL ratio %.3f%s" % (
        (t["mint"] or "")[:8], t.get("ahead") or 0, t.get("fill_ratio") or 0,
        "" if t.get("guard_cause") else " (cause %s: not the guard, kept as live)" % t.get("nobag_err")) for t in gd))
    print("   slip floor: a guard-off buy still fails below ratio %.3f (GRAD_CREW_SLIP_BPS %d); a coin below it needs a "
          "wider slip, e.g. ratio 0.651 needs GRAD_CREW_SLIP_BPS >= 3500" % (1 - a.slip_bps / 1e4, a.slip_bps))
    print("   note: live 5 SOL ahead = ratio ~0.893. Above ~17 SOL the 3000 bps slip floor binds: GRAD_CREW_BIG_SOL 20 also "
          "needs GRAD_CREW_SLIP_BPS ~3500. A live buy the guard let through is also let through by every looser limit.")
    print("\nNotes: SL / trail / TP trips fill at the first pool state >= 2 slots later (as crewreplay). 'dead' = the "
          "fetch stopped once the last 20 prices were <= -90 % after 900 s; a rule still holding then is priced at that "
          "last state. TP is checked from the entry (a 2.5x coin before 900 s sells there). Halves = candidates by time.")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("fetch", "report"))
    ap.add_argument("--rows", default="/root/ls/prev2/grad-ride.jsonl")
    ap.add_argument("--since", default="2026-12-27T19:42")
    ap.add_argument("--check", default="B4pbkQGz,DRxutXhk")
    ap.add_argument("--live-since", default="2027-01-01T04:00")
    ap.add_argument("--pools", default="", help="extra live bundle trades by pool address prefix")
    ap.add_argument("--paths", default="crewreplay/paths.jsonl")
    ap.add_argument("--marks-dir", default="crewlong")
    ap.add_argument("--dir", default="crewtp")
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--no-trail-off", action="store_true")
    ap.add_argument("--all-coins", action="store_true")
    ap.add_argument("--only", default="", help="fetch only these groups, e.g. guard (the coins the min_out guard refused)")
    ap.add_argument("--upto-min", type=float, default=60.0, help="fetch prices up to this many minutes after entry")
    ap.add_argument("--rps", type=float, default=4.0)
    ap.add_argument("--slip-bps", type=int, default=3000, help="GRAD_CREW_SLIP_BPS for the guard table (live 3000)")
    ap.add_argument("--max-credits", type=int, default=0, help="0 = no cap")
    o = ap.parse_args(argv)
    {"fetch": cmd_fetch, "report": cmd_report}[o.cmd](o)


if __name__ == "__main__":
    main()
