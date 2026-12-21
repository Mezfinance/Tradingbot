#!/usr/bin/env python3
"""Bundle tester latency read (12-21, Jerome: 'how many ms before us do they land?'). Read-only.

Per fired tester trade (grad-ride.jsonl crew rows with shred_fire), two kinds of numbers:

MEASURED (our side, from the row):
  mig_ms      ms into the migration slot when the runner saw the migration shred (from the slot's first shred)
  ms_prep     curve prep inside the check (only when the curve was not prepped yet)
  ms_signed   grad_arm: UDP receive -> buy signed (gates, variant, signing)
  send ms     HTTP round trip per route; staked is posted FIRST and Sender only after staked replies (sequential),
              so Sender's post starts staked-ms later
FORWARD (runner shred -> grad_arm UDP): not on crew rows; the median ms_fwd of garm_ws_lag rows (curve buys over the
  same UDP path) in the window is printed as an estimate.

ESTIMATED (their side): chain has no ms, only slot + block index. getBlock gives the leader's tx order and count N per
  slot; est ms into slot = idx / N x --slot-ms (400). A tx k slots later adds k x slot-ms. This assumes the leader's
  txs are spread evenly through the slot, which they are not exactly, so treat it as +-100 ms.
  Second anchor: the migration's own idx vs the measured mig_ms (shred time) prints how far the even-spread guess is
  off for that slot.

LEADER (12-21, coordinator: split post-to-landing by EU vs far leaders): leader of the landing slot from
  getSlotLeaders, its gossip IP from getClusterNodes, and the box's ping RTT to that IP (ICMP; many validators drop
  ping -> 'no reply'). RTT < 20 ms ~ central Europe from Nuremberg. SUMMARY splits our post -> landing by RTT band.
  12-21 send lanes (grad_arm parallel staked + Sender): rows with q_ms have Sender posted at signing + q_ms.

Needs gradcrewpm.py beside it (RPC helpers). RPC from env (set -a; . ~/.shredenv; set +a).
  ~/sv/bin/python -u gradcrewlat.py grad-ride.jsonl [--since EPOCH | --hours H] [--slot-ms 400] [--pages 20]
"""
import json
import re
import subprocess
import sys
import time

import gradcrewpm as pm


