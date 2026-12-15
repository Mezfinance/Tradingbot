"""Borrow evidence for the IPO short backtest (12-14, Jerome: equity borrow is the only route; free sources only,
no Ortex). Stages are called from ipo_short.py; every fetch checkpoints per date or per ticker (.tmp + os.replace)
and a rerun skips what is saved.

  sources-probe  coverage check of every free source on 6 IPOs 2019-2024 (run first, trust nothing unchecked):
                 iBorrowDesk, FINRA daily short volume, SEC fails-to-deliver, Nasdaq threshold list, Wayback usa.txt
  iborrow        iBorrowDesk /api/ticker/<T> (its archive of IBKR's daily borrow fee %/yr and shares available),
                 rows from the priced date to +150 days -> DIR/iborrow/T_DATE.json
  shvol          FINRA Reg SHO daily consolidated short volume (CNMSshvolYYYYMMDD.txt, from 2018-08-01), dates of
                 each IPO's first 15 bars, universe tickers only -> DIR/shvol/YYYYMMDD.json {sym: [short, total]}
  si-probe / si  FINRA short interest API (POST api.finra.org; dataset + symbol field found by the probe; history of
                 exchange-listed names unverified, the probe says) -> DIR/si/T_DATE.json
  ftd            SEC fails-to-deliver half-month zips covering each IPO's first ~75 days -> DIR/ftd/YYYYMMh.json
                 (SEC wants a contact in the User-Agent: set SEC_UA yourself if it refuses the generic one)
  threshold      Nasdaq Reg SHO threshold list per day of each IPO's first 30 bars -> DIR/thresh/YYYYMMDD.json

report_extra() adds to ipo_short's report:
  REAL BORROW (iBorrowDesk): first trading day IBKR showed shares available; per entry x hold, share shortable on
  the entry day, median fee at entry, net with the real daily fee over the hold (shortable trades only) vs 0 borrow;
  the realistic rule 'enter at the close of the first day IBKR shows shares available' at holds 5/10/21/42.
  FINRA: short volume share on days 1-5, returns by entry-day short volume share, by short interest >= 2% of the
  shares offered by day 15, and the SI-gate entry. FTD / threshold: returns split by big fails (>= 1% of shares
  offered on one settlement day in the first 30 days) and by a Nasdaq threshold-list day in the first 30 bars."""
import datetime as dt, json, os, statistics, time, urllib.error, urllib.request

SHVOL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{d}.txt"
FINRA_SI = "https://api.finra.org/data/group/otcMarket/name/{ds}"
SI_DATASETS = ["consolidatedShortInterest", "EquityShortInterest"]
SI_FIELDS = ["symbolCode", "issueSymbolIdentifier"]


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")


