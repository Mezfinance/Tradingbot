"""Correct one booked close row in a drift book's trades.jsonl to the venue's real fill (12-10, Jerome closed two
live Bitget shorts by hand; the book booked them 'external' at mid, est). Stdlib, safe while the book runs (the book
appends one row per write; this rewrites via temp + os.replace).
    python3 fixclose.py --dir /data/drift_live --id 'bitget|UMAUSDT|1796932800' --px 0.2559 --t 1796933724 --net 10.5853
Dry run unless --apply. Exactly one close row must match --id (else abort, nothing written); backup kept as
trades.jsonl.bak-fix-<time>. Sets px, t, net (venue's net P&L incl. fees), ret_pct, fade_pnl (price P&L from the
entry px), fees = fade_pnl - net, why 'manual', manual true, est removed; keeps the old values under 'was'."""
import argparse
import json
import os
import shutil
import sys
import time


def entry_of(rows, eid):
    ent = [r for r in rows if r.get("k") == "enter" and r.get("id") == eid]
    return ent[-1] if ent else None


def fix(rows, eid, px, t, net):
    idx = [i for i, r in enumerate(rows) if r.get("k") == "close" and r.get("id") == eid]
    if len(idx) != 1:
        raise SystemExit(f"ABORT: {len(idx)} close rows for {eid} (need exactly 1), nothing written")
    i = idx[0]
    old = rows[i]
    if old.get("manual") and old.get("px") == px and old.get("net") == net:
        raise SystemExit(f"already fixed: {eid} (nothing written)")
    ent = entry_of(rows, eid)
    usd = old.get("usd") or (ent or {}).get("usd")
    new = dict(old)
    new.pop("est", None)
    if ent and ent.get("px") and ent.get("qty") and ent.get("side"):
        sd = ent["side"]
        sgn = sd if isinstance(sd, (int, float)) else (1 if sd in ("long", "buy") else -1)
        new["fade_pnl"] = (px - ent["px"]) * ent["qty"] * sgn
        new["fees"] = new["fade_pnl"] - net
    new.update({"px": px, "t": t, "net": net, "ret_pct": net / usd * 100 if usd else None, "why": "manual",
                "manual": True, "was": {k: old.get(k) for k in ("px", "t", "net", "why", "fees", "fade_pnl")}})
    rows[i] = new
    return i, old, new


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--px", type=float, required=True)
    ap.add_argument("--t", type=float, required=True, help="close time, unix seconds UTC")
    ap.add_argument("--net", type=float, required=True, help="venue net P&L in USDT (after fees)")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    p = os.path.join(a.dir, "trades.jsonl")
    lines = open(p).read().splitlines()
    rows, raw = [], []
    for ln in lines:
        try:
            rows.append(json.loads(ln))
            raw.append(None)
        except ValueError:
            rows.append(None)
            raw.append(ln)
    clean = [r if r is not None else {} for r in rows]
    i, old, new = fix(clean, a.id, a.px, a.t, a.net)
    print("OLD", json.dumps(old))
    print("NEW", json.dumps(new))
    if not a.apply:
        print("DRY RUN (add --apply to write)")
        return
    bak = f"{p}.bak-fix-{int(time.time())}"
    shutil.copy2(p, bak)
    # re-read just before writing: keep rows the running book appended since
    cur = open(p).read().splitlines()
    if len(cur) <= i or cur[i] != lines[i]:
        sys.exit("ABORT: row changed under us, nothing written")
    out = cur[:i] + [json.dumps(new)] + cur[i + 1:]
    tmp = p + ".tmp-fix"
    with open(tmp, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, p)
    print("OK backup", bak)


if __name__ == "__main__":
    main()
