#!/usr/bin/env python3
"""12-18 Jerome: "I want to see the profit or loss we would have made at intervals from migration to our sell".

For every ride trade the sniper sold on the pool (garm_trade rows in grad-ride.jsonl with a landed pool sell), price
the bag at fixed marks after the winning migration (+0 / 5 / 10 / 15 / 20 / 30 / 45 / 60 / 90 / 120 / 180 / 240 /
300 s, only marks before our sell) and give the trade's net P&L had we sold there; our real sell is the last point.
Same reads as ridepool.py / hold_after: at each mark the newest successful pool tx at or before (migration block time +
mark) that shows both pool reserves (Helius getTransactionsForAddress, blockTime filter, 25 full txs, ~10 credits),
and the bag priced constant-product into its post reserves + the pool boost.

    net at mark = true net of the trade + (what the bag fetched in our sell, after pool fees) x (value at mark /
                  value at our sell - 1)

so buy cost, buy and sell tips, tx fees and the token-account rent stay as they were, and the pool fee is taken at the
same rate as in our real sell. % = net / SOL put in (SOL received from the sell - true net). Others' flow taken as is
(our bag was not in the pool yet, nothing to undo).

READ-ONLY: never sends a tx, never touches grad_arm.py or its file. Each trade is computed once and appended to its
own file grad-marks.jsonl (kind garm_ride_marks; a row = done, so a restart resumes); gradship.py ships that file to
the dashboard's Grad sniper tab. A trade whose reads fail is retried each pass, after MAX_TRIES an error row is kept.

    cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; nohup nice -n 10 ~/sv/bin/python -u gradmarks.py run > gradmarks.log 2>&1 & echo started
    ~/sv/bin/python -u gradmarks.py once [--mint PREFIX] [--no-write]     # one pass, prints every trade

Needs grad_arm.py / grad_probe.py beside it (the sniper's dir) for the RPC and pool parsing.
"""
import fcntl
import json
import os
import sys
import time

MARKS = (0, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300)
PASS_S = 20
MAX_TRIES = 5
HERE = os.path.dirname(os.path.abspath(__file__))
SRC = "grad-ride.jsonl"
OUT = "grad-marks.jsonl"


def _rows(path):
    out = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
    except OSError:
        pass
    return out


def todo(src_rows, done):
    """Ride trades with a landed pool sell and no marks row yet: [(trade row, mig slot)]."""
    afters = {r["sell_sig"]: r for r in src_rows if r.get("kind") == "garm_ride_after" and r.get("sell_sig")}
    out = []
    for r in src_rows:
        if r.get("kind") != "garm_trade" or not r.get("ride"):
            continue
        sell = r.get("sell") or {}
        sig = sell.get("sell_sig")
        if not sig or sell.get("on_curve") or sig in done or r.get("true_net_sol") is None:
            continue
        mig = (afters.get(sig) or {}).get("mig_slot") or (r.get("mig_seen") or {}).get("slot")
        out.append((r, mig))
    return out


def _mark_view(ga, rpc, pool, mint, bt, sell_slot, mig_slot, n=25):
    """Newest successful pool tx at or before blockTime bt, before our sell, showing both reserves."""
    res = rpc("getTransactionsForAddress", [pool, {
        "transactionDetails": "full", "sortOrder": "desc", "limit": n, "encoding": "json",
        "maxSupportedTransactionVersion": 1, "filters": {"blockTime": {"lte": int(bt)}, "status": "succeeded"}}]) or {}
    for x in res.get("data") or []:
        if (x.get("meta") or {}).get("err") or (x.get("slot") or 0) >= sell_slot:
            continue
        if mig_slot and (x.get("slot") or 0) < mig_slot:
            return x, None, "newest pool tx is before the migration"
        v = ga._tx_pool_view(x, pool, mint)
        if v.get("b1") is not None and v.get("q1") is not None:
            return x, v, None
    return None, None, "no pool tx with reserves in the newest %d" % n