def _req(url, headers=None, body=None, tries=4, timeout=40):
    h = {"User-Agent": BROWSER_UA, "Accept": "application/json, text/plain, */*"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")[:400]
            if e.code in (400, 401, 403, 404) or i == tries - 1:
                return e.code, txt, dict(e.headers or {})
            time.sleep(3 * (i + 1) * (5 if e.code == 429 else 1))
        except Exception as e:
            if i == tries - 1:
                return 0, repr(e)[:200], {}
            time.sleep(3 * (i + 1))


def _bars(d, r):
    p = f"{d}/bars/{r['t']}_{r['date']}.json"
    return json.load(open(p))["bars"] if os.path.exists(p) else []


# ---------------- FINRA daily short volume ----------------

def cmd_shvol(a, U):
    os.makedirs(f"{a.dir}/shvol", exist_ok=True)
    need = {}
    for r in U:
        for b in _bars(a.dir, r)[:15]:
            if b[0] >= "2018-08-01":
                need.setdefault(b[0].replace("-", ""), set()).add(r["t"])
    todo = sorted(d for d in need if not os.path.exists(f"{a.dir}/shvol/{d}.json"))
    print(f"shvol: {len(need)} dates needed, {len(todo)} to fetch", flush=True)
    for i, d in enumerate(todo):
        code, txt, _ = _req(SHVOL.format(d=d))
        out = {}
        if code == 200:
            lines = txt.splitlines()
            hdr = lines[0].split("|") if lines else []
            try:
                iS, iSV, iTV = hdr.index("Symbol"), hdr.index("ShortVolume"), hdr.index("TotalVolume")
            except ValueError:
                print("shvol: unexpected header", hdr[:8], "- stopping"); return
            for ln in lines[1:]:
                f = ln.split("|")
                if len(f) > iTV and f[iS] in need[d]:
                    out[f[iS]] = [float(f[iSV] or 0), float(f[iTV] or 0)]
        elif code != 404:
            print("shvol", d, "HTTP", code, txt[:120], flush=True); time.sleep(5); continue
        _save(f"{a.dir}/shvol/{d}.json", out)
        if i % 50 == 0:
            print(f"shvol {i}/{len(todo)} {d} rows={len(out)} http={code}", flush=True)
        time.sleep(0.3)
    print("shvol done")


# ---------------- FINRA short interest ----------------

def _si_query(ds, field, sym):
    body = {"compareFilters": [{"compareType": "EQUAL", "fieldName": field, "fieldValue": sym}], "limit": 5000}
    code, txt, _ = _req(FINRA_SI.format(ds=ds), body=body)
    try:
        js = json.loads(txt) if code == 200 and txt.strip() else None
    except ValueError:
        js = None
    return code, txt, js


def cmd_si_probe(a, U):
    sym = a.probe_ticker
    ok = None
    for ds in SI_DATASETS:
        for f in SI_FIELDS:
            code, txt, js = _si_query(ds, f, sym)
            n = len(js) if isinstance(js, list) else 0
            print(f"{ds:<28} {f:<24} HTTP {code} rows {n}" + (f"  keys {sorted(js[0])}" if n else f"  {txt[:150]!r}"))
            if n and not ok:
                ok = {"ds": ds, "field": f, "keys": sorted(js[0])}
                print("  first row:", json.dumps(js[0])[:400])
    if ok:
        _save(f"{a.dir}/si_cfg.json", ok); print("SI PROBE OK ->", ok["ds"], ok["field"])
    else:
        print("SI PROBE FAILED: no dataset answered for", sym)


def _si_keys(row):
    sk = next((k for k in row if "settlement" in k.lower() and "date" in k.lower()), None)
    pk = next((k for k in row if "currentshort" in k.lower()), None)
    return sk, pk


def cmd_si(a, U):
    p = f"{a.dir}/si_cfg.json"
    if not os.path.exists(p):
        print("run si-probe first"); return
    cfg = json.load(open(p))
    os.makedirs(f"{a.dir}/si", exist_ok=True)
    todo = [r for r in U if r["date"] >= "2019-01-01" and not os.path.exists(f"{a.dir}/si/{r['t']}_{r['date']}.json")]
    print(f"si: {len(todo)} IPOs to fetch ({cfg['ds']} / {cfg['field']})", flush=True)
    for i, r in enumerate(todo):
        code, txt, js = _si_query(cfg["ds"], cfg["field"], r["t"])
        if code not in (200, 204):
            print("si", r["t"], "HTTP", code, txt[:120], flush=True); time.sleep(5); continue
        rows = []
        end = (dt.date.fromisoformat(r["date"]) + dt.timedelta(days=120)).isoformat()
        for x in js or []:
            sk, pk = _si_keys(x)
            if sk and pk and r["date"] <= str(x[sk])[:10] <= end:
                rows.append([str(x[sk])[:10], float(x[pk] or 0)])
        _save(f"{a.dir}/si/{r['t']}_{r['date']}.json", sorted(rows))
        if i % 50 == 0:
            print(f"si {i}/{len(todo)} {r['t']} rows={len(rows)}", flush=True)
        time.sleep(0.5)
    print("si done")


# ---------------- iBorrowDesk (archive of IBKR's borrow fee + shares available) ----------------

IBD = "https://iborrowdesk.com/api/ticker/{t}"
FTD = "https://www.sec.gov/files/data/fails-deliver-data/cnsfails{ym}{h}.zip"
NQTH = "https://www.nasdaqtrader.com/dynamic/symdir/regsho/nasdaqth{d}.txt"
WAYBACK = "https://web.archive.org/cdx/search/cdx?url={u}&output=json&limit=20"


def _ibd_rows(js):
    """iBorrowDesk JSON -> sorted [(date, fee %/yr, available shares)] from its daily series (key names checked by
    the probe; falls back to the first list of dicts carrying a date and a fee)."""
    src = None
    if isinstance(js, dict):
        src = js.get("daily") if isinstance(js.get("daily"), list) else None
        if src is None:
            for v in js.values():
                if isinstance(v, list) and v and isinstance(v[0], dict) and "fee" in v[0]:
                    src = v; break
    out = {}
    for x in src or []:
        d = str(x.get("date") or x.get("time") or "")[:10]
        if len(d) == 10 and x.get("fee") is not None:
            out[d] = (d, float(x["fee"]), float(x.get("available") or 0))
    return sorted(out.values())


def cmd_sources_probe(a, U):
    """Coverage check of every free borrow source on a few IPOs across years (run before trusting any of them)."""
    tests = [("UBER", "2019-05-09"), ("ABNB", "2020-12-09"), ("RIVN", "2021-11-09"), ("CART", "2023-09-18"),
             ("ARM", "2023-09-13"), ("RDDT", "2024-03-20")]
    if a.probe_ticker and a.probe_date:
        tests.append((a.probe_ticker, a.probe_date))
    print("== 1. iBorrowDesk (IBKR borrow fee + shares available, daily archive)", flush=True)
    for t, d in tests:
        code, txt, _ = _req(IBD.format(t=t), tries=1, timeout=15)
        if code == 0:
            print(f"  {t}: no response ({txt[:100]}) -> iBorrowDesk unreachable from here, skipping it", flush=True)
            break
        if code != 200:
            print(f"  {t}: HTTP {code} {txt[:120]!r}", flush=True); continue
        try:
            js = json.loads(txt)
        except ValueError:
            print(f"  {t}: not JSON {txt[:120]!r}"); continue
        rows = _ibd_rows(js)
        keys = sorted(js) if isinstance(js, dict) else type(js).__name__
        first10 = [x for x in rows if d <= x[0] <= (dt.date.fromisoformat(d) + dt.timedelta(days=14)).isoformat()]
        print(f"  {t} IPO {d}: keys {keys}; daily rows {len(rows)} "
              f"{rows[0][0] if rows else '-'}..{rows[-1][0] if rows else '-'}; rows in first 14 days {len(first10)}"
              + (f"; first {first10[:3]}" if first10 else ""))
        time.sleep(1.0)
    print("== 2. FINRA daily short volume (CNMS, from 2018-08-01)", flush=True)
    code, txt, _ = _req(SHVOL.format(d="20240321"), tries=2, timeout=20)
    print(f"  2024-03-21 HTTP {code}; header {txt.splitlines()[0][:100]!r}" if code == 200 else f"  HTTP {code}")
    print("== 3. SEC fails-to-deliver (half-month zip files)")
    h = {"User-Agent": os.environ.get("SEC_UA", "IPO research script research@example.com")}
    for ym, hh in (("202403", "b"), ("201905", "a")):
        code, txt, _ = _req(FTD.format(ym=ym, h=hh), h, tries=2, timeout=30)
        print(f"  cnsfails{ym}{hh}.zip HTTP {code} ({len(txt)} bytes)")
        if code == 403:
            print("    SEC refused the User-Agent: export SEC_UA='Your Name you@yourdomain.com' and rerun")
    print("== 4. Nasdaq Reg SHO threshold list (daily)")
    for d in ("20240401", "20190520"):
        code, txt, _ = _req(NQTH.format(d=d), tries=2, timeout=20)
        print(f"  nasdaqth{d}.txt HTTP {code}; {txt.splitlines()[0][:80]!r}" if code == 200 and txt else f"  {d} HTTP {code}")
    print("== 5. Wayback snapshots of IBKR's usa.txt")
    for u in ("ftp2.interactivebrokers.com/usa.txt", "ftp3.interactivebrokers.com/usa.txt", "ftp.interactivebrokers.com/usa.txt"):
        code, txt, _ = _req(WAYBACK.format(u=u), tries=2, timeout=30)
        try:
            n = max(0, len(json.loads(txt)) - 1) if code == 200 and txt.strip() else 0
        except ValueError:
            n = 0
        print(f"  {u}: HTTP {code}, snapshots {n}")
    print("SOURCES PROBE done")


def cmd_iborrow(a, U):
    os.makedirs(f"{a.dir}/iborrow", exist_ok=True)
    todo = [r for r in U if not os.path.exists(f"{a.dir}/iborrow/{r['t']}_{r['date']}.json")]
    print(f"iborrow: {len(todo)} IPOs to fetch", flush=True)
    dead = 0
    for i, r in enumerate(todo):
        code, txt, _ = _req(IBD.format(t=r["t"]), tries=2, timeout=20)
        dead = dead + 1 if code == 0 else 0
        if dead >= 3:
            print("iborrow: no response 3 times in a row -> iBorrowDesk unreachable, stopping (rerun resumes)")
            return
        if code == 429:
            print("iborrow: rate limited, sleeping 60 s", flush=True); time.sleep(60); continue
        if code not in (200, 404):
            print("iborrow", r["t"], "HTTP", code, txt[:100], flush=True); time.sleep(5); continue
        rows = []
        if code == 200:
            try:
                rows = _ibd_rows(json.loads(txt))
            except ValueError:
                pass
        end = (dt.date.fromisoformat(r["date"]) + dt.timedelta(days=150)).isoformat()
        keep = [x for x in rows if r["date"] <= x[0] <= end]
        _save(f"{a.dir}/iborrow/{r['t']}_{r['date']}.json", {"rows": keep, "all_first": rows[0][0] if rows else None,
                                                             "http": code})
        if i % 50 == 0:
            print(f"iborrow {i}/{len(todo)} {r['t']} {r['date']} rows={len(keep)} first={rows[0][0] if rows else '-'}",
                  flush=True)
        time.sleep(1.0 / a.rps)
    print("iborrow done")


def cmd_ftd(a, U):
    """SEC fails-to-deliver: half-month files covering each IPO's first 60 days, rows for universe tickers only
    -> DIR/ftd/YYYYMMh.json {sym: [[settle date, qty], ...]}."""
    import io, zipfile
    os.makedirs(f"{a.dir}/ftd", exist_ok=True)
    syms, need = {r["t"] for r in U}, set()
    for r in U:
        d = dt.date.fromisoformat(r["date"])
        for k in range(0, 75, 10):
            x = d + dt.timedelta(days=k)
            need.add(f"{x.year}{x.month:02d}{'a' if x.day <= 15 else 'b'}")
    todo = sorted(n for n in need if not os.path.exists(f"{a.dir}/ftd/{n}.json"))
    h = {"User-Agent": os.environ.get("SEC_UA", "IPO research script research@example.com")}
    print(f"ftd: {len(need)} half-months, {len(todo)} to fetch", flush=True)
    for n in todo:
        url = FTD.format(ym=n[:6], h=n[6])
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                _save(f"{a.dir}/ftd/{n}.json", {}); continue
            print("ftd", n, "HTTP", e.code, flush=True); time.sleep(5); continue
        out = {}
        z = zipfile.ZipFile(io.BytesIO(raw))
        for nm in z.namelist():
            for ln in z.read(nm).decode("latin-1").splitlines()[1:]:
                f = ln.split("|")
                if len(f) >= 4 and f[2] in syms:
                    try:
                        out.setdefault(f[2], []).append([f"{f[0][:4]}-{f[0][4:6]}-{f[0][6:8]}", float(f[3] or 0)])
                    except ValueError:
                        pass
        _save(f"{a.dir}/ftd/{n}.json", out)
        print("ftd", n, "symbols", len(out), flush=True)
        time.sleep(0.5)
    print("ftd done")


def cmd_threshold(a, U):
    """Nasdaq Reg SHO threshold list per trading day in each IPO's first 30 bars -> DIR/thresh/YYYYMMDD.json [syms]."""
    os.makedirs(f"{a.dir}/thresh", exist_ok=True)
    syms, need = {r["t"] for r in U}, set()
    for r in U:
        for b in _bars(a.dir, r)[:30]:
            need.add(b[0].replace("-", ""))
    todo = sorted(d for d in need if not os.path.exists(f"{a.dir}/thresh/{d}.json"))
    print(f"threshold: {len(need)} dates, {len(todo)} to fetch", flush=True)
    for i, d in enumerate(todo):
        code, txt, _ = _req(NQTH.format(d=d))
        if code not in (200, 404):
            print("threshold", d, "HTTP", code, flush=True); time.sleep(5); continue
        hit = sorted({ln.split("|")[0] for ln in txt.splitlines()[1:] if ln.split("|")[0] in syms}) if code == 200 else []
        _save(f"{a.dir}/thresh/{d}.json", {"http": code, "syms": hit})
        if i % 100 == 0:
            print(f"threshold {i}/{len(todo)} {d} http={code} hits={len(hit)}", flush=True)
        time.sleep(0.3)
    print("threshold done")


# ---------------- report ----------------

def _series(rows, val):
    out = []
    for x in rows or []:
        d = str(x.get("date") or x.get("Date") or "")[:10]
        v = x.get(val)
        if d and v is not None:
            out.append((d, float(v)))
    return sorted(out)


def _at(series, d):
    v = None
    for sd, sv in series:
        if sd > d:
            break
        v = sv
    return v


def load_borrow(d, r):
    p = f"{d}/iborrow/{r['t']}_{r['date']}.json"
    if not os.path.exists(p):
        return None
    rows = json.load(open(p)).get("rows") or []
    return {"ctb": [(x[0], x[1]) for x in rows], "ctbn": [], "av": [(x[0], x[2]) for x in rows]}


def real_cost(b, d0, d1):
    """Sum of the daily cost to borrow (annual %, latest value at/before each calendar day) from d0 to d1."""
    day, end, s, miss = dt.date.fromisoformat(d0), dt.date.fromisoformat(d1), 0.0, 0
    ser = b["ctbn"] or b["ctb"]
    while day < end:
        v = _at(ser, day.isoformat())
        if v is None:
            miss += 1
        else:
            s += v / 100 / 365
        day += dt.timedelta(days=1)
    return s, miss


def report_extra(a, sel, grid, P, line, stats, boot, trade):
    from ipo_short import ENTRIES
    have = {}
    for r in sel:
        b = load_borrow(a.dir, r)
        if b and (b["ctb"] or b["av"]):
            have[(r["t"], r["date"])] = b
    P(f"\n== REAL BORROW (iBorrowDesk = IBKR fee + shares available): {len(have)} of {len(sel)} IPOs have iBorrowDesk rows")
    if have:
        firsts = []
        for r in sel:
            b = have.get((r["t"], r["date"]))
            if not b:
                continue
            fi = next((i for i, bar in enumerate(r["bars"][:60]) if (_at(b["av"], bar[0]) or 0) > 0), None)
            firsts.append(fi)
        n = len(firsts)
        for lo, hi, lbl in ((0, 0, "day 1"), (1, 1, "day 2"), (2, 4, "days 3-5"), (5, 9, "days 6-10"),
                            (10, 59, "days 11-60")):
            k = sum(1 for f in firsts if f is not None and lo <= f <= hi)
            P(f"  first day with shares available: {lbl:<11} {k:>4} ({k / n * 100:4.0f}%)")
        k = sum(1 for f in firsts if f is None)
        P(f"  first day with shares available: never <=60  {k:>4} ({k / n * 100:4.0f}%)")
        for e in ("d2open", "d3close", "d5close", "d10close"):
            for H in (5, 21):
                xs0, xs1, ctbs, nav = [], [], [], 0
                for t in grid[(e, H)]:
                    r = t["r"]; b = have.get((r["t"], r["date"]))
                    if not b:
                        continue
                    ei = dict((x[0], x[1]) for x in ENTRIES)[e]
                    ed = r["bars"][ei][0]
                    av = _at(b["av"], ed)
                    if not av or av <= 0:
                        nav += 1; continue
                    xd = (dt.date.fromisoformat(ed) + dt.timedelta(days=t["days"])).isoformat()
                    c, _ = real_cost(b, ed, xd)
                    ctb = _at(b["ctbn"] or b["ctb"], ed)
                    if ctb is not None:
                        ctbs.append(ctb)
                    xs0.append(t["net"]); xs1.append(-1.0 if t["liq"] else max(-1.0, t["net"] - c))
                med = statistics.median(ctbs) if ctbs else float("nan")
                P(f"  {e} H{H}: shortable on entry day {len(xs1)} of {len(xs1) + nav}; median IBKR fee at entry {med:.0f}%/yr")
                P(line("    borrow 0", stats(xs0)))
                P(line("    real IBKR fee", stats(xs1)))
        P("  -- rule: enter at the close of the FIRST trading day IBKR shows shares available (real IBKR fee over the hold)")
        for H in (5, 10, 21, 42):
            trs = []
            for r in sel:
                b = have.get((r["t"], r["date"]))
                if not b:
                    continue
                fi = next((i for i, bar in enumerate(r["bars"][:60]) if (_at(b["av"], bar[0]) or 0) > 0), None)
                if fi is None:
                    continue
                t = trade(r, r["bars"], ("ibkr_first", fi, "c"), H, a.cost, 0)
                if not t:
                    continue
                ed = r["bars"][fi][0]
                c, _ = real_cost(b, ed, (dt.date.fromisoformat(ed) + dt.timedelta(days=t["days"])).isoformat())
                t["net"] = -1.0 if t["liq"] else max(-1.0, t["net"] - c)
                t.update(date=r["date"], r=r); trs.append(t)
            s = stats([t["net"] for t in trs])
            P(line(f"first-available H{H}", s, boot(trs, "net") if s else None))
            if s and H == 21:
                hs = {}
                for t in trs:
                    hs.setdefault(f"{t['date'][:4]}H{1 if int(t['date'][5:7]) <= 6 else 2}", []).append(t["net"])
                for h in sorted(hs):
                    P(line("    " + h, stats(hs[h])))
    # ---- FINRA
    sv = {}
    if os.path.isdir(f"{a.dir}/shvol"):
        for f in os.listdir(f"{a.dir}/shvol"):
            if f.endswith(".json"):
                sv[f[:8]] = json.load(open(f"{a.dir}/shvol/{f}"))
    if sv:
        P("\n== FINRA short volume share (short / total, consolidated NMS) on the first 5 days")
        for i in range(5):
            xs = []
            for r in sel:
                if len(r["bars"]) > i:
                    x = sv.get(r["bars"][i][0].replace("-", ""), {}).get(r["t"])
                    if x and x[1] > 0:
                        xs.append(x[0] / x[1])
            if xs:
                P(f"  day {i + 1}: n {len(xs)}  median {statistics.median(xs) * 100:.0f}%  "
                  f"share >= 20%: {sum(x >= 0.2 for x in xs) / len(xs) * 100:.0f}%")
        for e, ei in (("d3close", 2), ("d5close", 4)):
            P(f"  -- {e} H21 by short volume share on the entry day")
            g = {}
            for t in grid[(e, 21)]:
                r = t["r"]; x = sv.get(r["bars"][ei][0].replace("-", ""), {}).get(r["t"])
                k = "no file" if not x or x[1] <= 0 else ("<10%" if x[0] / x[1] < 0.1 else
                                                          "10-25%" if x[0] / x[1] < 0.25 else "25%+")
                g.setdefault(k, []).append(t["net"])
            for k in sorted(g):
                P(line(k, stats(g[k])))
    si = {}
    if os.path.isdir(f"{a.dir}/si"):
        for r in sel:
            p = f"{a.dir}/si/{r['t']}_{r['date']}.json"
            if os.path.exists(p):
                si[(r["t"], r["date"])] = json.load(open(p))
    if si:
        P(f"\n== FINRA short interest: {len(si)} IPOs with rows; 'meaningful' = SI >= 2% of the shares offered")
        g, gate = {}, {H: [] for H in (5, 21)}
        for r in sel:
            rows = si.get((r["t"], r["date"]))
            if rows is None or not (r["sh"] == r["sh"] and r["sh"] > 0):
                continue
            hit = next((d for d, v in rows if v >= 0.02 * r["sh"]), None)
            lim = r["bars"][14][0] if len(r["bars"]) > 14 else "9999"
            g[(r["t"], r["date"])] = "SI >= 2% by day 15" if hit and hit <= lim else "not by day 15"
            if hit:
                gi = next((i for i, b in enumerate(r["bars"]) if b[0] >= hit), None)
                for H in gate:
                    t = trade(r, r["bars"], ("si_gate", gi, "c"), H, a.cost, 0) if gi is not None else None
                    if t:
                        t.update(date=r["date"], r=r); gate[H].append(t)
        for e in ("d3close", "d5close"):
            P(f"  -- {e} H21 by short interest by day 15")
            gg = {}
            for t in grid[(e, 21)]:
                k = g.get((t["r"]["t"], t["r"]["date"]))
                if k:
                    gg.setdefault(k, []).append(t["net"])
            for k in sorted(gg):
                P(line(k, stats(gg[k])))
        for H, trs in gate.items():
            s = stats([t["net"] for t in trs])
            P(line(f"SI-gate entry H{H} (0 borrow)", s, boot(trs, "net") if s else None))
    # ---- FTD + threshold
    ftd = {}
    if os.path.isdir(f"{a.dir}/ftd"):
        for f in os.listdir(f"{a.dir}/ftd"):
            if f.endswith(".json"):
                for sym, rows in json.load(open(f"{a.dir}/ftd/{f}")).items():
                    ftd.setdefault(sym, []).extend(rows)
    th = {}
    if os.path.isdir(f"{a.dir}/thresh"):
        for f in os.listdir(f"{a.dir}/thresh"):
            if f.endswith(".json"):
                th[f[:8]] = set(json.load(open(f"{a.dir}/thresh/{f}")).get("syms") or [])
    if ftd or th:
        P("\n== Fails-to-deliver / threshold list (first 30 days)")
        for e in ("d3close", "d5close"):
            gf, gt = {}, {}
            for t in grid[(e, 21)]:
                r = t["r"]
                end = (dt.date.fromisoformat(r["date"]) + dt.timedelta(days=30)).isoformat()
                if ftd and r["sh"] == r["sh"] and r["sh"] > 0:
                    mx = max([q for d, q in ftd.get(r["t"], []) if r["date"] <= d <= end] or [0])
                    gf.setdefault("big fails (>=1% of offer)" if mx >= 0.01 * r["sh"] else "no big fails", []).append(t["net"])
                if th:
                    on = any(r["t"] in th.get(b[0].replace("-", ""), ()) for b in r["bars"][:30])
                    gt.setdefault("on threshold list" if on else "never on list", []).append(t["net"])
            for name, g in (("FTD", gf), ("threshold", gt)):
                if g:
                    P(f"  -- {e} H21 by {name}")
                    for k in sorted(g):
                        P(line(k, stats(g[k])))

