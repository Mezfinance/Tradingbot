#!/usr/bin/env python3
"""12-21 Jerome: 'can we pull history on that wallet to see everything it's ever done?' (rival graduation sniper
38nrHYJx..., which completed the filtered curves that pay and left us the ones that don't).

Read-only, stdlib, Helius MAIN key from env (HELIUS_API_KEY / HELIUS_MAIN_KEY / api-key in RPC; on the box
`. ~/.shredenv`). Needs gradfilter.py (or gradfilter.new) beside it. Every step checkpoints to --out and resumes.

    count   getSignaturesForAddress paged back to the first tx (1,000 per call): how many txs, ok vs failed, first /
            last time, per day, and the credit cost of a full fetch. Cheap; run this first.
    fetch   getTransactionsForAddress (full, jsonParsed, succeeded only, oldest first, 100 per call = 10 credits)
            -> slim rows: SOL change (WSOL counted as SOL), token changes per mint, fee, CU price / limit, tips
            (Jito / Sender), programs, SOL transfers in / out with counterparties. --max-credits caps it; --days N
            fetches only the last N days.
    report  first activity + first funder, P&L per mint (curve vs pool legs, hold time, open bags), completions
            (cross-ref of gradfilter pools.jsonl: curves this wallet completed), per day, fees / tips, top funders
            and where SOL went.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import gradfilter as gf  # noqa: E402
except ImportError:  # the box keeps the newest copy as gradfilter.new
    import importlib.machinery
    import importlib.util
    _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gradfilter.new")
    _l = importlib.machinery.SourceFileLoader("gradfilter", _p)
    _s = importlib.util.spec_from_loader("gradfilter", _l)
    gf = importlib.util.module_from_spec(_s)
    _l.exec_module(gf)

WALLET = "38nrHYJxR5JXG2gRReAaPLZvTEY4dacYUFt2SoG1anKG"
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
CB = "ComputeBudget111111111111111111111111111111"
JITO = {"96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
        "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
        "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
        "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"}
SENDER = {"4ACfpUFoaSD9bfPdeu6DBt89gB6ENTeHBXCAi87NhDEE", "D2L6yPZ2FmmmTKPgzaMKdhu6EWZcTpLy1Vhx8uvZe7NZ",
          "9bnz4RShgq1hAnLnZbP8kbgBg1kEmcJBYQq3gQbmnSta", "5VY91ws6B2hMmBFRsXkoAAdsPHBJwRfBht4DXox3xkwn",
          "2nyhqdwKcJZR2vcqCyrYsaPVdAnFoJjiksCXJ7hfEYgD", "2q5pghRs6arqVjRvT5gfgWfWcHWmw1ZuCzphgd5KfWGJ",
          "wyvPkWjVZz1M8fHQnMMCDTQDbkManefNNhweYk5WkcF", "3KCKozbAaF75qEU33jtzozcJ29yJuaLJTy2jFdzUY8bT",
          "4vieeGHPYPG2MmyPRcYjdiDmmhN3ww7hsFNap8pVN3Ey", "4TQLFNWK8AovT1gFvda5jfw2oJeRMKEmw7aH6MGBJ3or"}
SIG_CREDITS = 10          # per getSignaturesForAddress call (up to 1,000 sigs)
TX_CREDITS = 10           # per getTransactionsForAddress call (up to 100 full txs)


def _p(*a):
    print(*a, flush=True)


def _append(path, rows):
    with open(path, "a") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


# -- count -----------------------------------------------------------------------------------------------------------
def cmd_count(a) -> None:
    os.makedirs(a.out, exist_ok=True)
    sp, stp = os.path.join(a.out, "sigs.jsonl"), os.path.join(a.out, "sigs_state.json")
    st = _state(stp)
    if not st.get("done"):
        rpc = gf.RPC(a.rps, a.max_credits)
        before, pages = st.get("before"), st.get("pages", 0)
        try:
            while True:
                opts = {"limit": 1000}
                if before:
                    opts["before"] = before
                res = rpc.call("getSignaturesForAddress", [a.wallet, opts], SIG_CREDITS)
                if res is None:
                    _p("  getSignaturesForAddress failed, rerun to resume")
                    break
                rows = [[r["signature"], r.get("slot"), r.get("blockTime"), 1 if r.get("err") is None else 0]
                        for r in res]
                _append(sp, rows)
                pages += 1
                if rows:
                    before = rows[-1][0]
                st = {"before": before, "pages": pages, "done": len(res) < 1000, "credits": st.get("credits", 0)
                      + SIG_CREDITS}
                gf.save_atomic(stp, st)
                if pages % 20 == 0:
                    _p("  %d pages, back to %s" % (pages, time.strftime("%Y-%m-%d %H:%M", time.gmtime(rows[-1][2] or 0))
                                                    if rows else "?"))
                if st["done"]:
                    break
        except gf.CapReached:
            _p("  credit cap %d reached: count is a LOWER BOUND (rerun with a bigger --max-credits to go on)" %
               a.max_credits)
    seen, n_ok, n_fail, days = set(), 0, 0, {}
    t0, t1 = None, None
    for s, _sl, bt, ok in gf.read_jsonl(sp):
        if s in seen:
            continue
        seen.add(s)
        n_ok += ok
        n_fail += 1 - ok
        if bt:
            t0 = bt if t0 is None else min(t0, bt)
            t1 = bt if t1 is None else max(t1, bt)
            d = time.strftime("%Y-%m-%d", time.gmtime(bt))
            days.setdefault(d, [0, 0])
            days[d][0] += ok
            days[d][1] += 1 - ok
    st = _state(stp)
    _p("WALLET %s: %d txs (%d succeeded, %d failed)%s" % (a.wallet, len(seen), n_ok, n_fail,
                                                           "" if st.get("done") else "  [NOT at the first tx yet]"))
    if t0:
        _p("  first %s UTC, last %s UTC (%.1f d)" % (time.strftime("%Y-%m-%d %H:%M", time.gmtime(t0)),
                                                     time.strftime("%Y-%m-%d %H:%M", time.gmtime(t1)),
                                                     (t1 - t0) / 86400))
    _p("  per UTC day (ok / failed): " + "  ".join("%s %d/%d" % (d[5:], v[0], v[1]) for d, v in sorted(days.items())))
    _p("  credits spent on the count: %d" % st.get("credits", 0))
    full = (n_ok + 99) // 100 * TX_CREDITS
    _p("  FETCH ESTIMATE (succeeded txs only, 100 per call at %d credits): ~%d credits for all %d" % (
        TX_CREDITS, full, n_ok))
    for nd in (1, 3, 7, 14, 30):
        if t1:
            k = sum(v[0] for d, v in days.items() if d >= time.strftime("%Y-%m-%d", time.gmtime(t1 - nd * 86400)))
            _p("    last %2d d: %d txs, ~%d credits" % (nd, k, (k + 99) // 100 * TX_CREDITS))


# -- fetch -----------------------------------------------------------------------------------------------------------
def _cu(ix):
    """ComputeBudget ix (base58 data): ('price', micro-lamports) / ('limit', units) / None."""
    try:
        raw = gf.b58decode(ix.get("data") or "")
    except Exception:  # noqa: BLE001
        return None
    if len(raw) >= 9 and raw[0] == 3:
        return "price", int.from_bytes(raw[1:9], "little")
    if len(raw) >= 5 and raw[0] == 2:
        return "limit", int.from_bytes(raw[1:5], "little")
    return None


def _amt(b):
    ta = b.get("uiTokenAmount") or {}
    if ta.get("uiAmount") is not None:
        return float(ta["uiAmount"])
    try:
        return int(ta.get("amount") or 0) / 10 ** int(ta.get("decimals") or 0)
    except (TypeError, ValueError):
        return 0.0


def slim(tx: dict, wallet: str) -> dict | None:
    """One parsed tx -> the wallet's view of it."""
    meta = tx.get("meta") or {}
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in msg.get("accountKeys") or []]
    keys += [x for x in ((meta.get("loadedAddresses") or {}).get("writable") or [])]
    keys += [x for x in ((meta.get("loadedAddresses") or {}).get("readonly") or [])]
    if wallet not in keys:
        return None
    wi = keys.index(wallet)
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    sol = (post[wi] - pre[wi]) / 1e9 if wi < len(pre) and wi < len(post) else 0.0
    tok = {}
    for side, sgn in (("preTokenBalances", -1), ("postTokenBalances", 1)):
        for b in meta.get(side) or []:
            if b.get("owner") != wallet:
                continue
            tok[b["mint"]] = tok.get(b["mint"], 0.0) + sgn * _amt(b)
    wsol = tok.pop(WSOL, 0.0)
    tok = {m: round(v, 6) for m, v in tok.items() if abs(v) > 1e-9}
    ixs = list(msg.get("instructions") or [])
    inner = [i for g in meta.get("innerInstructions") or [] for i in g.get("instructions") or []]
    progs = sorted({i.get("programId") for i in ixs if i.get("programId") and i.get("programId") != CB})
    cu = {}
    for i in ixs:
        if i.get("programId") == CB:
            r = _cu(i)
            if r:
                cu[r[0]] = r[1]
    tips, xin, xout = {}, [], []
    for i in ixs + inner:
        pi = i.get("parsed")
        if not isinstance(pi, dict) or pi.get("type") not in ("transfer", "transferWithSeed") or \
                i.get("program") != "system":
            continue
        inf = pi.get("info") or {}
        lam = (inf.get("lamports") or 0) / 1e9
        src, dst = inf.get("source"), inf.get("destination")
        if src == wallet and dst in JITO:
            tips["jito"] = tips.get("jito", 0.0) + lam
        elif src == wallet and dst in SENDER:
            tips["sender"] = tips.get("sender", 0.0) + lam
        elif src == wallet and dst != wallet:
            xout.append([dst, lam])
        elif dst == wallet and src != wallet:
            xin.append([src, lam])
    venue = "pool" if PUMP_AMM in progs or any(i.get("programId") == PUMP_AMM for i in inner) else \
        ("curve" if PUMP in progs or any(i.get("programId") == PUMP for i in inner) else "other")
    return {"sig": ((tx.get("transaction") or {}).get("signatures") or [None])[0], "slot": tx.get("slot"),
            "bt": tx.get("blockTime"), "payer": wi == 0, "fee": (meta.get("fee") or 0) / 1e9 if wi == 0 else 0.0,
            "sol": round(sol + wsol, 9), "tok": tok, "cu_price": cu.get("price"), "cu_limit": cu.get("limit"),
            "tips": tips, "progs": progs, "venue": venue, "in": xin, "out": xout}


