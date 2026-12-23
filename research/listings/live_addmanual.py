"""Record a short Jerome opened BY HAND as the live row of a paper short, so the live mirror covers it when the
paper position closes (or at its due time) and the track record stays complete.  Run on shortbook-paper.
Dry run unless --apply.  Refuses if the paper short is not open, the base doesn't match, or a live row exists
(so it can never double-open: the mirror skips any paper id that already has a row).
Usage: python3 live_addmanual.py PAPER_ID VENUE SYMBOL QTY ENTRY_PX [--fee-pct 0.055] [--ts EPOCH] [--apply]"""
import argparse, sqlite3, time

ap = argparse.ArgumentParser()
ap.add_argument("paper_id", type=int); ap.add_argument("venue"); ap.add_argument("symbol")
ap.add_argument("qty", type=float); ap.add_argument("px", type=float)
ap.add_argument("--fee-pct", type=float, default=0.055); ap.add_argument("--ts", type=float)
ap.add_argument("--db", default="/data/shortbook.db"); ap.add_argument("--apply", action="store_true")
ap.add_argument("--replace-skipped", action="store_true", help="replace a live row whose status is skipped (bot never opened it)")
a = ap.parse_args()
db = sqlite3.connect(a.db, timeout=30); db.row_factory = sqlite3.Row
p = db.execute("SELECT * FROM positions WHERE id=?", (a.paper_id,)).fetchone()
if not p or p["status"] != "open":
    raise SystemExit(f"STOP: paper #{a.paper_id} not found or not open")
if not a.symbol.upper().startswith(p["base"].upper()):
    raise SystemExit(f"STOP: symbol {a.symbol} doesn't match paper base {p['base']}")
r = db.execute("SELECT * FROM live_positions WHERE paper_id=?", (a.paper_id,)).fetchone()
if r and a.replace_skipped and r["status"] == "skipped":
    print("will replace skipped live row:", dict(r))
elif r:
    raise SystemExit(f"STOP: live row already exists for paper #{a.paper_id}: {dict(r)}")
usd = a.qty * a.px
row = dict(paper_id=a.paper_id, base=p["base"], venue=a.venue, symbol=a.symbol, status="open", usd=usd,
           qty=a.qty, units=a.qty, entry_px=a.px, entry_fee=usd * a.fee_pct / 100, entry_ts=a.ts or time.time(),
           due_ts=p["due_ts"], link_open=f"sb{a.paper_id}manual", note="opened by hand (bot skipped: free-margin read bug)" if r else "opened by hand (bot was halted)")
print("row:", row)
if not a.apply:
    raise SystemExit("DRY RUN: add --apply to write")
if r:
    db.execute("DELETE FROM live_positions WHERE id=? AND status='skipped'", (r["id"],))
db.execute(f"INSERT INTO live_positions ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
db.execute("INSERT INTO events (ts, kind, data) VALUES (?, 'live_open_manual', ?)",
           (time.time(), '{"base": "%s", "venue": "%s", "px": %s, "units": %s}' % (p["base"], a.venue, a.px, a.qty)))
db.commit()
print("WRITTEN:", dict(db.execute("SELECT * FROM live_positions WHERE paper_id=?", (a.paper_id,)).fetchone()))