def med(v):
    v = sorted(x for x in v if isinstance(x, (int, float)))
    return v[len(v) // 2] if v else None


def f1(x, w=7):
    return ("%*.0f" % (w, x)) if isinstance(x, (int, float)) else ("%*s" % (w, "-"))


_LEAD, _NODES, _RTT = {}, {}, {}


def leader_of(url, slot):
    if slot not in _LEAD:
        res = pm.rpc(url, "getSlotLeaders", [slot, 1]) or [None]
        _LEAD[slot] = res[0]
    return _LEAD[slot]


def node_ip(url, ident):
    if not _NODES:
        for n in pm.rpc(url, "getClusterNodes", []) or []:
            g = n.get("gossip") or n.get("tpuQuic") or n.get("tpu") or ""
            _NODES[n.get("pubkey")] = g.rsplit(":", 1)[0] if g else None
        _NODES.setdefault("_loaded", True)
    return _NODES.get(ident)


def ping_ms(ip):
    if not ip:
        return None
    if ip not in _RTT:
        try:
            out = subprocess.run(["ping", "-c", "3", "-i", "0.2", "-W", "1", "-q", ip], capture_output=True,
                                 text=True, timeout=8).stdout
            m = re.search(r"= [\d.]+/([\d.]+)/", out)
            _RTT[ip] = float(m.group(1)) if m else None
        except Exception:      # noqa: BLE001
            _RTT[ip] = None
    return _RTT[ip]


def band(rtt):
    if rtt is None:
        return "no ping reply"
    return "< 20 ms (EU near)" if rtt < 20 else ("20-60 ms" if rtt < 60 else ">= 60 ms (far)")


def main():
    a = sys.argv[1:]
    path = a[0] if a and not a[0].startswith("--") else "grad-ride.jsonl"
    slot_ms = float(a[a.index("--slot-ms") + 1]) if "--slot-ms" in a else 400.0
    pages = int(a[a.index("--pages") + 1]) if "--pages" in a else 20
    rows = []
    with open(path, "rb") as f:
        for ln in f:
            try:
                rows.append(json.loads(ln))
            except ValueError:
                pass
    if "--since" in a:
        since = float(a[a.index("--since") + 1])
    elif "--hours" in a:
        since = time.time() - float(a[a.index("--hours") + 1]) * 3600
    else:
        sf = [r.get("t") for r in rows if r.get("mode") == "crew" and r.get("shred_fire")
              and isinstance(r.get("t"), (int, float))]
        since = (min(sf) - 1) if sf else time.time() - 6 * 3600
    fwd = [r.get("ms_fwd") for r in rows if r.get("kind") == "garm_ws_lag" and isinstance(r.get("t"), (int, float))
           and r["t"] >= since]
    fwd_med = med(fwd)
    print("since %s UTC; forward runner->grad_arm (curve-buy rows, est. for the migration): median %s ms (n %d)" % (
        time.strftime("%m-%d %H:%M", time.gmtime(since)), f1(fwd_med, 0), len([x for x in fwd if x is not None])))
    # every crew decision (fired or not) gives our own timing too
    dec = [r for r in rows if r.get("mode") == "crew" and isinstance(r.get("t"), (int, float)) and r["t"] >= since
           and r.get("ms_signed") is not None]
    print("crew decisions with a signed buy (fired + dry): %d  ms_signed median %s  p90 %s  max %s; ms_prep used %d" % (
        len(dec), f1(med([r["ms_signed"] for r in dec]), 0),
        f1(sorted(r["ms_signed"] for r in dec)[int(0.9 * (len(dec) - 1))] if dec else None, 0),
        f1(max((r["ms_signed"] for r in dec), default=None), 0), sum(1 for r in dec if r.get("ms_prep"))))
    fired = [r for r in rows if r.get("kind") == "garm_trade" and r.get("crew") and isinstance(r.get("t"), (int, float))
             and r["t"] >= since]
    print("fired tester trades: %d\n" % len(fired))
    url = pm.rpc_url()
    bc = {}
    ahead_ms, ours_sum, lead_sum = [], [], []
    for r in sorted(fired, key=lambda x: x["t"]):
        m8, pool = (r.get("mint") or "")[:8], r.get("pool")
        sr = {x.get("route"): x.get("ms") for x in (r.get("send_results") or [])}
        st, se = sr.get("staked"), sr.get("sender")
        mig_ms = r.get("mig_ms")
        # our timeline in ms from the migration shred (measured, forward estimated)
        t_recv = (fwd_med or 0)
        t_signed = t_recv + (r.get("ms_signed") or 0)
        t_staked = t_signed                       # staked post starts at signing
        qs = {x.get("route"): x.get("q_ms") for x in (r.get("send_results") or [])}
        # before 12-21 lanes: Sender posted after staked's reply; with lanes: at signing + its queue wait
        t_sender = t_signed + (qs["sender"] if qs.get("sender") is not None else (st or 0))
        print("=== %s  %s UTC  slot %s  mig shred at %s ms into slot" % (
            m8, time.strftime("%m-%d %H:%M:%S", time.gmtime(r["t"])), r.get("slot"), f1(mig_ms, 0)))
        print("  OURS (ms after the migration shred): recv ~%s (est fwd) | signed %s (ms_signed %s%s) | staked post %s "
              "(reply %s ms) | Sender post %s (reply %s ms)" % (
                  f1(t_recv, 0), f1(t_signed, 0), f1(r.get("ms_signed"), 0),
                  ", prep %s" % f1(r.get("ms_prep"), 0) if r.get("ms_prep") else "", f1(t_staked, 0), f1(st, 0),
                  f1(t_sender, 0), f1(se, 0)))
        ours_sum.append((t_signed, t_sender, st, se))
        if not pool or not r.get("landed_sig"):
            print("  (no landed buy / pool: skipped)\n")
            continue
        sigs, full = pm.pool_sigs_before(url, pool, r["landed_sig"], pages)
        ok = [s for s in sigs if not s.get("err")]
        if not ok:
            print("  pool: no successful tx before ours\n")
            continue
        mig = ok[0]
        ms_slot = mig["slot"]
        mi = pm.block_index(url, ms_slot, [mig["signature"]], bc)[0]
        n_m = len(bc.get(("list", ms_slot)) or [])

        def est(slot, idx):
            n = len(bc.get(("list", slot)) or [])
            if not isinstance(idx, int) or not n:
                return None
            return (slot - ms_slot) * slot_ms + idx / n * slot_ms

        e_mig = est(ms_slot, mi)
        print("  migration slot %s idx %s of %d -> est %s ms into slot (shred saw it at %s ms%s)" % (
            ms_slot, mi, n_m, f1(e_mig, 0), f1(mig_ms, 0),
            "; even-spread guess off by %+.0f ms" % (e_mig - mig_ms) if e_mig is not None and isinstance(mig_ms, (int, float))
            else ""))
        oi = pm.block_index(url, r["landed_slot"], [r["landed_sig"]], bc)[0]
        e_our = est(r["landed_slot"], oi)
        rel = lambda e: (e - e_mig) if e is not None and e_mig is not None else None   # noqa: E731
        print("  OUR BUY landed slot %s (+%s) idx %s of %d -> est %s ms after the migration tx; we posted at ~%s "
              "(staked) / ~%s (Sender) -> est %s ms from our post to landing" % (
                  r["landed_slot"], r["landed_slot"] - ms_slot, oi, len(bc.get(("list", r["landed_slot"])) or []),
                  f1(rel(e_our), 0), f1(t_staked, 0), f1(t_sender, 0),
                  f1((rel(e_our) - t_staked) if rel(e_our) is not None else None, 0)))
        ld = leader_of(url, r["landed_slot"])
        ip = node_ip(url, ld) if ld else None
        rtt = ping_ms(ip)
        p2l = (rel(e_our) - t_staked) if rel(e_our) is not None else None
        lead_sum.append((band(rtt), p2l, r["landed_slot"] - ms_slot))
        print("  LEADER of our landing slot %s: %s  ip %s  ping %s ms -> %s" % (
            r["landed_slot"], (ld or "?")[:8], ip or "?", f1(rtt, 0), band(rtt)))
        btw = ok[1:]
        print("  %d successful pool txs between the migration and ours:" % len(btw))
        for s in btw[:25]:
            i = pm.block_index(url, s["slot"], [s["signature"]], bc)[0]
            e = est(s["slot"], i)
            tx = pm.gtx(url, s["signature"])
            payer = pm.keys_of(tx)[0][:8] if tx else "?"
            d_mig, d_our = rel(e), (e_our - e) if e is not None and e_our is not None else None
            if d_our is not None:
                ahead_ms.append((payer, d_mig, d_our, t_staked))
            print("    slot +%d idx %4s  payer %s  est %s ms after migration, %s ms before ours%s" % (
                s["slot"] - ms_slot, i, payer, f1(d_mig, 5), f1(d_our, 5),
                "  (landed BEFORE we even posted)" if d_mig is not None and d_mig < t_staked else ""))
        print()
    print("SUMMARY (their times ESTIMATED from block index, ours MEASURED + est. forward)")
    if ours_sum:
        print("  ours: signed at median %s ms after the migration shred, staked post %s, Sender post %s "
              "(staked reply median %s ms, Sender reply %s ms)" % (
                  f1(med([x[0] for x in ours_sum]), 0), f1(med([x[0] for x in ours_sum]), 0),
                  f1(med([x[1] for x in ours_sum]), 0), f1(med([x[2] for x in ours_sum]), 0),
                  f1(med([x[3] for x in ours_sum]), 0)))
    if lead_sum:
        print("  our post -> landing by leader RTT from this box (est):")
        for b in sorted({x[0] for x in lead_sum}):
            v = [x for x in lead_sum if x[0] == b]
            print("    %-18s n %2d  post->land median %s ms  landed same slot %d of %d" % (
                b, len(v), f1(med([x[1] for x in v]), 0), sum(1 for x in v if x[2] == 0), len(v)))
    if ahead_ms:
        print("  txs ahead of us: %d; est landed median %s ms after the migration, median %s ms before ours; "
              "landed before our staked post: %d of %d" % (
                  len(ahead_ms), f1(med([x[1] for x in ahead_ms]), 0), f1(med([x[2] for x in ahead_ms]), 0),
                  sum(1 for x in ahead_ms if x[1] is not None and x[1] < x[3]), len(ahead_ms)))
        by = {}
        for p, dm, do, _ in ahead_ms:
            by.setdefault(p, []).append((dm, do))
        for p, v in sorted(by.items(), key=lambda x: -len(x[1]))[:15]:
            print("    %-8s %3d  after migration med %s ms  before ours med %s ms" % (
                p, len(v), f1(med([x[0] for x in v]), 5), f1(med([x[1] for x in v]), 5)))


if __name__ == "__main__":
    main()
