#!/usr/bin/env python3
"""gradmiss.py (12-18, Jerome: '45 migrations got through, we're missing a lot'). READ-ONLY, box.

Every migration grad_watch saw since --since (UTC HH:MM today, or epoch) is put in one class:
  fail/repeat   verify cls != ok (failed migrate attempt, late repeat, stray migrate on an old pool, no pool)
  unverified    no verify row yet (grad_watch verifies ~20 s after the migration)
  small         real migration but seed SOL outside 50-100 (not a standard ~85 SOL curve; under GRAD_MIN_CURVE_SOL)
  REAL          standard migration -> on chain (~5 credits): the tx that completed the curve and the SOL it paid in
For each REAL one, what our runner saw (grad-ride.jsonl): fired / complete push seen (first_seen vs the complete
push slot) / migration on a watched curve, and a verdict:
  same tx       the completing buy and the migration are one tx (pump v3 buy that migrates): nothing to land between
  jump X SOL    the final buy paid X SOL > --window (GRAD_COMPLETE_MAX_SOL 1): the curve never sat inside our window
  MISS          final buy <= --window: the curve sat inside our window and we did not fire (feed or runner)
Checkpoint: one row per migration in --out (rerun skips done ones). RPC url from env RPC (source ~/.shredenv).

  cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; PYTHONPATH=/root/ls ~/sv/bin/python -u gradmiss.py --since 05:22
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import sys
import time
import urllib.request
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

WSOL = "So11111111111111111111111111111111111111112"


def rpc_fn(url):
    def rpc(method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        for i in range(4):
            try:
                req = urllib.request.Request(url, body, {"content-type": "application/json"})
                r = json.load(urllib.request.urlopen(req, timeout=20))
                if "error" in r:
                    raise RuntimeError(str(r["error"])[:120])
                return r.get("result")
            except Exception:   # noqa: BLE001
                if i == 3:
                    raise
                time.sleep(1.0 + i)
    return rpc


def since_epoch(s):
    if ":" in s:
        h, m = s.split(":")
        d = time.gmtime()
        return calendar.timegm((d.tm_year, d.tm_mon, d.tm_mday, int(h), int(m), 0))
    return float(s)


def rows(path):
    try:
        with open(path) as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except FileNotFoundError:
        return


def quote_in(tx, curve):
    """SOL the tx paid into the curve: curve lamport change + WSOL balances owned by the curve. Lamports."""
    if not tx:
        return None
    msg = tx["transaction"]["message"]
    keys = [k if isinstance(k, str) else k.get("pubkey") for k in msg.get("accountKeys") or []]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    keys += list(la.get("writable") or []) + list(la.get("readonly") or [])
    meta = tx.get("meta") or {}
    d = 0
    if curve in keys:
        i = keys.index(curve)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pre) and i < len(post):
            d += post[i] - pre[i]

    def wsol(bals):
        return sum(int((b.get("uiTokenAmount") or {}).get("amount") or 0) for b in bals or []
                   if b.get("owner") == curve and b.get("mint") == WSOL)
    d += wsol(meta.get("postTokenBalances")) - wsol(meta.get("preTokenBalances"))
    return d


def pump_curve_buys(logs, pump):
    """'Instruction: Buy*' log lines emitted while the pump (bonding curve) program is on top of the call stack
    (pump_amm's pool Buy logs the same text, so the stack decides). Pure."""
    stack, out = [], []
    for x in logs or []:
        if x.startswith("Program ") and " invoke [" in x:
            stack.append(x.split()[1])
        elif x.startswith("Program ") and (x.endswith(" success") or " failed" in x):
            if stack:
                stack.pop()
        elif x.startswith("Program log: Instruction: Buy") and stack and stack[-1] == pump:
            out.append(x)
    return out


def get_tx(rpc, sig):
    return rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                        "commitment": "confirmed"}])


