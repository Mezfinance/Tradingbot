"""Record a capital transfer in or out of a live drift venue account (12-12, Jerome moved $100 from the drift Bitget
account to the Solana dip wallet). Stdlib, safe while the book runs (appends one row, as the book does).
    python3 transfer.py --dir /data/drift_live --v bitget --usd -100 --note "to Solana dip wallet"
Dry run unless --apply. Writes one {k: transfer, t, v, usd, note} row to trades.jsonl (backup first).
usd < 0 = withdrawal, > 0 = deposit. A transfer is NOT trading P&L: live_pnl, the day P&L and the 10% day-loss halt
read close/fund rows only and never see it; the dashboard NAV / equity curve and per-venue equity move by it, so NAV
tracks the real account. Sizing is unaffected either way (entries read each venue's live equity and free margin)."""
import argparse
import json
import os
import shutil
import time


def row_for(v, usd, note, t=None):
    return {"k": "transfer", "t": round(t if t is not None else time.time(), 3), "v": v, "usd": float(usd),
            "note": note, "by": "hand"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--v", required=True, help="venue, e.g. bitget")
    ap.add_argument("--usd", type=float, required=True, help="-100 = withdrew $100, +100 = deposited $100")
    ap.add_argument("--note", default="")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    if a.usd == 0:
        raise SystemExit("--usd must not be 0")
    p = os.path.join(a.dir, "trades.jsonl")
    if not os.path.exists(p):
        raise SystemExit(f"no ledger at {p}")
    row = row_for(a.v, a.usd, a.note)
    print("TRANSFER", json.dumps(row))
    if not a.apply:
        print("DRY RUN (add --apply to write)")
        return
    bak = f"{p}.bak-transfer-{int(time.time())}"
    shutil.copy2(p, bak)
    with open(p, "a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")
    print("OK appended 1 transfer row, backup", bak)


if __name__ == "__main__":
    main()
