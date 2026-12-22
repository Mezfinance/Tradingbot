#!/usr/bin/env python3
"""Why shred-fired ride buys fail 6002 (12-21, Jerome: 'we can't land ahead of a big buy that we react to').

Read-only. Needs gradnobag.py beside it (RPC helpers). RPC from env (set -a; . ~/.shredenv; set +a).

  1. Shred ride fires by outcome, split OLD send (staked then Sender) vs NEW send lanes (grad_arm 788a75ad: send
     results carry q_ms), so the parallel send can be judged: fires, bag, 6002, 6005, other errors.
  2. Per 6002 shred fire in the last --hours (newest --n): what we predicted (WS remainder before the shred buy,
     remainder after it, the shred buy: buyer / kind / amount / block position, chained = predicted on top of
     earlier shred buys of the same slot), the garm_shred_seen rows of that curve in that slot, then EVERY curve
     tx (failed ones too) from the shred slot to our landing in block order: slot, block index, kind, ok / error,
     payer, curve SOL change, tokens left before / after. TRIGGER = the shred buyer's tx, OURS = our buy.
     Verdict: trigger failed on chain / trigger not found / trigger ok but left more than predicted / a sell
     landed between the trigger and us.
     ~1-4 getSignaturesForAddress + 1 getBlock per slot + 1 getTransaction per curve tx (~10-40 credits / fire).
     12-21 v2 (7 of 7 'trigger not found'): then the shred slot's FULL block (failed txs too): every tx listing the
     curve or the shred buyer (payer, signers, error, pump instruction) or 'block not available' (skipped slot =
     the shred came from a block the cluster dropped), plus the buyer's own txs shred slot..+150 (landed later?).
     Section 1 adds 'none' (no send reply recorded) and 1b = fires / bags / 6002 per trigger buyer.

usage: gradshredfail.py [grad-ride.jsonl] [--hours 6] [--n 10]
"""
import json
import os
import sys
import time
import urllib.request
from collections import Counter

import gradnobag as nb


def code(r):
    return nb.err_code(r.get("landed_err"))


def send_tag(r):
    """new = send results carry q_ms (grad_arm 788a75ad lanes); old = results without; none = no reply recorded
    (12-21: the lanes reply on their own thread, so a row written before any reply has an empty list)."""
    sr = [s for s in (r.get("send_results") or []) if isinstance(s, dict)]
    if not sr:
        return "none"
    return "new" if any("q_ms" in s for s in sr) else "old"


def is_new_send(r):
    return send_tag(r) == "new"