def onchain(rpc, curve, mig_sig, mig_slot):
    import grad_arm as ga   # type: ignore
    out = {}
    mtx = get_tx(rpc, mig_sig)
    logs = ((mtx or {}).get("meta") or {}).get("logMessages") or []
    buys = pump_curve_buys(logs, ga.gc.PUMP)
    out["mig_tx_buy_logs"] = buys[:3]
    if buys:          # a pump curve buy inside the migration tx = buy + migrate in one tx (nothing to land between)
        out["same_tx"] = True
        return out
    sp = ga.slot_position(rpc, curve, mig_sig, mig_slot)
    out.update({k: sp.get(k) for k in ("complete_sig", "complete_slot", "complete_idx", "mig_idx", "idx_gap",
                                       "mig_after_complete_slots")})
    if sp.get("complete_sig"):
        q = quote_in(get_tx(rpc, sp["complete_sig"]), curve)
        out["final_buy_sol"] = None if q is None else round(q / 1e9, 4)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=None, help="UTC HH:MM today or epoch (default: 2 h ago)")
    ap.add_argument("--events", default="grad-events.jsonl")
    ap.add_argument("--ride", default="grad-ride.jsonl")
    ap.add_argument("--out", default="gradmiss.jsonl")
    ap.add_argument("--window", type=float, default=1.0, help="GRAD_COMPLETE_MAX_SOL")
    ap.add_argument("--no-chain", action="store_true")
    a = ap.parse_args()
    t0 = since_epoch(a.since) if a.since else time.time() - 7200
    import grad_arm as ga   # type: ignore
    rpc = None if a.no_chain else rpc_fn(os.environ["RPC"])

    migs, ver = [], {}
    for r in rows(a.events):
        if r.get("kind") == "migration" and (r.get("seen_ts") or 0) >= t0:
            migs.append(r)
        elif r.get("kind") == "verify":
            ver[r.get("pool")] = r
    lag, smig, fired = {}, {}, {}
    for r in rows(a.ride):
        k = r.get("kind")
        if k == "garm_ws_lag":
            lag[r.get("curve")] = r
        elif k == "garm_shred_mig":
            smig.setdefault(r.get("curve"), r)
        elif k in ("garm", "garm_trade") and r.get("curve"):
            fired.setdefault(r["curve"], r)
    done = {r.get("pool"): r for r in rows(a.out)}

    cls = Counter()
    verdicts = Counter()
    lines = []
    for m in migs:
        pool, mint = m.get("pool"), m.get("mint")
        v = ver.get(pool)
        if v is None:
            cls["unverified"] += 1
            continue
        if not v.get("ok"):
            cls["fail/repeat (%s)" % v.get("cls")] += 1
            continue
        seed = (v.get("seed_sol") or 0) / 1e9
        if not 50 <= seed <= 100:
            cls["small (seed %s SOL)" % ("<1" if seed < 1 else "1-50" if seed < 50 else ">100")] += 1
            continue
        cls["REAL"] += 1
        curve = ga.curve_of(mint)
        row = done.get(pool)
        if row is None:
            row = {"pool": pool, "mint": mint, "curve": curve, "mig_slot": v.get("tx_slot"), "mig_sig": v.get("sig"),
                   "seed_sol": round(seed, 2), "seen_ts": m.get("seen_ts")}
            if rpc and v.get("sig"):
                try:
                    row.update(onchain(rpc, curve, v["sig"], v.get("tx_slot")))
                except Exception as e:   # noqa: BLE001
                    row["chain_error"] = repr(e)[:160]
            if not row.get("chain_error"):
                with open(a.out, "a") as f:      # checkpoint: one row per migration, rerun skips it
                    f.write(json.dumps(row) + "\n")
        lg, fr, sm = lag.get(curve), fired.get(curve), smig.get(curve)
        seen_open = bool(lg and lg.get("first_push_slot") is not None and lg.get("ws_slot") is not None
                         and lg["first_push_slot"] < lg["ws_slot"])
        fb = row.get("final_buy_sol")
        if fr:
            vd = "FIRED (%s %s)" % (fr.get("kind"), fr.get("skip") or fr.get("exit") or "")
        elif row.get("same_tx"):
            vd = "same tx (buy+migrate)"
        elif fb is None:
            vd = "unknown (%s)" % (row.get("chain_error") or "no completing tx found")
        elif fb > a.window:
            vd = "jump > %.1f SOL" % a.window
        else:
            vd = "MISS (final buy <= window)"
        verdicts[vd.split(" (")[0] if not vd.startswith("jump") else vd] += 1
        lines.append("%s %s seed %5.1f | final buy %s SOL%s | ours: complete push %s, seen open %s, mig on watched %s | %s"
                     % (time.strftime("%H:%M:%S", time.gmtime(row.get("seen_ts") or 0)), (mint or "")[:8], seed,
                        fb, (" same slot gap %s" % row.get("idx_gap")) if row.get("idx_gap") is not None else
                        (" +%s slots" % row.get("mig_after_complete_slots")
                         if row.get("mig_after_complete_slots") is not None else ""),
                        "yes" if lg else "no", seen_open, "yes" if sm else "no", vd))

    print("since %s UTC: %d migrations seen by grad_watch" % (time.strftime("%H:%M", time.gmtime(t0)), len(migs)))
    for k, n in cls.most_common():
        print("  %-28s %d" % (k, n))
    print("REAL migrations, verdict:")
    for k, n in verdicts.most_common():
        print("  %-28s %d" % (k, n))
    fbs = sorted(r.get("final_buy_sol") for r in rows(a.out) if r.get("final_buy_sol") is not None)
    if fbs:
        print("final (completing) buy SOL: median %.2f | <= 1 SOL %d | 1-3 %d | 3-10 %d | > 10 %d (of %d)" % (
            fbs[len(fbs) // 2], sum(x <= 1 for x in fbs), sum(1 < x <= 3 for x in fbs), sum(3 < x <= 10 for x in fbs),
            sum(x > 10 for x in fbs), len(fbs)))
    print("per migration:")
    for ln in lines:
        print("  " + ln)


if __name__ == "__main__":
    main()
