#!/usr/bin/env python3
"""12-18 Jerome (ride 93KwZ3ew was +50..80% at +12..20 s, -64% at our 120 s sell): 'run a study on TP' + 'whether a
strict 30 s hold works better'. Read-only. Run from /root/ls/prev2 (imports grad_arm / grad_probe beside it).

Sample = every real pump.fun migration the dip runner's grad_watch logged (grad-events.jsonl: kind migration with a
verify row cls ok and pool seed 50-100 SOL), taken in a fixed pseudo-random order (fair sample if the credit cap
stops it early). No GeckoTerminal / watch.db survivor set.

  fetch  EVENTS [--ride grad-ride.jsonl] [--out tp-flows.jsonl] [--window 125] [--max-credits 150000]
         per pool: every successful pool tx from the migration to +window s (Helius getTransactionsForAddress, full,
         ~10 credits per 100 txs), kept per slot as end state + highest / lowest price state (base raw, quote
         lamports), pool boost (virtual quote) read once. One line per pool appended to --out; a rerun skips pools
         already saved (resumes). --ride adds our live ride trades' pools (flag live) + our sell tx (received SOL,
         reserves before it) for the model check.
  report [tp-flows.jsonl] [--sol 1] [--fee-bps 125] [--tip 0.005] [--delay 1] [--grad2 flows-grad2.jsonl[.gz]]
         --grad2 = NO FETCH: the 12-16 2,000-migration file (per-tx vault reserves, first ~180 s per pool) built
         into the same per-slot series (boost guessed 85 - opening vault SOL, --no-boost = 0). Runs anywhere.
         bag = tokens for the LAST --sol SOL of a standard pump curve (115 SOL / 279.9M tokens at completion,
         curve fee 125 bps); entry cost = --sol; every exit sold into the pool constant product with boost, minus
         --fee-bps pool fee, minus --tip SOL per round trip (buy Sender tip + sell Jito/Sender tips + tx fees).
         Exits: fixed holds (sell at migration slot + H s), TP (trigger on the first slot whose best-price tx
         reaches +TP, filled at the END of slot trigger + --delay), TP + backstop, TP + stop-loss + backstop.
         Slots taken as 0.4 s. Rows: n, mean, median, win %, time halves, SOL/trade. Then the live-trade check
         (model vs our real fills) and the implied pool fee of our sells."""
import argparse
import hashlib
import json
import os
import statistics
import sys

VT0, VQ0, RT0 = 1_073_000_000.0, 30.0, 793_100_000.0
VT_END = VT0 - RT0                      # 279,900,000 tokens at completion
K = VT0 * VQ0
VQ_END = K / VT_END                     # ~115.0 SOL
SLOT_S = 0.4
FIXED = (0, 5, 10, 15, 20, 30, 45, 60, 90, 120)
TPS = (10, 20, 30, 50, 80, 100)
BACKSTOPS = (15, 30, 60, 120)
SLS = (20, 40)


def curve_tokens_raw(S, fee_bps=125.0):
    """Raw token units (6 decimals) for the last S SOL (curve fee included in S) of a standard curve."""
    net = S / (1 + fee_bps / 1e4)
    vq_before = VQ_END - net
    if vq_before <= VQ0:
        return None
    return (K / vq_before - VT_END) * 1e6


# ---------------------------------------------------------------------------------------------- fetch (box, RPC)
def load_jsonl(path):
    out = []
    if not path or not os.path.exists(path):
        return out
    with open(path) as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def pick_migrations(events_path):
    evs, ver = {}, {}
    for r in load_jsonl(events_path):
        if r.get("kind") == "migration" and r.get("pool") and r["pool"] not in evs:
            evs[r["pool"]] = r
        elif r.get("kind") == "verify" and r.get("pool"):
            ver[r["pool"]] = r
    keep, why = [], {}
    for pool, e in evs.items():
        v = ver.get(pool)
        seed = (v or {}).get("seed_sol")
        if not v:
            why["no verify row"] = why.get("no verify row", 0) + 1
        elif not v.get("ok"):
            why["verify " + str(v.get("cls"))] = why.get("verify " + str(v.get("cls")), 0) + 1
        elif not seed or not (50e9 <= seed <= 100e9):
            why["seed outside 50-100 SOL"] = why.get("seed outside 50-100 SOL", 0) + 1
        else:
            keep.append({"pool": pool, "mint": e.get("mint"), "slot": v.get("tx_slot") or e.get("slot"),
                         "seed_sol": seed / 1e9})
    keep.sort(key=lambda x: hashlib.sha256(x["pool"].encode()).hexdigest())
    return keep, len(evs), why


