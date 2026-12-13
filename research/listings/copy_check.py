"""Can the shortbook's trades be copied on Bybit Copy Trading Classic? (read-only, public endpoints, stdlib)

Bybit marks every linear perp with `copyTrading` in /v5/market/instruments-info:
  none = not copyable, both = copyable (normal + UTA), utaOnly = copyable from a UTA master, normalOnly = classic only.
A master's trade on a `none` symbol is not copied to followers (and may be refused on the master sub-account).

  recent  --db DB [--days 90]           every paper short with a Bybit perp in the last N days: perp age at entry,
                                        copyTrading NOW, and a summary (share copyable now, share that was a fresh perp)
  watch   --db DB --out F [--every 600] log copyTrading every N s for the symbols of open paper shorts and every Bybit
                                        perp launched in the last 7 days (append-only jsonl, resumes after a restart)
  report  --out F                       from the watch log: for each symbol, launch time, first time seen copyable,
                                        hours from launch to copyable (or 'never yet')

The db is opened read-only, so it is safe beside the running book. Today's flag only says what is copyable NOW;
`watch` is what shows how long a fresh listing waits before it joins the copy list.
"""
from __future__ import annotations
import argparse, json, os, sqlite3, sys, time, urllib.request

API = "https://api.bybit.com/v5/market/instruments-info"
OK = {"both", "utaOnly"}   # the master sub-account is a UTA


def instruments() -> dict:
    out, cursor = {}, ""
    while True:
        url = f"{API}?category=linear&limit=1000" + (f"&cursor={cursor}" if cursor else "")
        for i in range(4):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "copy-check"}), timeout=20) as r:
                    d = json.loads(r.read())
                break
            except Exception as e:
                if i == 3:
                    raise
                time.sleep(2 * (i + 1))
        res = d.get("result") or {}
        for x in res.get("list") or []:
            out[x["symbol"]] = {"copy": x.get("copyTrading"), "launch": int(x.get("launchTime") or 0) / 1000,
                                "status": x.get("status"), "quote": x.get("quoteCoin")}
        cursor = res.get("nextPageCursor") or ""
        if not cursor:
            return out


def ro(db: str) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def bybit_symbol(row) -> str | None:
    if row["venue"] == "bybit" and row["symbol"]:
        return row["symbol"]
    try:
        p = (json.loads(row["ld"] or "{}").get("perps") or {}).get("bybit") or {}
        return p.get("symbol")
    except Exception:
        return None


def fmt(ts):
    return time.strftime("%m-%d %H:%M", time.gmtime(ts)) if ts else "-"


def cmd_recent(a):
    ins = instruments()
    since = time.time() - a.days * 86400
    rows = ro(a.db).execute("SELECT p.id, p.base, p.venue, p.symbol, p.group_name, p.entry_ts, p.status, l.data AS ld "
                            "FROM positions p JOIN listings l ON l.id = p.listing_id WHERE p.entry_ts >= ? "
                            "ORDER BY p.entry_ts", (since,)).fetchall()
    n = cop = fresh = fresh_cop = nob = 0
    print(f"{'entry (UTC)':12} {'base':10} {'group':16} {'symbol':16} {'perp age h':>10} {'copyTrading now':>16}")
    for r in rows:
        sym = bybit_symbol(r)
        i = ins.get(sym) if sym else None
        if not i:
            nob += 1
            print(f"{fmt(r['entry_ts']):12} {r['base']:10} {r['group_name'] or '':16} {'(no Bybit perp)':16}")
            continue
        n += 1
        age = (r["entry_ts"] - i["launch"]) / 3600 if i["launch"] else None
        is_fresh = age is not None and age < 48
        ok = i["copy"] in OK
        cop += ok
        fresh += is_fresh
        fresh_cop += is_fresh and ok
        print(f"{fmt(r['entry_ts']):12} {r['base']:10} {r['group_name'] or '':16} {sym:16} "
              f"{(f'{age:.0f}' if age is not None else '?'):>10} {i['copy']:>16}")
    print(f"\n{len(rows)} paper shorts since {fmt(since)}; {nob} without a Bybit perp")
    if n:
        print(f"Bybit perps: {n}; copyable NOW: {cop} ({100 * cop / n:.0f}%)")
        print(f"perp younger than 48 h at entry: {fresh}; of those copyable now: {fresh_cop}")
    allp = [v for v in ins.values() if v["status"] == "Trading" and v["quote"] == "USDT"]
    print(f"all trading USDT perps: {len(allp)}; copyTrading = " +
          ", ".join(f"{k} {sum(1 for v in allp if v['copy'] == k)}" for k in ("both", "utaOnly", "normalOnly", "none")))
    young = sorted((v["launch"], s, v["copy"]) for s, v in ins.items() if v["launch"] > time.time() - 14 * 86400)
    print(f"\nperps launched in the last 14 days ({len(young)}): launch -> copyTrading now")
    for t, s, c in young:
        print(f"  {fmt(t)}  {s:16} {c}")


def cmd_watch(a):
    while True:
        try:
            ins = instruments()
            syms = set()
            for r in ro(a.db).execute("SELECT p.venue, p.symbol, l.data AS ld FROM positions p "
                                      "JOIN listings l ON l.id = p.listing_id WHERE p.status='open'"):
                s = bybit_symbol(r)
                if s:
                    syms.add(s)
            syms |= {s for s, v in ins.items() if v["launch"] > time.time() - 7 * 86400}
            now = time.time()
            with open(a.out, "a") as f:
                for s in sorted(syms):
                    v = ins.get(s) or {}
                    f.write(json.dumps({"ts": now, "symbol": s, "copy": v.get("copy"), "launch": v.get("launch"),
                                        "status": v.get("status")}) + "\n")
            print(f"{fmt(now)} logged {len(syms)} symbols", flush=True)
        except Exception as e:
            print(f"{fmt(time.time())} error: {e}", flush=True)
        time.sleep(a.every)


def cmd_report(a):
    first, launch, last = {}, {}, {}
    with open(a.out) as f:
        for line in f:
            try:
                d = json.loads(line)
            except Exception:
                continue
            s = d["symbol"]
            launch[s] = d.get("launch") or launch.get(s)
            last[s] = d.get("copy")
            if d.get("copy") in OK and s not in first:
                first[s] = d["ts"]
    print(f"{'symbol':16} {'launch':12} {'first copyable':14} {'hours':>7} now")
    for s in sorted(launch, key=lambda k: launch[k] or 0):
        L, F = launch[s], first.get(s)
        h = f"{(F - L) / 3600:.1f}" if F and L else "-"
        print(f"{s:16} {fmt(L):12} {fmt(F) if F else 'never yet':14} {h:>7} {last[s]}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("recent"); p.add_argument("--db", required=True); p.add_argument("--days", type=float, default=90)
    p = sub.add_parser("watch"); p.add_argument("--db", required=True); p.add_argument("--out", required=True)
    p.add_argument("--every", type=float, default=600)
    p = sub.add_parser("report"); p.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    {"recent": cmd_recent, "watch": cmd_watch, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