def rpc_full(method, params):
    """-> (result, error message): nb.rpc drops the error, and 'slot skipped' IS the answer here."""
    req = urllib.request.Request(os.environ["RPC"], json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(), {"Content-Type": "application/json"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as f:
                d = json.loads(f.read())
            e = d.get("error")
            return d.get("result"), (("%s %s" % (e.get("code"), e.get("message"))) if isinstance(e, dict) else e)
        except Exception as e:  # noqa: BLE001
            err = repr(e)[:120]
            time.sleep(1 + i)
    return None, err


def block_scan(slot, curve, buyer, pos):
    """12-21 (7 of 7 'trigger not found'): read the SHRED SLOT's whole block (failed txs included) and list every
    tx that lists the curve, with payer, whether the shred buyer signs / is listed, error, pump instruction.
    Block missing (skipped / not confirmed) = the shred came from a block the cluster dropped."""
    res, err = rpc_full("getBlock", [slot, {"encoding": "json", "transactionDetails": "full", "rewards": False,
                                            "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}])
    if res is None:
        print("   BLOCK %s: NOT AVAILABLE (%s)" % (slot, err))
        return "block %s" % ("skipped / dropped" if err and ("skipped" in err.lower() or "-3200" in err)
                              else "unreadable")
    txs = res.get("transactions") or []
    print("   BLOCK %s: %d txs (shred pos of the trigger %s)" % (slot, len(txs), pos))
    hit_buyer, rows = False, 0
    for i, t in enumerate(txs):
        msg = (t.get("transaction") or {}).get("message") or {}
        meta = t.get("meta") or {}
        keys = list(msg.get("accountKeys") or [])
        la = meta.get("loadedAddresses") or {}
        allk = keys + list(la.get("writable") or []) + list(la.get("readonly") or [])
        buyer_in = bool(buyer) and buyer in allk
        if curve not in allk and not buyer_in:
            continue
        rows += 1
        nsig = (msg.get("header") or {}).get("numRequiredSignatures") or 1
        logs = " ".join(meta.get("logMessages") or [])
        ins = [x.split("Instruction: ")[1].split()[0] for x in (meta.get("logMessages") or []) if "Instruction: " in x]
        pump = [x for x in ins if x.startswith(("Buy", "Sell", "Migrate"))]
        hit_buyer = hit_buyer or buyer_in
        print("   idx %4d %s curve %s buyer %s payer %s signers %s err %s | %s | sig %s" % (
            i, "OK  " if not meta.get("err") else "FAIL", "Y" if curve in allk else "-",
            ("SIGNS" if buyer in keys[:nsig] else "listed") if buyer_in else "-", (keys[0] if keys else "?")[:8],
            ",".join(k[:6] for k in keys[:nsig]), json.dumps(meta.get("err"))[:60] if meta.get("err") else "-",
            "/".join(pump[:3]) or ("pump" if "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P" in logs else "no pump ix"),
            ((t.get("transaction") or {}).get("signatures") or ["?"])[0][:16]))
    if not rows:
        print("   (no tx in this block lists the curve or the shred buyer)")
    return "in block, buyer %s" % ("present" if hit_buyer else "ABSENT")


def buyer_history(buyer, lo, hi):
    """Did the shred buyer land ANY tx from the shred slot to +150 slots (landed later / elsewhere / never)?"""
    if not buyer:
        return
    page = nb.rpc("getSignaturesForAddress", [buyer, {"limit": 1000, "commitment": "confirmed"}]) or []
    near = [s for s in page if lo <= (s.get("slot") or 0) <= hi]
    oldest = page[-1].get("slot") if page else None
    print("   buyer %s txs in slots %s..%s: %d (%s)%s" % (
        buyer[:8], lo, hi, len(near), ", ".join("%s%s" % (s.get("slot"), " FAIL" if s.get("err") else "")
                                                for s in sorted(near, key=lambda s: s.get("slot") or 0)[:8]),
        "" if not page or (oldest or 0) <= lo else "  [page reached only slot %s: busy wallet]" % oldest))


def curve_txs(curve, lo, hi):
    """Every curve tx (ok AND failed) with lo <= slot <= hi, oldest first."""
    out, before = [], None
    for _ in range(4):
        p = [curve, {"limit": 1000, "commitment": "confirmed"}]
        if before:
            p[1]["before"] = before
        page = nb.rpc("getSignaturesForAddress", p) or []
        if not page:
            break
        out += [s for s in page if lo <= (s.get("slot") or 0) <= hi]
        if (page[-1].get("slot") or 0) < lo:
            break
        before = page[-1]["signature"]
    uniq = {s["signature"]: s for s in out}
    return sorted(uniq.values(), key=lambda s: s.get("slot") or 0)


def block_idx(slot, sig):
    try:
        return nb.block_sigs(slot).index(sig)
    except ValueError:
        return None


def main(a):
    path = next((x for x in a if not x.startswith("--") and not x.replace(".", "").isdigit()), "grad-ride.jsonl")

    def opt(k, d):
        return type(d)(a[a.index(k) + 1]) if k in a else d
    hours, n_show = opt("--hours", 6.0), opt("--n", 10)
    rows = []
    with open(path) as f:
        for ln in f:
            if '"garm_trade"' in ln or '"garm_shred_seen"' in ln:
                try:
                    rows.append(json.loads(ln))
                except Exception:  # noqa: BLE001
                    pass
    since = time.time() - hours * 3600
    trades = [r for r in rows if r.get("kind") == "garm_trade" and r.get("ride") and r.get("trigger") == "shred"]
    seen = [r for r in rows if r.get("kind") == "garm_shred_seen"]

    print("== 1. shred ride fires by outcome (whole file), OLD send vs NEW send lanes")
    for tag in ("old", "new", "none"):
        rs = [r for r in trades if send_tag(r) == tag]
        c = Counter()
        for r in rs:
            if r.get("tokens"):
                c["bag"] += 1
            elif r.get("landed_slot") is None:
                c["never landed"] += 1
            else:
                c["no bag, err %s" % code(r)] += 1
        t0 = min((r.get("t") or 0 for r in rs), default=0)
        print("  %-4s send: %d fires since %s UTC | %s" % (
            tag, len(rs), time.strftime("%m-%d %H:%M", time.gmtime(t0)) if t0 else "-",
            ", ".join("%s %d" % kv for kv in c.most_common()) or "none"))

    print("\n== 1b. shred ride fires by TRIGGER BUYER (whole file): fires / bag / 6002 / other, shred kind + size")
    by = {}
    for r in trades:
        b = (r.get("shred_buyer") or "?")[:8]
        c = by.setdefault(b, Counter())
        c["fires"] += 1
        c["bag" if r.get("tokens") else ("6002" if code(r) == 6002 else "other")] += 1
        c["sol_%s" % r.get("shred_kind")] += 1
    for b, c in sorted(by.items(), key=lambda kv: -kv[1]["fires"]):
        print("  %-8s fires %2d bag %2d 6002 %2d other %2d" % (b, c["fires"], c["bag"], c["6002"], c["other"]))
    print("  bag rows: " + "; ".join("%s %s %s a0 %s rem %.2f->%.2f" % (
        time.strftime("%m-%d %H:%M", time.gmtime(r.get("t") or 0)), (r.get("shred_buyer") or "?")[:8],
        r.get("shred_kind"), r.get("shred_amount"), r.get("rem_sol") or 0, r.get("rem_sol_after") or 0)
        for r in trades if r.get("tokens")))

    fails = [r for r in trades if code(r) == 6002 and (r.get("t") or 0) >= since][-n_show:]
    print("\n== 2. 6002 shred fires in the last %.1f h: %d (newest %d shown)" % (hours, len(fails), len(fails)))
    verdicts = Counter()
    for r in fails:
        curve, s, land = r.get("curve"), r.get("slot"), r.get("landed_slot")
        buyer = r.get("shred_buyer") or ""
        print("\n%s UTC mint %s curve %s | WS rem %.3f SOL (ws slot %s) -> predicted after shred buy %.3f | shred slot %s "
              "pos %s buyer %s kind %s amount %s | ours landed %s (%s slots after shred) %s" % (
                  time.strftime("%H:%M:%S", time.gmtime(r.get("t") or 0)), (r.get("mint") or "")[:8], curve[:8],
                  r.get("rem_sol") or 0, r.get("ws_slot"), r.get("rem_sol_after") or 0, s, r.get("shred_pos"),
                  buyer[:8], r.get("shred_kind"), r.get("shred_amount"), land, (land - s) if land and s else "?",
                  send_tag(r) + " send"))
        for x in seen:
            if x.get("curve") == curve and x.get("slot") == s:
                print("   seen: pos %s buyer %s kind %s a0 %s chained %s rem_ws %s -> rem_after %s out %s" % (
                    x.get("pos"), (x.get("buyer") or "")[:8], x.get("bkind"), x.get("a0"), x.get("chained"),
                    x.get("rem_ws"), x.get("rem_after"), x.get("out")))
        if not (curve and s and land):
            verdicts["no slots in row"] += 1
            continue
        txs = curve_txs(curve, s, land)
        trig, between_sell, ours_seen = None, False, False
        for t in sorted(txs, key=lambda t: (t.get("slot") or 0, block_idx(t["slot"], t["signature"]) or 0)):
            info = nb.tx_info(t["signature"], curve=curve)
            idx = block_idx(t["slot"], t["signature"])
            mark = ""
            if t["signature"] == r.get("landed_sig"):
                mark, ours_seen = "OURS", True
            elif buyer and (info.get("payer") or "").startswith(buyer[:32]) and trig is None and info["kind"] == "buy":
                mark, trig = "TRIGGER", dict(info, slot=t.get("slot"), idx=idx, err=t.get("err") or info.get("err"))
            elif trig is not None and not ours_seen and info.get("kind") == "sell" and not t.get("err"):
                between_sell = True
            print("   %s %-7s slot %s idx %s %s %s" % (
                "OK  " if not t.get("err") else "FAIL", mark, t.get("slot"), idx,
                ("err %s" % nb.err_name(nb.err_code(t.get("err")))) if t.get("err") else "", nb.fmt_tx(info)))
        if trig is None:
            v = "trigger tx not found on chain (%s)" % block_scan(s, curve, buyer, r.get("shred_pos"))
            buyer_history(buyer, s, s + 150)
        elif trig.get("err"):
            v = "trigger FAILED on chain (%s)" % nb.err_name(nb.err_code(trig["err"]))
        elif between_sell:
            v = "trigger ok, a sell landed between it and us"
        else:
            v = "trigger ok, left %s tokens after it vs predicted %s (prediction wrong?)" % (
                trig.get("left_post"), r.get("rt"))
        verdicts[v.split(", left")[0] if trig is None else v.split(" (")[0].split(", left")[0]] += 1
        print("   VERDICT: " + v)
    print("\n== verdicts: " + (", ".join("%s %d" % kv for kv in verdicts.most_common()) or "none"))


if __name__ == "__main__":
    main(sys.argv[1:])