def ride_pools(ride_path):
    rows = load_jsonl(ride_path)
    pools = {r.get("curve"): r.get("pool") for r in rows if r.get("kind") == "garm_shred_mig" and r.get("pool")}
    out = []
    for r in rows:
        if r.get("kind") != "garm_trade" or not r.get("ride"):
            continue
        sell = r.get("sell") or {}
        slot = (r.get("mig_seen") or {}).get("slot")
        if not sell.get("sell_sig") or not slot or not r.get("tokens"):
            continue
        out.append({"pool": pools.get(r.get("curve")), "mint": r.get("mint"), "slot": slot, "live": True,
                    "sell_sig": sell["sell_sig"], "tokens": int(r["tokens"]), "true_net_sol": r.get("true_net_sol"),
                    "hold_s": r.get("hold_s"), "exit": r.get("exit")})
    return out


def fetch_pool(rpc, ga, p, job, window, max_pages, credits):
    pool, mint, mslot = job["pool"], job["mint"], int(job["slot"])
    bt0 = rpc("getBlockTime", [mslot])
    credits[0] += 1
    if not bt0:
        return {"pool": pool, "error": "no block time for slot %s" % mslot}
    hi = bt0 + window
    live = None
    if job.get("live"):
        stx = rpc("getTransaction", [job["sell_sig"], {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                                       "commitment": "confirmed"}])
        credits[0] += 1
        if stx:
            me = p.b.me
            pool = pool or ga._sell_pool(stx, mint, me)
            v = ga._tx_pool_view(stx, pool, mint) if pool else {}
            live = {"sell_slot": stx.get("slot"), "sell_bt": stx.get("blockTime"), "received": ga._received_sol(stx, me),
                    "b0": v.get("b0"), "q0": v.get("q0"), "tokens": job["tokens"],
                    "true_net_sol": job.get("true_net_sol"), "hold_s": job.get("hold_s"), "exit": job.get("exit")}
            if stx.get("blockTime"):
                hi = max(hi, stx["blockTime"] + 2)
    if not pool:
        return {"pool": None, "mint": mint, "error": "pool unknown"}
    raw = p.account(pool, "confirmed")
    credits[0] += 1
    boost = ga.gc_pool_virtual_quote(raw) or 0
    slots, tok, pages, nread, complete = {}, None, 0, 0, False
    while pages < max_pages:
        q = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100, "encoding": "json",
             "maxSupportedTransactionVersion": 1,
             "filters": {"blockTime": {"gte": int(bt0) - 1, "lte": int(hi)}, "status": "succeeded"}}
        if tok:
            q["paginationToken"] = tok
        res = rpc("getTransactionsForAddress", [pool, q]) or {}
        credits[0] += 10
        pages += 1
        data = res.get("data") or []
        nread += len(data)
        for x in data:
            s = x.get("slot")
            if s is None or s < mslot or (x.get("meta") or {}).get("err"):
                continue
            v = ga._tx_pool_view(x, pool, mint)
            b, qq = v.get("b1"), v.get("q1")
            if not b or qq is None:
                continue
            px = (qq + boost) / b
            e = slots.get(s)
            if e is None:
                slots[s] = [s - mslot, b, qq, b, qq, px, b, qq, px, 1]
            else:
                e[1], e[2] = b, qq
                if px > e[5]:
                    e[3], e[4], e[5] = b, qq, px
                if px < e[8]:
                    e[6], e[7], e[8] = b, qq, px
                e[9] += 1
        tok = res.get("paginationToken")
        if not tok or not data:
            complete = True
            break
    ser = [[e[0], e[1], e[2], e[3], e[4], e[6], e[7], e[9]] for _, e in sorted(slots.items())]
    return {"pool": pool, "mint": mint, "mig_slot": mslot, "bt0": bt0, "window": window, "boost": boost,
            "seed_sol": job.get("seed_sol"), "pages": pages, "txs": nread, "complete": complete, "live": live,
            "series": ser}   # series row: d_slot, end b, end q, hi-price b, q, lo-price b, q, ntx


