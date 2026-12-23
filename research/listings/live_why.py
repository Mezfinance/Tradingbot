"""Why didn't the live mirror copy a paper short? Read only; run on shortbook-paper (db opened read-only, no venue calls).
Prints the live switches (env + halt/armed/NAV state), the last N paper shorts with their live row (or why none),
and every live/loop event in the hour after each entry.  Usage: python3 live_why.py [N=3]"""
import json, os, sqlite3, sys, time

N = int(sys.argv[1]) if len(sys.argv) > 1 else 3
T = lambda t: time.strftime("%m-%d %H:%M:%S", time.gmtime(t)) if t else "-"
db = sqlite3.connect("file:/data/shortbook.db?mode=ro", uri=True)
db.row_factory = sqlite3.Row
st = {r["k"]: json.loads(r["v"]) for r in db.execute("SELECT k, v FROM state")}
lag = float(os.environ.get("SB_LIVE_MAX_LAG_S", 1800))
print("env SB_LIVE =", os.environ.get("SB_LIVE"), "| SB_LIVE_CONFIRM set =", bool(os.environ.get("SB_LIVE_CONFIRM")),
      "| venues =", os.environ.get("SB_LIVE_VENUES", "bybit,gate (default)"),
      "| keys bybit/gate =", bool(os.environ.get("BYBIT_API_KEY")), bool(os.environ.get("GATE_API_KEY")))
print("live_halt =", st.get("live_halt"), "| armed =", T(st.get("live_armed_ts")), "| live_nav (book) =", st.get("live_nav"), "| real =", st.get("live_nav_real"),
      "| offset =", st.get("live_nav_offset"),
      "| heartbeat age s =", round(time.time() - st["heartbeat"]) if st.get("heartbeat") else None, "| max lag s =", lag)
print("open live rows:", [(r["base"], r["venue"], r["status"], round(r["usd"] or 0, 2)) for r in
                          db.execute("SELECT * FROM live_positions WHERE status IN ('open','opening','closing')")])
for p in db.execute("SELECT * FROM positions ORDER BY entry_ts DESC LIMIT ?", (N,)).fetchall()[::-1]:
    ld = db.execute("SELECT data FROM listings WHERE id=?", (p["listing_id"],)).fetchone()
    perps = (json.loads(ld["data"] or "{}") if ld else {}).get("perps") or {}
    print(f"\nPAPER #{p['id']} {p['base']} {p['group_name']} on {p['venue']} entered {T(p['entry_ts'])} status {p['status']}")
    print("  perps seen:", {k: v.get("symbol") for k, v in perps.items()})
    lr = db.execute("SELECT * FROM live_positions WHERE paper_id=?", (p["id"],)).fetchone()
    if lr:
        print(f"  LIVE row: {lr['status']} {lr['venue']} {lr['symbol']} usd {lr['usd']} note: {lr['note']}")
    else:
        why = []
        if st.get("live_armed_ts") and p["entry_ts"] < st["live_armed_ts"]:
            why.append("entered before live_armed_ts")
        why.append("no live row: live job didn't see it within the lag window, or was halted / NAV read failed (see events)")
        print("  LIVE row: NONE ->", "; ".join(why))
    for e in db.execute("SELECT ts, kind, data FROM events WHERE ts BETWEEN ? AND ? AND (kind LIKE 'live%' OR kind IN "
                        "('loop_error','venue_down','venue_up')) ORDER BY ts", (p["entry_ts"] - 300, p["entry_ts"] + 3600)):
        print("   ", T(e["ts"]), e["kind"], e["data"][:240])
print("\nlast 8 live/loop events:")
for e in db.execute("SELECT ts, kind, data FROM events WHERE kind LIKE 'live%' OR kind='loop_error' ORDER BY ts DESC LIMIT 8"):
    print(" ", T(e["ts"]), e["kind"], e["data"][:240])
