"""Add a trade placed BY HAND on the venue to a drift book's ledger (trades.jsonl) (12-11, Jerome placed a manual
Bitget IOTX short at -0.35% funding). Stdlib, safe while the book runs (appends two rows, as the book does).
    python3 addtrade.py --dir /data/drift_live --v bitget --sym IOTXUSDT --T 1796968800 --f -0.0035 --side short \
        --qty 822009 --entry 0.003603 --exit 0.003500 --t-in 1796968817 --t-out 1796969702 --net 81.975
Dry run unless --apply. Writes one 'enter' and one 'close' row, id '<v>|<sym>|<T>#manual', both tagged manual true and
mode LIVE, so the ledger (live_pnl, day P&L, dashboard) counts it while it stays told apart from the bot's own trades.
--net = the venue's position P&L after fees (fees = price P&L - net). Aborts if that id is already in the log."""
import argparse
import json
import os
import shutil
import time


def rows_for(a):
    sd = -1 if a.side == "short" else 1
    eid = f"{a.v}|{a.sym}|{int(a.T)}#manual"
    usd = a.qty * a.entry
    pnl = (a.exit - a.entry) * a.qty * sd
    ent = {"k": "enter", "t": a.t_in, "id": eid, "v": a.v, "sym": a.sym, "T": int(a.T), "f": a.f, "side": sd,
           "usd": usd, "qty": a.qty, "px": a.entry, "fees": 0.0, "pnl": 0.0, "leg": "fade", "mode": "LIVE",
           "manual": True, "lev": a.lev, "note": a.note}
    cls = {"k": "close", "t": a.t_out, "id": eid, "v": a.v, "sym": a.sym, "why": "manual", "leg": "fade",
           "px": a.exit, "net": a.net, "ret_pct": a.net / usd * 100, "usd": usd, "funding": 0.0, "run_pnl": None,
           "fade_pnl": pnl, "fees": pnl - a.net, "mode": "LIVE", "manual": True}
    return eid, ent, cls


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--v", required=True)
    ap.add_argument("--sym", required=True)
    ap.add_argument("--T", type=float, required=True, help="funding settlement time, unix s UTC")
    ap.add_argument("--f", type=float, required=True, help="funding rate as a fraction (-0.0035 = -0.35%%)")
    ap.add_argument("--side", choices=("short", "long"), required=True)
    ap.add_argument("--qty", type=float, required=True, help="coins")
    ap.add_argument("--entry", type=float, required=True)
    ap.add_argument("--exit", type=float, required=True)
    ap.add_argument("--t-in", dest="t_in", type=float, required=True)
    ap.add_argument("--t-out", dest="t_out", type=float, required=True)
    ap.add_argument("--net", type=float, required=True, help="venue position P&L in USDT after fees")
    ap.add_argument("--lev", type=float, default=3)
    ap.add_argument("--note", default="manual trade placed on the venue by Jerome")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    p = os.path.join(a.dir, "trades.jsonl")
    eid, ent, cls = rows_for(a)
    for ln in open(p):
        try:
            if json.loads(ln).get("id") == eid:
                raise SystemExit(f"already in the ledger: {eid} (nothing written)")
        except ValueError:
            continue
    print("ENTER", json.dumps(ent))
    print("CLOSE", json.dumps(cls))
    if not a.apply:
        print("DRY RUN (add --apply to write)")
        return
    bak = f"{p}.bak-add-{int(time.time())}"
    shutil.copy2(p, bak)
    with open(p, "a") as f:
        f.write(json.dumps(ent) + "\n" + json.dumps(cls) + "\n")
    print("OK appended 2 rows, backup", bak)


if __name__ == "__main__":
    main()