def cmd_fetch(a):
    import grad_arm as ga
    import grad_probe as gp
    jobs, n_ev, why = pick_migrations(a.events)
    print("migrations logged %d, real (verify ok, seed 50-100 SOL) %d, left out: %s" % (
        n_ev, len(jobs), ", ".join("%s %d" % kv for kv in sorted(why.items())) or "none"))
    live = ride_pools(a.ride) if a.ride else []
    saved = load_jsonl(a.out)
    done = {r.get("pool") for r in saved if r.get("pool") and not r.get("live_trade")}
    done_live = {r.get("sell_sig") for r in saved if r.get("live_trade")}
    todo = [j for j in live if j["sell_sig"] not in done_live] + [j for j in jobs if j["pool"] not in done]
    if a.n:
        todo = todo[:a.n + len(live)]
    print("live ride trades %d, already saved %d pools, to fetch %d, cap %d credits" % (
        len(live), len(done), len(todo), a.max_credits))
    p = gp.GradProbe.from_env(start=False)
    credits = [0]
    for i, job in enumerate(todo):
        if credits[0] >= a.max_credits:
            print("credit cap reached (%d): stopping; rerun the same command later to continue" % credits[0])
            break
        try:
            rec = fetch_pool(p.rpc, ga, p, job, a.window, a.max_pages, credits)
        except Exception as e:      # noqa: BLE001  (one bad pool must not stop the run)
            rec = {"pool": job.get("pool"), "error": "%s: %s" % (type(e).__name__, e)}
        if job.get("live"):
            rec["live_trade"], rec["sell_sig"] = True, job["sell_sig"]
        tmp = a.out + ".tmp"
        with open(tmp, "w") as fh:          # atomic append: old file + this line, then replace
            if os.path.exists(a.out):
                with open(a.out) as src:
                    for line in src:
                        fh.write(line)
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        os.replace(tmp, a.out)
        print("[%d/%d] %s%s txs %s pages %s %s credits ~%d" % (
            i + 1, len(todo), (rec.get("pool") or "?")[:8], " LIVE" if job.get("live") else "",
            rec.get("txs"), rec.get("pages"), "complete" if rec.get("complete") else
            ("ERROR " + rec["error"] if rec.get("error") else "TRUNCATED"), credits[0]), flush=True)
    print("done, credits used this run ~%d -> %s" % (credits[0], a.out))


def grad2_records(path, boost_end=85.0, boost_on=True, sol_lo=50.0, sol_hi=100.0, tok_lo=1.9e8, tok_hi=2.2e8):
    """FREE, no RPC: turn fetch_grad --migrations-only records (flows-grad2.jsonl[.gz], rows [sec after the pool's
    first tx, slot, payer, tok change, SOL change, tokens after, SOL after, ...]) into tp-flows series records.
    First successful row = the migration (pool create). Kept only if its vault holds sol_lo..sol_hi SOL and
    tok_lo..tok_hi tokens (real migration). Boost (virtual quote) is not in these files: taken as boost_end - opening
    vault SOL (gradcomplete's rule, unverified) or 0 with boost_on False. complete = the fetch reached the window end
    (rec complete) ; otherwise the data stop at the last row (exits past it are left out). Streams the file."""
    import gzip
    op = gzip.open if path.endswith(".gz") else open
    stats_ = {"lines": 0, "no_rows": 0, "not_migration": 0, "suspect": 0, "kept": 0, "truncated": 0}
    with op(path, "rt") as fh:
        for line in fh:
            if '"pool"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            stats_["lines"] += 1
            rec = r.get("rec") or {}
            rows = [x for x in (rec.get("txs") or []) if x and len(x) > 6 and x[1] is not None
                    and not (len(x) > 8 and x[8]) and x[5] and x[6] is not None]
            if not rows:
                stats_["no_rows"] += 1
                continue
            rows.sort(key=lambda x: (x[1], x[0]))
            X0, Y0 = rows[0][6], rows[0][5]
            if not (sol_lo <= X0 <= sol_hi and tok_lo <= Y0 <= tok_hi):
                stats_["not_migration"] += 1
                continue
            C = rows[0][1]
            if any(x[6] > 5.0 * X0 for x in rows):          # gradsnipe 'suspect': a row over 5x seed SOL
                stats_["suspect"] += 1
                continue
            boost = max(0.0, boost_end - X0) * 1e9 if boost_on else 0.0
            endc = [x for x in rows if x[1] == C][-1]
            slotc_in = endc[6] - X0                         # SOL that entered the pool in the migration slot
            ser, cur = [], None
            for x in rows:
                d = x[1] - C
                b, q = x[5] * 1e6, x[6] * 1e9
                px = (q + boost) / b if b > 0 else 0
                if cur is None or cur[0] != d:
                    cur = [d, b, q, b, q, b, q, 0, px, px]
                    ser.append(cur)
                cur[1], cur[2] = b, q
                cur[7] += 1
                if px > cur[8]:
                    cur[3], cur[4], cur[8] = b, q, px
                if px < cur[9]:
                    cur[5], cur[6], cur[9] = b, q, px
            done = bool(rec.get("complete"))
            stats_["kept"] += 1
            stats_["truncated"] += 0 if done else 1
            yield {"pool": r.get("pool"), "mint": r.get("token_mint"), "mig_slot": C,
                   "bt0": rec.get("create_ts") or r.get("create_ts") or 0, "boost": boost,
                   "complete": done, "span_s": float(rows[-1][0] or 0), "src": "flows-grad2",
                   "mig_bq": [Y0 * 1e6, X0 * 1e9], "slotc_in_sol": slotc_in,
                   "series": [z[:8] for z in ser]}
    grad2_records.stats = stats_


