#!/usr/bin/env python3
"""Why ride fires end as 'no bag' (12-20, Jerome: 'we seem to be missing a lot of the 1.5 sol trades to no bag').

Read-only. Reads grad-ride.jsonl (garm_trade ride rows + skip rows) since --hours ago and prints:
  1. outcome counts: BAG / no bag (our buy landed with an error, by error) / no bag (our buy never landed)
  2. ride skips by reason in the same window
  3. per no-bag trade: push slot, our landing slot + error, and the curve's successful txs from the push slot
     to our landing (or push + 30 when we never landed): how many, the first one's slot / payer / signature,
     i.e. who got the curve before us and how many slots ahead.
RPC from env RPC (set -a; . ~/.shredenv; set +a). ~1 getSignaturesForAddress + up to 2 getTransaction per no-bag.

  4. --slot (12-20, Jerome: 'we need an intra-slot view'): per no-bag, every successful curve tx from the push
     slot to our landing in block order (getBlock signature index = execution order), then OUR tx's index in its
     block: for each tx the payer, buy / migrate, CU price (micro-lamports per CU), CU limit, priority fee, fee,
     Jito / Sender tips paid inside the tx, and Jito tips paid by a neighbour tx (+-2 in the block, same signer =
     same bundle likely); the rival that completed the curve = the last successful non-migrate curve tx before
     ours. Plus our own timing fields from the trade row (ms_queue / ms_prep / ms_signed, landed route) and the
     shred view of the curve from its garm_ws_lag row (shred buys seen, a completing buy seen in shreds before
     the WS push: slot / position / ms into slot / how long before the push).
     ~1 getBlock per slot + ~4-8 getTransaction per no-bag.

usage: gradnobag.py [grad-ride.jsonl] [--hours 12] [--n 25] [--no-chain] [--slot]
"""
import json
import os
import sys
import time
import urllib.request
from collections import Counter

PUMP_ERR = {6002: "TooMuchSolRequired (price moved past max cost)", 6005: "BondingCurveComplete (someone completed first)",
            3012: "AccountNotInitialized", 1: "insufficient funds"}


def rpc(method, params):
    url = os.environ.get("RPC")
    if not url:
        raise SystemExit("RPC not set: run  set -a; . ~/.shredenv; set +a  first")
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read()).get("result")
        except Exception:  # noqa: BLE001
            time.sleep(1 + i)
    return None


def err_code(err):
    """{'InstructionError': [i, {'Custom': n}]} -> n; else str."""
    if not err:
        return None
    try:
        ie = err.get("InstructionError")
        if ie and isinstance(ie[1], dict) and "Custom" in ie[1]:
            return ie[1]["Custom"]
        return json.dumps(ie[1] if ie else err)[:60]
    except Exception:  # noqa: BLE001
        return str(err)[:60]


def err_name(code):
    return "%s %s" % (code, PUMP_ERR.get(code, "")) if isinstance(code, int) else str(code)


def payer(sig):
    tx = rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                      "commitment": "confirmed"}]) or {}
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    return keys[0] if keys else None


JITO_TIPS = {"96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
             "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
             "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
             "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"}
CB_PROG = "ComputeBudget111111111111111111111111111111"
WSOL_MINT = "So11111111111111111111111111111111111111112"
CURVE_LINE_RAW = 206_900_000 * 10**6   # curve token account at completion (1,000M supply - 793.1M sold), 6 dp
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BLOCKS, _TXS = {}, {}