def cmd_fetch(a) -> None:
    os.makedirs(a.out, exist_ok=True)
    tp, stp = os.path.join(a.out, "txs.jsonl"), os.path.join(a.out, "txs_state.json")
    st = _state(stp)
    if st and st.get("days") != a.days:
        st = {}                                   # another window: start over (report drops duplicate sigs)
    if st.get("done"):
        _p("fetch already complete (%d pages); report next" % st.get("pages", 0))
        return
    rpc = gf.RPC(a.rps, a.max_credits)
    flt = {"status": "succeeded"}
    if a.days:
        flt["blockTime"] = {"gte": int(time.time() - a.days * 86400)}
    tok, pages, n = st.get("token"), st.get("pages", 0), st.get("n", 0)
    try:
        while True:
            opts = {"sortOrder": "asc", "filters": flt}
            if tok:
                opts["paginationToken"] = tok
            res = rpc.gtfa(a.wallet, opts)
            if res is None:
                _p("  getTransactionsForAddress failed, rerun to resume")
                break
            rows = [r for r in (slim(t, a.wallet) for t in res.get("data") or []) if r]
            _append(tp, rows)
            n += len(rows)
            pages += 1
            tok = res.get("paginationToken")
            gf.save_atomic(stp, {"token": tok, "pages": pages, "n": n, "done": not tok, "days": a.days,
                                 "credits": st.get("credits", 0) + rpc.credits})
            if pages % 10 == 0:
                _p("  %d pages, %d txs, at %s, credits this run %d" % (
                    pages, n, time.strftime("%Y-%m-%d %H:%M", time.gmtime(rows[-1]["bt"] or 0)) if rows else "?",
                    rpc.credits))
            if not tok:
                break
    except gf.CapReached:
        _p("  credit cap %d reached; rerun the same command with a bigger --max-credits to go on" % a.max_credits)
    _p("fetch: %d txs in %d pages, credits this run %d%s" % (n, pages, rpc.credits,
                                                             "" if not tok else " (NOT finished)"))