# ---------------------------------------------------------------------------------------------- report (free)
def cp_out(tokens, b, q, boost, fee_bps):
    """SOL out for selling `tokens` into (b raw tokens, q lamports) priced with the boost; never more than the vault
    holds (an empty token side would otherwise price a bag at thousands of SOL)."""
    if not b or b <= 0 or q is None or q <= 0:
        return 0.0
    return min(q, (q + boost) * tokens / (b + tokens)) * (1 - fee_bps / 1e4) / 1e9


class Pool:
    def __init__(self, rec):
        self.rec = rec
        self.boost = rec.get("boost") or 0
        self.ser = rec["series"]
        self.last = self.ser[-1][0] if self.ser else 0

    def end_at(self, d):
        """End state of the last slot with d_slot <= d (None before the first)."""
        best = None
        for r in self.ser:
            if r[0] > d:
                break
            best = r
        return best


def sim(pool, tokens, cost, fee_bps, tip, delay, hold_s=None, tp=None, sl=None):
    """Return (net %, net SOL, exit d_slot) of one exit rule, or None if the data do not reach the exit."""
    bs = int(round(hold_s / SLOT_S)) if hold_s is not None else None
    trig = None
    if tp is not None or sl is not None:
        for r in pool.ser:
            if bs is not None and r[0] > bs:
                break
            hi = cp_out(tokens, r[3], r[4], pool.boost, fee_bps) - tip
            lo = cp_out(tokens, r[5], r[6], pool.boost, fee_bps) - tip
            if tp is not None and hi >= cost * (1 + tp / 100.0):
                trig = r[0]
                break
            if sl is not None and lo <= cost * (1 - sl / 100.0):
                trig = r[0]
                break
    ex = (trig + delay) if trig is not None else ((bs + delay) if bs is not None else None)
    if ex is None:
        return None
    if ex > pool.last and not pool.rec.get("complete"):
        return None       # truncated fetch: the exit slot was never read
    st = pool.end_at(ex)
    if st is None:
        return None
    val = cp_out(tokens, st[1], st[2], pool.boost, fee_bps) - tip
    return (val / cost - 1) * 100, val - cost, ex