def b58dec(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def block_sigs(slot):
    if slot not in _BLOCKS:
        r = rpc("getBlock", [slot, {"encoding": "json", "transactionDetails": "signatures", "rewards": False,
                                    "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}]) or {}
        _BLOCKS[slot] = r.get("signatures") or []
    return _BLOCKS[slot]


def gettx(sig):
    if sig not in _TXS:
        _TXS[sig] = rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                                 "commitment": "confirmed"}]) or {}
    return _TXS[sig]


def tx_info(sig, sender_tips=(), curve=None):
    """payer, CU price / limit, priority + total fee, tips paid in the tx (from balance deltas), buy / migrate."""
    tx = gettx(sig)
    if not tx:
        return {"sig": sig, "missing": True}
    msg = (tx.get("transaction") or {}).get("message") or {}
    meta = tx.get("meta") or {}
    keys = list(msg.get("accountKeys") or [])
    la = meta.get("loadedAddresses") or {}
    keys += list(la.get("writable") or []) + list(la.get("readonly") or [])
    price = limit = None
    for ix in msg.get("instructions") or []:
        try:
            if keys[ix["programIdIndex"]] != CB_PROG:
                continue
            d = b58dec(ix.get("data") or "")
        except Exception:  # noqa: BLE001
            continue
        if d[:1] == b"\x03" and len(d) >= 9:
            price = int.from_bytes(d[1:9], "little")
        elif d[:1] == b"\x02" and len(d) >= 5:
            limit = int.from_bytes(d[1:5], "little")
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    jito = sender = 0
    for i, k in enumerate(keys[:len(post)]):
        dl = post[i] - pre[i] if i < len(pre) else 0
        if dl > 0 and k in JITO_TIPS:
            jito += dl
        elif dl > 0 and k in sender_tips:
            sender += dl
    curve_dl = None
    if curve and curve in keys:
        i = keys.index(curve)
        if i < len(post) and i < len(pre):
            curve_dl = post[i] - pre[i]
    # 12-20: curve's own token account (owner == curve, not WSOL): tokens left = balance - 206.9M (completion line)
    left_pre = left_post = None
    for tag, bals in (("pre", meta.get("preTokenBalances")), ("post", meta.get("postTokenBalances"))):
        for bb in bals or []:
            if curve and bb.get("owner") == curve and bb.get("mint") != WSOL_MINT:
                v = int((bb.get("uiTokenAmount") or {}).get("amount") or 0) - CURVE_LINE_RAW
                if tag == "pre":
                    left_pre = v
                else:
                    left_post = v
    logs = " ".join(meta.get("logMessages") or [])
    kind = "MIGRATE" if "Instruction: Migrate" in logs else ("buy" if "Instruction: Buy" in logs else
                                                            ("sell" if "Instruction: Sell" in logs else "other"))
    prio = (price or 0) * (limit if limit is not None else 200_000 * max(1, len(msg.get("instructions") or []))) // 10**6
    return {"sig": sig, "payer": keys[0] if keys else None, "cu_price": price, "cu_limit": limit,
            "cu_used": meta.get("computeUnitsConsumed"), "prio_lam": prio, "fee_lam": meta.get("fee"),
            "jito_lam": jito, "sender_lam": sender, "kind": kind, "err": meta.get("err"), "curve_dl": curve_dl,
            "left_pre": left_pre, "left_post": left_post}


def fmt_tx(t):
    if t.get("missing"):
        return "tx unreadable"
    cs = (" curve %+.3f SOL" % (t["curve_dl"] / 1e9)) if t.get("curve_dl") is not None else ""
    if t.get("left_post") is not None:
        cs += " left %s->%s" % (_tok(t.get("left_pre")), _tok(t["left_post"]))
    return ("%-7s" + cs + " payer %s | CU price %s uL x limit %s (used %s) = prio %.6f SOL, fee %.6f | jito %.6f sender %.6f") % (
        t["kind"], (t["payer"] or "?")[:8], t["cu_price"], t["cu_limit"], t["cu_used"], (t["prio_lam"] or 0) / 1e9,
        (t["fee_lam"] or 0) / 1e9, t["jito_lam"] / 1e9, t["sender_lam"] / 1e9)


def _tok(raw):
    """raw token units (6 decimals) -> short text: '0' when the curve is at/over the line."""
    if raw is None:
        return "?"
    if raw <= 0:
        return "0" if raw == 0 else "0(%+.0f)" % (raw / 1e6)
    return "%.0f" % (raw / 1e6)


def neighbour_jito(slot, idx, payer_):
    """Jito tips paid by txs at idx-2..idx+2 of the block (bundle tip often sits in its own tx)."""
    out = []
    sigs = block_sigs(slot)
    for j in range(max(0, idx - 2), min(len(sigs), idx + 3)):
        if j == idx:
            continue
        t = tx_info(sigs[j])
        if t.get("jito_lam"):
            out.append("idx %d jito %.6f payer %s%s" % (j, t["jito_lam"] / 1e9, (t["payer"] or "?")[:8],
                                                      " (SAME signer)" if t["payer"] == payer_ else ""))
    return out


def slot_view(r, rows, ours, lag_row, sender_tips, notcomplete=False):
    """Intra-slot print for one no-bag (or curve-not-complete) trade."""
    curve = r.get("curve")
    land, lsig = r.get("landed_slot"), r.get("landed_sig")
    if not land or not lsig:
        print("      [slot] our buy never landed: no block position to compare")
        return
    seq = []
    for s in rows:
        b = block_sigs(s["slot"])
        seq.append((s["slot"], b.index(s["signature"]) if s["signature"] in b else 10**6, s["signature"], len(b)))
    seq.sort(key=lambda x: (x[0], x[1]))     # 12-20: block order (getSignatures pages come newest first)
    lb = block_sigs(land)
    li = lb.index(lsig) if lsig in lb else None
    before = [x for x in seq if x[0] < land or (x[0] == land and li is not None and x[1] < li)]
    after = [x for x in seq if x not in before]
    infos = {x[2]: tx_info(x[2], sender_tips, curve) for x in seq[:12]}
    # 12-20: the completer = first tx whose curve token account ends at/under the line; else last non-migrate rival
    comp = next((x for x in before if x[2] in infos and infos[x[2]].get("kind") != "MIGRATE"
                 and infos[x[2]].get("left_post") is not None and infos[x[2]]["left_post"] <= 0), None)
    if comp is None:
        comp = next((x for x in reversed(before) if x[2] in infos and infos[x[2]].get("kind") != "MIGRATE"), None)
    label = "LAST RIVAL TX BEFORE OURS" if notcomplete else "COMPLETED THE CURVE"
    if notcomplete:
        sells = [x for x in before if infos.get(x[2], {}).get("kind") == "sell"]
        cab = r.get("curve_after_buy") or {}
        print("      [slot] our buy did NOT complete: %d sell(s) landed between the push and our buy, curve SOL out %.3f;"
              " tokens left after our buy %s" % (len(sells), -sum((infos[x[2]].get("curve_dl") or 0) for x in sells) / 1e9,
                                                  cab.get("rt")))
    print("      [slot] curve txs in block order (push %s .. our landing %s):" % (r.get("slot"), land))
    for x in seq[:12]:
        tag = (" <= " + label) if comp and x[2] == comp[2] else ""
        print("        slot %s idx %4s/%-4s %s%s" % (x[0], x[1] if x[1] < 10**6 else "?", x[3], fmt_tx(infos[x[2]]), tag))
    mine = tx_info(lsig, sender_tips, curve)
    # 12-20 (3pku6G1X / C2mJP1L1: tokens left after a full ask): what the WS push said vs the chain before our buy
    print("      [left] push said %s tokens left (rt) | chain right before our buy %s | our ask %s | after ours %s" % (
        _tok(r.get("rt")), _tok(mine.get("left_pre")), _tok(r.get("ask_tokens") or r.get("exp_tokens")),
        _tok(mine.get("left_post"))))
    print("        slot %s idx %4s/%-4s %s <= OURS (route %s)" % (land, li if li is not None else "?", len(lb),
                                                                 fmt_tx(mine), r.get("landed_route")))
    if comp:
        same = comp[0] == land
        print("      [slot] %s %s%s; we were %s" % ("last rival" if notcomplete else "rival completer",
            "in OUR slot at idx %s, %s txs ahead of us" % (comp[1], (li - comp[1]) if li is not None else "?") if same
            else "%d slot(s) before our landing" % (land - comp[0]),
            "" if not infos[comp[2]].get("payer") else ", payer %s" % infos[comp[2]]["payer"][:8],
            "behind it"))
        ci, mi = infos[comp[2]], mine
        if ci.get("cu_price") is not None and mi.get("cu_price"):
            print("      [slot] CU price rival / ours = %.1fx; priority SOL rival %.6f vs ours %.6f; rival jito %.6f" % (
                ci["cu_price"] / mi["cu_price"], (ci["prio_lam"] or 0) / 1e9, (mi["prio_lam"] or 0) / 1e9,
                ci["jito_lam"] / 1e9))
        if comp[1] < 10**6:
            nj = neighbour_jito(comp[0], comp[1], ci.get("payer"))
            print("      [slot] Jito tips next to that tx: %s" % ("; ".join(nj) if nj else "none"))
        print("        https://solscan.io/tx/%s" % comp[2])
    else:
        print("      [slot] no successful curve tx before ours in block order%s" % (
            "" if notcomplete else " (completer not found in the window)"))
    tm = {k: r.get(k) for k in ("ms_queue", "ms_prep", "ms_signed", "trigger", "fee_sol") if r.get(k) is not None}
    sres = r.get("send_results")
    print("      [time] ours: %s%s" % (tm, (" send %s" % json.dumps(sres)[:200]) if sres else ""))
    if lag_row:
        u = lag_row.get("unwatched_cb")
        print("      [shred] ws_slot %s, first_push_slot %s, shred buys seen on this curve %s%s" % (
            lag_row.get("ws_slot"), lag_row.get("first_push_slot"), lag_row.get("shred_buys_seen"),
            ("; last top-level shred buy seen BEFORE the curve was watched (not necessarily the completer): "
             "slot %s pos %s %s ms into slot, %s ms before the first WS push" % (
                u.get("slot"), u.get("pos"), u.get("ms"), u.get("ms_before_push"))) if u else
            "; no top-level shred buy before the curve was watched"))
    else:
        print("      [shred] no garm_ws_lag row for this curve (shred feed down or curve below min SOL)")


def chain(curve, lo, hi, ours):
    """Successful curve txs with lo <= slot <= hi (newest-first pages, up to 4)."""
    out, before = [], None
    for _ in range(4):
        p = [curve, {"limit": 1000, "commitment": "confirmed"}]
        if before:
            p[1]["before"] = before
        page = rpc("getSignaturesForAddress", p) or []
        if not page:
            break
        for s in page:
            if lo <= (s.get("slot") or 0) <= hi and s.get("err") is None and s.get("signature") not in ours:
                out.append(s)
        if (page[-1].get("slot") or 0) < lo:
            break
        before = page[-1]["signature"]
    return sorted(out, key=lambda s: s.get("slot") or 0)


def main(a):
    path = next((x for x in a if not x.startswith("--") and x.endswith(".jsonl")), "grad-ride.jsonl")

    def opt(k, d):
        return type(d)(a[a.index(k) + 1]) if k in a else d
    hours, nshow, use_chain = opt("--hours", 12.0), opt("--n", 25), "--no-chain" not in a
    do_slot = "--slot" in a
    sender_tips = set()
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import creation_probe as _cp  # noqa: E402
        sender_tips = set(_cp.SENDER_TIPS)
    except Exception:  # noqa: BLE001
        pass
    lag = {}
    t_min = time.time() - hours * 3600
    trades, skips = [], Counter()
    for line in open(path):
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        t = r.get("t_wall") or r.get("ts") or r.get("t") or 0
        if t and t < t_min:
            continue
        if r.get("kind") == "garm_ws_lag":
            lag[r.get("curve")] = r
            continue
        if r.get("kind") == "garm_trade" and r.get("ride"):
            trades.append(r)
        elif r.get("skip") and (r.get("mode") in (None, "ride")) and r.get("skip") != "not armed":
            skips[r["skip"][:60]] += 1
    out = Counter()
    nobag, notc = [], []
    for r in trades:
        if r.get("tokens") and r.get("exit") == "curve_not_complete":
            out["BAG but curve NOT complete after our buy (sold back on the curve)"] += 1
            notc.append(r)
        elif r.get("tokens"):
            out["BAG"] += 1
        elif r.get("error") and not r.get("landed_slot"):
            out["no bag: exception " + r["error"][:50]] += 1
            nobag.append(r)
        elif r.get("landed_slot"):
            out["no bag: our buy LANDED with error " + err_name(err_code(r.get("landed_err")))] += 1
            nobag.append(r)
        else:
            out["no bag: our buy NEVER landed (resent 3 s, then waited)"] += 1
            nobag.append(r)
    print("== ride fires in the last %.0f h: %d" % (hours, len(trades)))
    for k, v in out.most_common():
        print("   %4d  %s" % (v, k))
    print("== ride skips (no fire) in the same window: %d" % sum(skips.values()))
    for k, v in skips.most_common(12):
        print("   %4d  %s" % (v, k))
    if not nobag and not notc:
        return 0
    print("== details: %d no-bag + %d curve-not-complete (newest %d each)  push = WS push slot we fired on" % (
        len(nobag), len(notc), nshow))
    gaps = []
    for r in sorted(nobag[-nshow:] + notc[-nshow:], key=lambda x: x.get("t") or 0):
        nc = r in notc
        curve, push, land = r.get("curve"), r.get("slot") or 0, r.get("landed_slot")
        ours = set()
        for v in r.get("variants") or []:
            ours.update(v.get("sigs") or [])
            if v.get("sig"):
                ours.add(v["sig"])
        line = ("NOT-COMPLETE " if nc else "NO-BAG ") + "%s %s rem %.3f SOL trig %s | push %s | land %s (%s) err %s" % (
            time.strftime("%m-%d %H:%M:%S", time.gmtime(r.get("t_wall") or r.get("t") or 0)), (r.get("mint") or "")[:8],
            r.get("rem_sol") or 0, r.get("trigger"), push, land, ("+%d" % (land - push)) if land and push else "-",
            (err_name(err_code(r.get("landed_err"))) if r.get("landed_err") else "none") if land else "never landed")
        print(line)
        if not (use_chain and curve and push):
            continue
        hi = land if land else push + 30
        rows = chain(curve, push, hi, ours)
        if not rows:
            print("      no other successful curve tx from push to %s" % hi)
            continue
        f = rows[0]
        if not nc:
            gaps.append((land or hi) - f["slot"])
        print("      %d other successful curve txs in slots %s..%s; first at %s (%s slots before our %s), payer %s" % (
            len(rows), push, hi, f["slot"], (land or hi) - f["slot"], "landing" if land else "window end",
            (payer(f["signature"]) or "?")[:8]))
        print("      https://solscan.io/tx/%s" % f["signature"])
        if do_slot:
            slot_view(r, rows, ours, lag.get(curve), sender_tips, notcomplete=nc)
    if gaps:
        gaps.sort()
        print("== first rival tx ahead of our landing by: median %s slots, min %s, max %s (n %d)" % (
            gaps[len(gaps) // 2], gaps[0], gaps[-1], len(gaps)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