# -- report ----------------------------------------------------------------------------------------------------------
def cmd_report(a) -> None:
    tp = os.path.join(a.out, "txs.jsonl")
    seen, rows = set(), []
    for r in gf.read_jsonl(tp):
        if r.get("sig") in seen:
            continue
        seen.add(r.get("sig"))
        rows.append(r)
    rows.sort(key=lambda r: (r.get("slot") or 0))
    if not rows:
        _p("no txs fetched yet")
        return
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t or 0))
    st = _state(os.path.join(a.out, "txs_state.json"))
    _p("WALLET %s: %d succeeded txs fetched, %s .. %s UTC%s" % (
        a.wallet, len(rows), fmt(rows[0]["bt"]), fmt(rows[-1]["bt"]),
        "" if st.get("done") else "  [fetch NOT finished]"))
    if a.days:
        _p("  (fetch limited to the last %g days)" % a.days)
    first_in = next((r for r in rows if r["in"]), None)
    if first_in:
        _p("  first SOL in: %s from %s (%.4f SOL)" % (fmt(first_in["bt"]), first_in["in"][0][0],
                                                       first_in["in"][0][1]))
    # per mint
    mints = {}
    for r in rows:
        for m, d in r["tok"].items():
            x = mints.setdefault(m, {"buy": 0.0, "sell": 0.0, "tok": 0.0, "t0": r["bt"], "t1": r["bt"], "n": 0,
                                     "curve": 0, "pool": 0, "fees": 0.0, "first_sell": None})
            share = 1.0 / len(r["tok"])           # SOL split evenly when one tx moves several mints
            if d > 0:
                x["buy"] += -r["sol"] * share
            else:
                x["sell"] += r["sol"] * share
                if x["first_sell"] is None:
                    x["first_sell"] = r["bt"]
            x["tok"] += d
            x["t1"] = r["bt"]
            x["n"] += 1
            x[r["venue"]] = x.get(r["venue"], 0) + 1
            x["fees"] += r["fee"] + sum(r["tips"].values())
    comp = {}
    pools = os.path.join(a.dir, "pools.jsonl") if a.dir else None
    if pools and os.path.exists(pools):
        for p in gf.latest_rows(gf.read_jsonl(pools)).values():
            inf = None
            try:
                inf = gf.rival_info(p, a.wallet) if p.get("trades") else None
            except Exception:  # noqa: BLE001
                inf = None
            if inf and inf["comp"]:
                comp[p["mint"]] = (p, inf)
    pnl = [(m, x["sell"] - x["buy"], x) for m, x in mints.items()]
    closed = [t for t in pnl if t[2]["tok"] <= max(1.0, 1e-6 * max(abs(t[2]["tok"]), 1))]
    _p("\n== P&L per mint (SOL change of every tx that moved the mint, incl. fees + tips; WSOL = SOL)")
    tot = sum(t[1] for t in pnl)
    wins = sum(1 for t in pnl if t[1] > 0)
    _p("  mints %d, net %+.3f SOL, winners %d (%.0f%%), mean %+.4f, median %+.4f; open bags (token left) %d" % (
        len(pnl), tot, wins, 100 * wins / len(pnl), tot / len(pnl), statistics.median([t[1] for t in pnl]),
        len(pnl) - len(closed)))
    holds = [x["first_sell"] - x["t0"] for _m, _v, x in pnl if x["first_sell"]]
    if holds:
        hq = sorted(holds)
        _p("  hold, first buy -> first sell: median %.0f s, p10 %.0f, p90 %.0f" % (
            statistics.median(hq), hq[len(hq) // 10], hq[min(len(hq) - 1, 9 * len(hq) // 10)]))
    for tag, cond in (("curve only", lambda x: x["curve"] and not x["pool"]),
                      ("curve + pool (bought curve, sold pool)", lambda x: x["curve"] and x["pool"]),
                      ("pool only", lambda x: x["pool"] and not x["curve"]),
                      ("other venues", lambda x: not x["curve"] and not x["pool"])):
        q = [t for t in pnl if cond(t[2])]
        if q:
            _p("   %-40s n %5d  net %+9.3f SOL  win %3.0f%%  median %+.4f" % (
                tag, len(q), sum(t[1] for t in q), 100 * sum(1 for t in q if t[1] > 0) / len(q),
                statistics.median([t[1] for t in q])))
    if comp:
        q = [t for t in pnl if t[0] in comp]
        _p("  COMPLETIONS found in gradfilter pools.jsonl: %d curves; P&L on those mints n %d net %+.3f SOL, win %.0f%%"
           % (len(comp), len(q), sum(t[1] for t in q), 100 * sum(1 for t in q if t[1] > 0) / max(len(q), 1)))
    _p("  top 15 winners / losers:")
    for m, v, x in sorted(pnl, key=lambda t: -t[1])[:15] + sorted(pnl, key=lambda t: t[1])[:15]:
        _p("   %s %-12s %+9.4f SOL  buy %.3f sell %.3f  txs %d (curve %d pool %d)  hold %s  %s" % (
            fmt(x["t0"])[5:16], m[:12], v, x["buy"], x["sell"], x["n"], x["curve"], x["pool"],
            ("%ds" % (x["first_sell"] - x["t0"])) if x["first_sell"] else "open", "COMPLETED" if m in comp else ""))
    # per day
    _p("\n== per UTC day: txs, mints first bought, net SOL (mints by first-buy day), completions (pools.jsonl)")
    days = {}
    for r in rows:
        d = fmt(r["bt"])[:10]
        days.setdefault(d, [0, 0, 0.0, 0])[0] += 1
    for m, v, x in pnl:
        d = fmt(x["t0"])[:10]
        days.setdefault(d, [0, 0, 0.0, 0])
        days[d][1] += 1
        days[d][2] += v
        days[d][3] += int(m in comp)
    for d, (n, nm, v, nc) in sorted(days.items()):
        _p("   %s  txs %6d  mints %5d  net %+9.3f SOL  completions %d" % (d, n, nm, v, nc))
    # fees / tips
    paid = [r for r in rows if r["payer"]]
    if paid:
        med = lambda xs: statistics.median(xs) if xs else 0
        _p("\n== fees / tips (txs it paid for: %d)" % len(paid))
        _p("  fee median %.6f SOL, total %.3f; CU price median %s (p90 %s) micro-lamports, CU limit median %s" % (
            med([r["fee"] for r in paid]), sum(r["fee"] for r in paid),
            med([r["cu_price"] for r in paid if r["cu_price"] is not None]),
            sorted([r["cu_price"] for r in paid if r["cu_price"] is not None] or [0])[
                int(0.9 * max(len([r for r in paid if r["cu_price"] is not None]) - 1, 0))],
            med([r["cu_limit"] for r in paid if r["cu_limit"] is not None])))
        for k in ("jito", "sender"):
            q = [r["tips"][k] for r in paid if k in r["tips"]]
            _p("  %s tips: %d txs (%.0f%%), median %.6f SOL, total %.3f" % (
                k, len(q), 100 * len(q) / len(paid), med(q), sum(q)))
        _p("  no tip: %d txs" % sum(1 for r in paid if not r["tips"]))
        progs = {}
        for r in paid:
            for pg in r["progs"]:
                progs[pg] = progs.get(pg, 0) + 1
        _p("  top-level programs: " + ", ".join("%s %d" % (k[:10], v) for k, v in
                                                sorted(progs.items(), key=lambda kv: -kv[1])[:8]))
    # funders / recipients
    fin, fout = {}, {}
    for r in rows:
        for w, v in r["in"]:
            fin[w] = fin.get(w, 0.0) + v
        for w, v in r["out"]:
            fout[w] = fout.get(w, 0.0) + v
    _p("\n== plain SOL transfers (system transfers, tips excluded)")
    _p("  IN  total %.3f SOL from %d wallets; top:" % (sum(fin.values()), len(fin)))
    for w, v in sorted(fin.items(), key=lambda kv: -kv[1])[:10]:
        _p("    %s  %.3f" % (w, v))
    _p("  OUT total %.3f SOL to %d wallets; top:" % (sum(fout.values()), len(fout)))
    for w, v in sorted(fout.items(), key=lambda kv: -kv[1])[:10]:
        _p("    %s  %.3f" % (w, v))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("count", "fetch", "report"))
    ap.add_argument("--wallet", default=WALLET)
    ap.add_argument("--out", default="w38nr", help="checkpoint dir")
    ap.add_argument("--dir", default="d", help="report: gradfilter data dir (pools.jsonl) for completions")
    ap.add_argument("--rps", type=float, default=6.0)
    ap.add_argument("--max-credits", type=int, default=20_000)
    ap.add_argument("--days", type=float, default=0.0, help="fetch / report: only the last N days (0 = all)")
    a = ap.parse_args(argv)
    {"count": cmd_count, "fetch": cmd_fetch, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