def marks_for(trade, mig_slot, rpc, me, account, ga, marks=MARKS):
    """One garm_ride_marks row for one ride trade (raises on RPC errors so the pass retries it)."""
    sell = trade.get("sell") or {}
    sig, mint = sell["sell_sig"], trade.get("mint")
    net = float(trade["true_net_sol"])
    out = {"kind": "garm_ride_marks", "v": 1, "sell_sig": sig, "mint": mint, "curve": trade.get("curve"),
           "true_net_sol": net, "mig_slot": mig_slot, "marks": []}
    if not mig_slot:
        out["error"] = "no migration slot on the trade"
        return out
    tx = rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                      "commitment": "confirmed"}])
    if not tx or (tx.get("meta") or {}).get("err"):
        out["error"] = "sell tx not found / failed"
        return out
    pool = ga._sell_pool(tx, mint, me)
    if not pool:
        out["error"] = "pool not found in the sell tx"
        return out
    v = ga._tx_pool_view(tx, pool, mint)
    if None in v.values():
        out.update(pool=pool, error="pool balances missing in the sell tx")
        return out
    tok, paid = v["b1"] - v["b0"], v["q0"] - v["q1"]
    if tok <= 0 or paid <= 0:
        out.update(pool=pool, error="sell tx did not move the pool as a sell")
        return out
    boost = (ga.gc_pool_virtual_quote(account(pool, "confirmed")) if account else None) or 0
    bd = ga._sell_breakdown(tx, pool, me)
    got = ga._received_sol(tx, me)
    bag = paid - bd["pool_fee"]                         # what the bag fetched after pool fees (tips paid either way)
    val0 = ga.cp.amount_out(tok, v["b0"], v["q0"] + boost, 0)
    mig_bt = rpc("getBlockTime", [int(mig_slot)])
    sell_bt, sell_slot = tx.get("blockTime"), tx.get("slot")
    cost = (got / 1e9 - net) if got else None
    out.update(pool=pool, sell_slot=sell_slot, sell_bt=sell_bt, mig_bt=mig_bt, tokens=tok,
               boost_sol=round(boost / 1e9, 4), pool_fee_pct=round(100 * bd["pool_fee"] / paid, 3),
               tips_sol=round(bd["tips"] / 1e9, 6), cost_sol=round(cost, 6) if cost else None,
               hold_s=(sell_bt - mig_bt) if sell_bt and mig_bt else None)
    if not mig_bt or not sell_bt or not val0:
        out["error"] = "no block time for the migration / sell" if val0 else "zero value at our sell"
        return out
    for m in marks:
        if mig_bt + m >= sell_bt:
            break
        row = {"s": m}
        x, r, err = _mark_view(ga, rpc, pool, mint, mig_bt + m, sell_slot, int(mig_slot))
        if r is None:
            row["err"] = err
        elif r["b1"] <= 0:
            row["err"] = "empty base reserve"
        else:
            val = ga.cp.amount_out(tok, r["b1"], r["q1"] + boost, 0)
            n_m = net + bag / 1e9 * (val / val0 - 1)
            row.update(slot=x.get("slot"), bt=x.get("blockTime"), quote_sol=round(r["q1"] / 1e9, 3),
                       net_sol=round(n_m, 6), pct=round(100 * n_m / cost, 2) if cost else None)
        out["marks"].append(row)
    out["sell"] = {"s": out["hold_s"], "net_sol": round(net, 6),
                   "pct": round(100 * net / cost, 2) if cost else None}
    return out


def fmt(row):
    pts = " | ".join("+%ss %s" % (x["s"], "%+.4f (%+.1f%%)" % (x["net_sol"], x["pct"] or 0)
                                  if x.get("net_sol") is not None else x.get("err")) for x in row.get("marks") or [])
    s = row.get("sell") or {}
    return "%s pool %s hold %ss fee %s%% | %s | SELL +%ss %+.4f%s" % (
        (row.get("mint") or "")[:8], (row.get("pool") or "")[:8], row.get("hold_s"), row.get("pool_fee_pct"),
        row.get("error") or pts, s.get("s"), row.get("true_net_sol") or 0,
        " (%+.1f%%)" % s["pct"] if s.get("pct") is not None else "")


def pass_once(d, rpc, me, account, ga, log=print, write=True, prefix=None, tries=None):
    tries = {} if tries is None else tries
    done = {r["sell_sig"] for r in _rows(os.path.join(d, OUT)) if r.get("sell_sig")}
    n = 0
    for trade, mig in todo(_rows(os.path.join(d, SRC)), done):
        if prefix and not (trade.get("mint") or "").startswith(prefix):
            continue
        sig = trade["sell"]["sell_sig"]
        try:
            row = marks_for(trade, mig, rpc, me, account, ga)
        except Exception as e:                           # noqa: BLE001 - RPC/network: retry next pass
            tries[sig] = tries.get(sig, 0) + 1
            log("%s read failed (%d/%d): %r" % ((trade.get("mint") or "")[:8], tries[sig], MAX_TRIES, e))
            if tries[sig] < MAX_TRIES:
                continue
            row = {"kind": "garm_ride_marks", "v": 1, "sell_sig": sig, "mint": trade.get("mint"),
                   "curve": trade.get("curve"), "true_net_sol": trade.get("true_net_sol"), "marks": [],
                   "error": "reads failed %d times: %s" % (MAX_TRIES, repr(e)[:120])}
        row["t"] = time.time()
        log(fmt(row))
        if write:
            with open(os.path.join(d, OUT), "a") as fh:
                fh.write(json.dumps(row) + "\n")
        n += 1
    return n


def main(argv=None):  # pragma: no cover - box I/O
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] not in ("run", "once"):
        print(__doc__)
        return 1
    d = HERE
    if "--dir" in a:
        d = a[a.index("--dir") + 1]
    sys.path.insert(0, d)
    import grad_arm as ga
    import grad_probe as gp
    p = gp.GradProbe.from_env(start=False)
    prefix = a[a.index("--mint") + 1] if "--mint" in a else None
    if a[0] == "once":
        n = pass_once(d, p.rpc, p.b.me, p.account, ga, write="--no-write" not in a, prefix=prefix)
        print("done: %d trade(s)" % n)
        return 0
    lock = open("/tmp/gradmarks.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("gradmarks already running")
        return 1
    print("gradmarks: %s -> %s every %d s" % (os.path.join(d, SRC), os.path.join(d, OUT), PASS_S), flush=True)
    tries = {}
    while True:
        try:
            pass_once(d, p.rpc, p.b.me, p.account, ga, log=lambda s: print(s, flush=True), tries=tries)
        except Exception as e:                           # noqa: BLE001 - keep the loop alive
            print("pass error: %r" % e, flush=True)
        time.sleep(PASS_S)


if __name__ == "__main__":
    sys.exit(main())
