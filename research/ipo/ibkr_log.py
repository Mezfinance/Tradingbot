"""IBKR shortable-shares / borrow-fee logger (12-14, Jerome: log IBKR's free daily borrow file going forward, so new
IPOs get a real fee + availability history from day 1). Read-only, stdlib, public FTP (user 'shortstock', no password).

Every --every seconds (default 1800) it downloads usa.txt from ftp2.interactivebrokers.com (ftp3 fallback) and:
  * DIR/daily/YYYYMMDD.tsv.gz   latest snapshot of the UTC day, every symbol: SYM, FEE (%/yr), REBATE, AVAILABLE
                                (rewritten atomically on each read, so the file holds the day's last read)
  * DIR/seen.json               symbol -> first UTC date seen; the first read is the baseline (marked 'base')
  * DIR/new.jsonl               one row per read for every symbol first seen AFTER the baseline (new listings, incl.
                                IPOs, also ETFs/renames: filter later against the IPO calendar), for --track-days 120
  * DIR/log.txt                 one line per read
AVAILABLE '>10000000' is stored as 10000000 with plus=1. Column positions come from the file's '#SYM|' header.
Run (Fly mzfq-drift):  nohup python3 -u ibkr_log.py run --dir /data/ibkr > /data/ibkr/run.log 2>&1 &
Check:                 python3 ibkr_log.py status --dir /data/ibkr
Dump (12-16, Jerome's Mac can't reach FTP port 21): `dump` = one fresh usa.txt read printed as gzip+base64 between
'=====USA.TXT.GZ.B64=====' markers, so ipo_paper.py on the Mac can fetch it with `fly ssh console -C`.""" 
import argparse, ftplib, gzip, io, json, os, sys, time

HOSTS = [h for h in os.environ.get("IBKR_HOSTS", "ftp2.interactivebrokers.com,ftp3.interactivebrokers.com").split(",") if h]  # 12-16: ftp3 dead
USER, FILE = "shortstock", "usa.txt"


def save_bytes(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def save_json(path, obj):
    save_bytes(path, json.dumps(obj).encode())


def fetch():
    errs = []
    for h in HOSTS:
        try:
            return fetch_host(h)
        except Exception as e:
            errs.append(f"{h} {e!r}"[:120])
    raise OSError("; ".join(errs))


def fetch_host(host):
    buf = io.BytesIO()
    ftp = ftplib.FTP(host, timeout=60)
    try:
        ftp.login(USER, "")
        ftp.retrbinary("RETR " + FILE, buf.write)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()
    return buf.getvalue().decode("latin-1")


def num(s):
    s = (s or "").strip()
    plus = s.startswith(">")
    try:
        return float(s.lstrip(">").replace(",", "") or "nan"), plus
    except ValueError:
        return float("nan"), plus


def parse(txt):
    """-> (stamp, {sym: (fee, rebate, avail, plus, name)})"""
    stamp, hdr, out = "", None, {}
    for ln in txt.splitlines():
        if ln.startswith("#BOF"):
            stamp = ln
        elif ln.startswith("#SYM"):
            hdr = [h.strip().lstrip("#") for h in ln.split("|")]
        elif ln.startswith("#") or not ln.strip():
            continue
        elif hdr:
            f = ln.split("|")
            row = dict(zip(hdr, f))
            sym = (row.get("SYM") or "").strip()
            if not sym:
                continue
            fee, _ = num(row.get("FEERATE"))
            reb, _ = num(row.get("REBATERATE"))
            av, plus = num(row.get("AVAILABLE"))
            out[sym] = (fee, reb, av, plus, (row.get("NAME") or "").strip()[:40])
    if hdr is None:
        raise ValueError("no #SYM header in usa.txt")
    return stamp, out


def step(d, track_days):
    now = time.time()
    day = time.strftime("%Y%m%d", time.gmtime(now))
    stamp, rows = parse(fetch())
    os.makedirs(f"{d}/daily", exist_ok=True)
    lines = ["SYM\tFEE\tREBATE\tAVAILABLE\tPLUS"] + [f"{s}\t{v[0]}\t{v[1]}\t{v[2]:.0f}\t{int(v[3])}"
                                                     for s, v in sorted(rows.items()) if v[2] == v[2]]
    save_bytes(f"{d}/daily/{day}.tsv.gz", gzip.compress("\n".join(lines).encode()))
    sp = f"{d}/seen.json"
    seen = json.load(open(sp)) if os.path.exists(sp) else {}
    base = not seen
    newc = 0
    for s in rows:
        if s not in seen:
            seen[s] = "base" if base else day
            newc += 0 if base else 1
    save_json(sp, seen)
    cutoff = time.strftime("%Y%m%d", time.gmtime(now - track_days * 86400))
    tracked = [s for s, v in seen.items() if v != "base" and v >= cutoff and s in rows]
    if tracked:
        with open(f"{d}/new.jsonl", "a") as f:
            for s in tracked:
                fee, reb, av, plus, name = rows[s]
                f.write(json.dumps({"ts": int(now), "sym": s, "first": seen[s], "fee": fee, "rebate": reb,
                                    "avail": av, "plus": plus, "name": name}) + "\n")
    msg = (f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now))} {stamp} symbols {len(rows)} "
           f"{'BASELINE' if base else f'new today {newc}'} tracked {len(tracked)}")
    with open(f"{d}/log.txt", "a") as f:
        f.write(msg + "\n")
    print(msg, flush=True)


def cmd_status(d):
    sp = f"{d}/seen.json"
    if not os.path.exists(sp):
        print("no data yet"); return
    seen = json.load(open(sp))
    new = sorted(((v, s) for s, v in seen.items() if v != "base"), reverse=True)
    print(f"symbols seen {len(seen)}, first seen after baseline {len(new)}, daily files "
          f"{len(os.listdir(f'{d}/daily')) if os.path.isdir(f'{d}/daily') else 0}")
    print("last reads:"); os.system(f"tail -n 3 {d}/log.txt")
    last = {}
    if os.path.exists(f"{d}/new.jsonl"):
        with open(f"{d}/new.jsonl") as f:
            for ln in f:
                r = json.loads(ln); last[r["sym"]] = r
    for v, s in new[:25]:
        r = last.get(s, {})
        print(f"  {s:<8} first {v}  fee {r.get('fee')}%  avail {r.get('avail')}{'+' if r.get('plus') else ''}  "
              f"{r.get('name', '')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "once", "status", "dump"])
    ap.add_argument("--dir", default="/data/ibkr")
    ap.add_argument("--every", type=int, default=1800)
    ap.add_argument("--track-days", type=int, default=120)
    a = ap.parse_args()
    if a.cmd == "dump":
        import base64
        try:
            data = fetch()
        except Exception as e:
            print("DUMP FAILED", repr(e)[:200]); sys.exit(1)
        print("=====USA.TXT.GZ.B64=====")
        print(base64.b64encode(gzip.compress(data)).decode())
        print("=====END=====", flush=True)
        return
    os.makedirs(a.dir, exist_ok=True)
    if a.cmd == "status":
        return cmd_status(a.dir)
    while True:
        try:
            step(a.dir, a.track_days)
        except Exception as e:
            print(time.strftime("%H:%M:%S"), "read failed:", repr(e)[:200], flush=True)
        if a.cmd == "once":
            return
        time.sleep(a.every)


if __name__ == "__main__":
    main()