def stats(rows, sol):
    if not rows:
        return None
    pct = [r[1] for r in rows]
    half = len(rows) // 2
    h1 = [r[1] for r in rows[:half]] or [0]
    h2 = [r[1] for r in rows[half:]] or [0]
    srt = sorted(pct)
    k = len(srt) // 20
    trim = srt[k:len(srt) - k] if len(srt) > 2 * k else srt
    ex1 = srt[:len(srt) - max(1, len(srt) // 100)] if len(srt) > 1 else srt
    return {"n": len(pct), "mean": statistics.mean(pct), "med": statistics.median(pct),
            "tmean": statistics.mean(trim), "ex1": statistics.mean(ex1),
            "win": 100.0 * sum(1 for x in pct if x > 0) / len(pct), "h1": statistics.mean(h1), "h2": statistics.mean(h2),
            "sol": statistics.mean(r[2] for r in rows), "p10": sorted(pct)[len(pct) // 10], "cost": sol}


def fmt(name, s):
    if not s:
        return "  %-34s  n 0" % name
    return "  %-30s n %4d  med %+7.1f%%  trim5 %+7.1f%%  ex-top1%% %+7.1f%%  mean %+8.1f%%  win %5.1f%%  " \
           "half1 %+7.1f%%  half2 %+7.1f%%  p10 %+7.1f%%  SOL/tr(trim) %+.4f" % (
               name, s["n"], s["med"], s["tmean"], s["ex1"], s["mean"], s["win"], s["h1"], s["h2"], s["p10"],
               s["tmean"] / 100.0 * s.get("cost", 1.0))


def cmd_report(a):
    if a.grad2:
        recs = list(grad2_records(a.grad2, boost_on=not a.no_boost))
        errs = []
        st = grad2_records.stats
        print("flows-grad2 (no RPC): %d records, %d real migrations kept (vault 50-100 SOL, 1.9-2.2e8 tokens), "
              "%d not a migration, %d suspect (a row over 5x seed SOL, gradsnipe rule) left out, %d no rows; %d stop before the fetch window end (exits past their last row left "
              "out)" % (st["lines"], st["kept"], st["not_migration"], st["suspect"], st["no_rows"], st["truncated"]))
        spans = sorted(r["span_s"] for r in recs)
        if spans:
            print("coverage after the migration: median last row +%.0f s, share reaching +120 s %.0f%%, +60 s %.0f%%" % (
                statistics.median(spans), 100.0 * sum(1 for x in spans if x >= 120) / len(spans),
                100.0 * sum(1 for x in spans if x >= 60) / len(spans)))
        print("boost = %s" % ("0 (--no-boost)" if a.no_boost else "85.0 - opening vault SOL (gradcomplete rule, "
                                                              "unverified; live 93Kw read 17.58 SOL on chain)"))
    else:
        recs = [r for r in load_jsonl(a.flows) if r.get("series")]
        errs = [r for r in load_jsonl(a.flows) if r.get("error")]
    sample = sorted([Pool(r) for r in recs if not r.get("live_trade")], key=lambda p: p.rec["bt0"])
    tokens = curve_tokens_raw(a.sol)
    cost = a.sol
    print("pools with data %d (truncated %d), errors %d, live-trade pools %d" % (
        len(sample), sum(1 for p in sample if not p.rec.get("complete")), len(errs),
        sum(1 for r in recs if r.get("live_trade"))))
    if sample:
        span = (sample[-1].rec["bt0"] - sample[0].rec["bt0"]) / 3600
        print("migrations from bt %d to %d (%.1f h); halves split by migration time" % (
            sample[0].rec["bt0"], sample[-1].rec["bt0"], span))
    print("bag = last %.2f SOL of a standard curve = %.0f tokens (raw %.4g); pool fee %d bps; tips %.4f SOL per "
          "round trip; TP/SL fill = end of trigger slot + %d; holds in seconds = slots x %.1f" % (
              a.sol, tokens / 1e6, tokens, a.fee_bps, a.tip, a.delay, SLOT_S))

    # sanity gate: the bag priced on the reserves right after the migration tx itself (no later trade) must read the
    # curve's last price minus fees, ~-2..-3% with the boost. Far off = a units / boost / vault read problem.
    mig = [(cp_out(tokens, *p.rec["mig_bq"], p.boost, a.fee_bps) - a.tip) / cost * 100 - 100
           for p in sample if p.rec.get("mig_bq")]
    if mig:
        m = statistics.median(mig)
        print("\nSANITY: bag sold into the reserves right after the migration tx (before ANY other trade): median "
              "%+.1f%% (expected ~-2..-4%%: curve fee + pool fee + tip; boost guess %s)" % (
                  m, "off" if a.no_boost else "on"))
        if not -10.0 <= m <= 5.0:
            print("  WARNING: outside -10..+5%: units / boost / vault read wrong, do NOT read the tables below")

    def table(pools, label):
        def run(**kw):
            rows = []
            for i, p in enumerate(pools):
                r = sim(p, tokens, cost, a.fee_bps, a.tip, a.delay, **kw)
                if r is not None:
                    rows.append((i, r[0], r[1]))
            return stats(rows, a.sol)
        print("\n================ %s: %d pools ================" % (label, len(pools)))
        print("END OF THE MIGRATION SLOT (+%d slot fill; includes buys that landed in the migration slot):" % a.delay)
        print(fmt("sell at migration slot +%d" % a.delay, run(hold_s=0)))
        print("FIXED HOLD after the migration (no TP):")
        for h in FIXED[1:]:
            print(fmt("hold %3d s" % h, run(hold_s=h)))
        print("TP with a backstop (TP not hit -> sell at the backstop):")
        cells = []
        for bs in BACKSTOPS:
            for tp in TPS:
                st_ = run(hold_s=bs, tp=tp)
                cells.append(("TP +%d%% backstop %d s" % (tp, bs), st_))
                print(fmt("TP +%3d%% backstop %3d s" % (tp, bs), st_))
        print("TP + stop-loss + backstop:")
        for bs in BACKSTOPS[1:]:
            for tp in (20, 30, 50):
                for sl in SLS:
                    st_ = run(hold_s=bs, tp=tp, sl=sl)
                    cells.append(("TP +%d%% SL -%d%% bs %d s" % (tp, sl, bs), st_))
                    print(fmt("TP +%d%% SL -%d%% bs %d s" % (tp, sl, bs), st_))
        ok = [(n, x) for n, x in cells if x and x["h1"] > 0 and x["h2"] > 0 and x["med"] > 0]
        print("cells with positive half1 AND half2 mean AND positive median, best trimmed mean first (in-sample pick):")
        for n, x in sorted(ok, key=lambda z: -z[1]["tmean"])[:8]:
            print(fmt(n, x))
        if not ok:
            print("  none")

    big = a.big_sol
    has_c = [p for p in sample if p.rec.get("slotc_in_sol") is not None]
    if has_c:
        nob = [p for p in has_c if p.rec["slotc_in_sol"] < big]
        yb = [p for p in has_c if p.rec["slotc_in_sol"] >= big]
        print("\nsplit by SOL that entered the pool in the migration slot after the migration tx (>= %.0f SOL = a big "
              "first buy rode the migration; live 93Kw had none): none %d, big %d" % (big, len(nob), len(yb)))
        table(nob, "NO big buy in the migration slot (like live 93Kw)")
        table(yb, "BIG buy in the migration slot")
    table(sample, "ALL pools")

    lives = [r for r in recs if r.get("live_trade") and r.get("live")]
    print("\nLIVE RIDE TRADES (model check: our tokens priced at the reserves just before our own sell vs what we got):")
    for r in lives:
        lv = r["live"]
        if not lv.get("b0") or lv.get("q0") is None or not lv.get("received"):
            print("  %s sell reserves unread" % (r.get("mint") or "?")[:8])
            continue
        gross = cp_out(lv["tokens"], lv["b0"], lv["q0"], r.get("boost") or 0, 0)
        got = lv["received"] / 1e9
        fee = (1 - got / gross) * 1e4 if gross else None
        p = Pool(r)
        d_sell = (lv.get("sell_slot") or 0) - r["mig_slot"]
        model = cp_out(lv["tokens"], *(p.end_at(d_sell - 1) or [0, lv["b0"], lv["q0"]])[1:3], r.get("boost") or 0,
                       a.fee_bps)
        t30 = p.end_at(int(30 / SLOT_S) + a.delay)
        v30 = cp_out(lv["tokens"], t30[1], t30[2], r.get("boost") or 0, a.fee_bps) if t30 else None
        print("  %s exit %-14s hold %ss sold +%.1f s after mig | got %.4f SOL, model %.4f, no-fee value %.4f -> "
              "implied fee incl. slippage %s bps | true net %+.4f | at +30 s the bag was worth %s SOL" % (
                  (r.get("mint") or "?")[:8], lv.get("exit"), lv.get("hold_s"), d_sell * SLOT_S, got, model, gross,
                  "%.0f" % fee if fee is not None else "?", lv.get("true_net_sol") or 0,
                  "%.4f" % v30 if v30 is not None else "?"))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("events")
    f.add_argument("--ride", default=None)
    f.add_argument("--out", default="tp-flows.jsonl")
    f.add_argument("--window", type=int, default=125)
    f.add_argument("--max-credits", type=int, default=150000)
    f.add_argument("--max-pages", type=int, default=300)
    f.add_argument("--n", type=int, default=0, help="first N sample pools only (probe)")
    r = sub.add_parser("report")
    r.add_argument("flows", nargs="?", default="tp-flows.jsonl")
    r.add_argument("--sol", type=float, default=1.0)
    r.add_argument("--fee-bps", type=float, default=125)
    r.add_argument("--tip", type=float, default=0.005)
    r.add_argument("--delay", type=int, default=1)
    r.add_argument("--grad2", default=None, help="flows-grad2.jsonl[.gz] (fetch_grad --migrations-only): no RPC, "
                                                "replaces the tp-flows file")
    r.add_argument("--big-sol", type=float, default=5.0, help="SOL into the pool in the migration slot = big buy")
    r.add_argument("--no-boost", action="store_true", help="with --grad2: price without the boost guess")
    a = ap.parse_args()
    (cmd_fetch if a.cmd == "fetch" else cmd_report)(a)


if __name__ == "__main__":
    sys.exit(main())
