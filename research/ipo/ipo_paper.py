"""Forward PAPER book for IPO shorts (12-15, Jerome 'let's do it' after the $500M+ out-of-sample pass).
Never trades. Stdlib + the bar sources in ipo_short.py (ycffi needs curl_cffi, as for `bars`). Runs on the Mac.

Rule (the backtest lead, research/ipo/ipo_stops.py): every non-SPAC US IPO with deal size >= --min-usd ($M, default
500); short at the close of trading day 63 (bar 62, listing day = bar 0); cover at the close of trading day 126
(bar 125, ~6 months); no stop (a +50% stop is tracked as information only). Paper size per trade = --size % of
--nav, capped at --adv-pct % of the 5-day median dollar volume ending at the entry bar.

Borrow: IBKR's public shortable file (ftp2.interactivebrokers.com usa.txt, same source as ibkr_log.py) is read on
every `sync`: at entry the fee (%/yr) and shares available are stored with the read time and the lag in days from
the entry close (entry is booked from bars, so a late sync still books the right price; only the borrow read is
late). While a position is open every sync appends one borrow row per UTC day; net P&L is shown at 0 / 5% and at
the REAL logged fee (each day's fee carried forward). The Fly logger's daily files (mzfq-drift /data/ibkr/daily)
hold exact-day snapshots if a lag matters later.

Files (all written atomically .tmp + os.replace; every rerun resumes):
  DIR/paper/cal/YYYY-MM.json   Nasdaq IPO calendar, last --months months (refetched each sync for current months)
  DIR/paper/bars/T_DATE.json   daily bars per candidate (refetched while the IPO is in its first ~130 bars)
  DIR/paper/manual.json        IPOs added by hand (`add`), merged with the calendar
  DIR/paper/book.json          the ledger: one record per IPO (state upcoming / open / closed / skipped)
  DIR/paper/sync.log           one line per sync

Commands:
  sync                  calendar -> candidates -> bars -> entries / exits / marks -> IBKR borrow -> book.json
  report                open, closed and upcoming positions, totals vs the backtest (+8.9%/trade at 5% borrow)
  add T DATE USD_M      add an IPO by hand (e.g. if the calendar misses it): add ANT 2026-11-19 81000
  probe                 one calendar month, one bar fetch and one IBKR read, raw replies (check before the first sync)

QQQ hedge (12-16, Jerome said yes after ipo_hedge.py: equal-dollar QQQ took the $10M 1x book from Sharpe ~0.8 to 1.19):
every position also carries a paper LONG QQQ leg of the same notional, opened at the QQQ close on the short's entry date
and closed at the QQQ close on its exit date (marked at the short's mark date while open). QQQ closes are dividend-
adjusted when curl_cffi is installed (ipo_hedge.fetch_etf), else raw closes from the bar sources; DIR/paper/bars/QQQ.json.
Hedged net = short net + QQQ return - --hcost (0.02% round trip). Looked up by date, so a late sync books the same prices.
"""
import argparse, datetime as dt, ftplib, io, json, os, statistics, sys, time
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)  # 12-16: py3.12 utcnow warnings looked like tracebacks in fly logs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ipo_short as S  # noqa: E402

HEDGE = "QQQ"

ENTRY_BAR, EXIT_BAR = 62, 125  # close of trading day 63 / 126
BT_MEAN = 8.9                  # backtest $500M+ d63close 6m no stop, 5% borrow (12-15 OOS run)
# NYSE full-day closures, used only to estimate future entry / exit dates (booking uses real bars)
HOLIDAYS = {"2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03",
            "2026-09-07", "2026-11-26", "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26",
            "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24", "2028-01-17"}


def save(path, obj):
    S.save(path, obj)


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def trading_day(date, n):
    """date of trading day n (1 = date itself if it is a trading day) counted from listing date."""
    d = dt.date.fromisoformat(date)
    k = 0
    while True:
        if d.weekday() < 5 and d.isoformat() not in HOLIDAYS:
            k += 1
            if k == n:
                return d.isoformat()
        d += dt.timedelta(days=1)


# 12-16: ftp3 no longer answers (Mac OSError 51, Fly 113); ftp2 is the live host. IPO_IBKR_HOSTS overrides.
IBKR_HOSTS = [h for h in os.environ.get("IPO_IBKR_HOSTS", "ftp2.interactivebrokers.com,ftp3.interactivebrokers.com").split(",") if h]


def _ftp_get(host, verbose):
    buf = io.BytesIO()
    ftp = ftplib.FTP(timeout=60)
    ftp.connect(host, 21, timeout=60)
    try:
        ftp.login("shortstock", "")
        ftp.set_pasv(True)
        ftp.retrbinary("RETR usa.txt", buf.write)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()
    return buf.getvalue()


def _fetch_host(host, errs, verbose):
    """usa.txt from one host: ftplib per IPv4 address, curl -4, ftplib by name; None if all fail."""
    import socket, subprocess
    try:
        v4 = sorted({ai[4][0] for ai in socket.getaddrinfo(host, 21, socket.AF_INET, socket.SOCK_STREAM)})
    except Exception as e:
        v4 = []; errs.append(f"dns v4 {e!r}"[:90])
    if verbose:
        try:
            allv = sorted({ai[4][0] for ai in socket.getaddrinfo(host, 21)})
        except Exception as e:
            allv = [repr(e)[:60]]
        print(f"  IBKR host {host}: v4 {v4} all {allv}", flush=True)
    for ip in v4[:3]:
        try:
            data = _ftp_get(ip, verbose)
            if verbose: print(f"  IBKR ftplib via {ip}: {len(data)} bytes", flush=True)
            return data
        except Exception as e:
            errs.append(f"ftplib {ip} {e!r}"[:90])
            if verbose: print(f"  IBKR ftplib via {ip} failed: {e!r}"[:140], flush=True)
    try:
        r = subprocess.run(["curl", "-4", "-s", "-S", "--max-time", "90", f"ftp://shortstock:@{host}/usa.txt"],
                           capture_output=True, timeout=120)
        if r.returncode == 0 and r.stdout:
            if verbose: print(f"  IBKR curl -4: {len(r.stdout)} bytes", flush=True)
            return r.stdout
        errs.append(f"curl rc {r.returncode} {r.stderr[:80]!r}")
        if verbose: print(f"  IBKR curl -4 failed: rc {r.returncode} {r.stderr[:120]!r}", flush=True)
    except Exception as e:
        errs.append(f"curl {e!r}"[:90])
    try:
        return _ftp_get(host, verbose)
    except Exception as e:
        errs.append(f"ftplib {host} {e!r}"[:90])
        if verbose: print(f"  IBKR ftplib {host} failed: {e!r}"[:140], flush=True)
    return None


def _fetch_usa(verbose=False):
    """usa.txt bytes, trying (1) ftplib to each IPv4 address of the host, (2) curl -4 (handles EPSV/PASV quirks),
    (3) ftplib by hostname, (4) Fly: `fly ssh console -a $IPO_IBKR_FLY (mzfq-drift) -C 'python3 /data/ibkr/ibkr_log.py dump'`
    (set IPO_IBKR_FLY='' to skip). 12-16: Jerome's Mac got OSError 51 'Network is unreachable' on the plain ftplib call."""
    import subprocess
    errs = []
    for host in IBKR_HOSTS:
        data = _fetch_host(host, errs, verbose)
        if data:
            return data
    # (4) 12-16: Jerome's network blocks port 21 -> read it on Fly (ibkr_log.py dump) over `fly ssh console`
    app = os.environ.get("IPO_IBKR_FLY", "mzfq-drift")
    script = os.environ.get("IPO_IBKR_FLY_SCRIPT", "/data/ibkr/ibkr_log.py")
    if app:
        try:
            r = subprocess.run(["fly", "ssh", "console", "-a", app, "-C", f"python3 {script} dump"],
                               capture_output=True, timeout=180)
            out = r.stdout.decode("latin-1")
            if "=====USA.TXT.GZ.B64=====" in out and "=====END=====" in out:
                import base64, gzip
                b64 = out.split("=====USA.TXT.GZ.B64=====", 1)[1].split("=====END=====", 1)[0]
                data = gzip.decompress(base64.b64decode("".join(b64.split())))
                if verbose: print(f"  IBKR via Fly {app}: {len(data)} bytes", flush=True)
                return data
            msg = (out.strip().splitlines() or [""])[-1][:100] + " " + r.stderr.decode("latin-1").strip()[-100:]
            errs.append(f"fly {app}: {msg}")
            if verbose: print(f"  IBKR via Fly {app} failed: rc {r.returncode} {msg}", flush=True)
        except Exception as e:
            errs.append(f"fly {e!r}"[:90])
            if verbose: print(f"  IBKR via Fly failed: {e!r}"[:140], flush=True)
    raise OSError("; ".join(errs))


def ibkr_read(verbose=False):
    """-> (read_utc, {sym: (fee, avail, plus)}) or (None, {}) on failure."""
    try:
        data = _fetch_usa(verbose)
    except Exception as e:
        print("IBKR read failed:", str(e)[:400], flush=True)
        return None, {}
    buf = io.BytesIO(data)
    hdr, out = None, {}
    for ln in buf.getvalue().decode("latin-1").splitlines():
        if ln.startswith("#SYM"):
            hdr = [h.strip().lstrip("#") for h in ln.split("|")]
        elif ln.startswith("#") or not ln.strip() or not hdr:
            continue
        else:
            row = dict(zip(hdr, ln.split("|")))
            sym = (row.get("SYM") or "").strip()
            av = (row.get("AVAILABLE") or "").strip()
            try:
                fee = float((row.get("FEERATE") or "").strip() or "nan")
            except ValueError:
                fee = float("nan")
            try:
                avail = float(av.lstrip(">").replace(",", "") or "nan")
            except ValueError:
                avail = float("nan")
            if sym:
                out[sym] = (fee, avail, av.startswith(">"))
    return dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M"), out


def calendar(d, months):
    os.makedirs(f"{d}/cal", exist_ok=True)
    today = dt.date.today()
    first = (today.replace(day=1) - dt.timedelta(days=31 * (months - 1))).replace(day=1)
    rows = []
    for ym in S.months(first.strftime("%Y-%m"), today.strftime("%Y-%m")):
        p = f"{d}/cal/{ym}.json"
        old = ym < (today - dt.timedelta(days=40)).strftime("%Y-%m")  # months closed > 40 d ago are final
        if not (old and os.path.exists(p)):
            try:
                got = [x for x in (S.norm(r) for r in S.priced_rows(S.get(S.CAL_URL.format(ym=ym)))) if x]
                save(p, got)
                time.sleep(1.0)
            except Exception as e:
                print(f"calendar {ym} failed: {repr(e)[:120]} (using saved copy if any)", flush=True)
        rows += load(p, [])
    for r in load(f"{d}/manual.json", []):
        rows.append(r)
    return rows


def candidates(rows, min_usd):
    out, seen = {}, set()
    for r in rows:
        k = (r["t"], r["date"])
        if not r["t"] or k in seen:
            continue
        seen.add(k)
        if S.SPAC.search(r.get("name", "")) or (r["t"].endswith("U") and r.get("px") == 10):
            continue
        usd = r.get("usd")
        if not (usd == usd and usd and usd >= min_usd * 1e6):
            continue
        out[f"{r['t']}_{r['date']}"] = r
    return out


def fetch_bars(t, date):
    for fn in (S.ycffi_bars, S.nasdaq_bars):
        try:
            b = fn(t, date)
            if b.get("bars"):
                return b
        except ImportError:
            continue  # curl_cffi missing: fall through to nasdaq
        except Exception as e:
            print(f"  bars {t} via {fn.__name__}: {repr(e)[:100]}", flush=True)
    return {"bars": []}


def done_bars(bars):
    """drop today's bar while the US session is still open (a partial bar must never be booked as a close)."""
    try:
        from zoneinfo import ZoneInfo
        now = dt.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        now = dt.datetime.utcnow() - dt.timedelta(hours=5)
    if bars and bars[-1][0] >= now.date().isoformat() and (now.hour, now.minute) < (16, 30):
        return bars[:-1]
    return bars


def net_at(p, fee_pct_yr):
    """short net % at a flat borrow fee, to the exit (closed) or the last mark (open)."""
    x = p.get("exit_px") or p.get("mark_px")
    d1 = p.get("exit_date") or p.get("mark_date")
    if not x or not d1:
        return None
    days = (dt.date.fromisoformat(d1) - dt.date.fromisoformat(p["entry_date"])).days
    g = -1.0 if p.get("liq") else (p["entry_px"] - x) / p["entry_px"]
    return max(-1.0, g - 0.003 - fee_pct_yr / 100 * days / 365) * 100


def net_real(p):
    """net % with the logged IBKR fee, each UTC day's fee carried forward; None until a fee is logged."""
    log = [r for r in p.get("borrow", []) if r.get("fee") == r.get("fee") and r.get("fee") is not None]
    x = p.get("exit_px") or p.get("mark_px")
    d1 = p.get("exit_date") or p.get("mark_date")
    if not log or not x or not d1:
        return None
    d = dt.date.fromisoformat(p["entry_date"])
    end = dt.date.fromisoformat(d1)
    fee, i, cost = log[0]["fee"], 0, 0.0
    while d < end:
        while i < len(log) and log[i]["day"] <= d.isoformat():
            fee = log[i]["fee"]; i += 1
        cost += fee / 100 / 365
        d += dt.timedelta(days=1)
    g = -1.0 if p.get("liq") else (p["entry_px"] - x) / p["entry_px"]
    return max(-1.0, g - 0.003 - cost) * 100


def qqq_closes(d, since):
    """{date: close} for QQQ from `since`; refetched each sync, saved to DIR/paper/bars/QQQ.json (kept if a fetch fails)."""
    p = f"{d}/bars/{HEDGE}.json"
    js = None
    try:
        import ipo_hedge
        js = {"closes": ipo_hedge.fetch_etf(HEDGE, since)["closes"], "adjusted": True}
    except Exception as e:
        print(f"  {HEDGE} adjusted fetch failed ({repr(e)[:80]}), trying raw bars", flush=True)
        b = fetch_bars(HEDGE, since)
        if b.get("bars"):
            js = {"closes": [[x[0], x[4]] for x in b["bars"]], "adjusted": False}
    if js and js["closes"]:
        save(p, js)
    js = load(p, {"closes": []})
    rows = done_bars([[c[0], 0, 0, 0, c[1], 0] for c in js["closes"]])  # no partial-day close while US is open
    return {r[0]: r[4] for r in rows}


def px_on(closes, day):
    """close on `day` exactly (None if QQQ has no close that day yet)."""
    return closes.get(day) if day else None


def hedge_update(p, q):
    if p.get("state") not in ("open", "closed") or not p.get("entry_date"):
        return
    if p.get("h_exit_px") is not None:
        return  # hedge leg closed: frozen
    # re-read both prices each sync: adjusted closes are restated after every QQQ dividend, entry and mark move together
    v0 = px_on(q, p["entry_date"])
    if v0 is not None:
        p["h_entry_px"] = v0
    end = p.get("exit_date") if p["state"] == "closed" else p.get("mark_date")
    v = px_on(q, end)
    if v is not None:
        p["h_mark_date"], p["h_mark_px"] = end, v
        if p["state"] == "closed":
            p["h_exit_px"] = v


def hedge_ret(p, hcost):
    """QQQ leg return % to the exit / last mark, net of hcost; None until both prices exist on the right dates."""
    end = p.get("exit_date") or p.get("mark_date")
    if p.get("h_entry_px") is None or p.get("h_mark_date") != end or not p.get("h_mark_px"):
        return None
    return (p["h_mark_px"] / p["h_entry_px"] - 1) * 100 - hcost


def hedged(v, p, hcost):
    h = hedge_ret(p, hcost)
    return None if v is None or h is None else v + h


def cmd_sync(a):
    d = f"{a.dir}/paper"
    os.makedirs(f"{d}/bars", exist_ok=True)
    book = load(f"{d}/book.json", {})
    meta = load(f"{d}/meta.json", {})
    if "start" not in meta:  # first sync = the day the forward book starts; earlier entries are flagged pre_start
        meta["start"] = dt.datetime.utcnow().date().isoformat()
        save(f"{d}/meta.json", meta)
    cands = candidates(calendar(d, a.months), a.min_usd)
    horizon = (dt.date.today() - dt.timedelta(days=200)).isoformat()  # ~126 trading days + slack
    read_t, ib = ibkr_read()
    today = dt.datetime.utcnow().date().isoformat()
    n_new = n_ent = n_exit = 0
    for k, r in sorted(cands.items(), key=lambda kv: kv[1]["date"]):
        p = book.get(k)
        if p is None:
            if r["date"] < horizon:
                continue  # listed too long ago to reach day 126 inside the paper period
            p = book[k] = {"t": r["t"], "name": r.get("name", ""), "ipo": r["date"], "usd_m": round(r["usd"] / 1e6),
                           "state": "upcoming", "est_entry": trading_day(r["date"], ENTRY_BAR + 1),
                           "est_exit": trading_day(r["date"], EXIT_BAR + 1), "borrow": []}
            n_new += 1
        if p["state"] in ("closed", "skipped"):
            continue
        if read_t:  # 12-16 dashboard: latest IBKR fee / shares for every upcoming or open name, each sync
            f = ib.get(r["t"])
            p["borrow_now"] = {"read": read_t, "fee": f[0] if f else None, "avail": f[1] if f else None,
                               "plus": f[2] if f else None, "listed": bool(f)}
        bp = f"{d}/bars/{k}.json"
        b = fetch_bars(r["t"], r["date"])
        if b.get("bars"):
            save(bp, b)
        bars = done_bars(load(bp, {}).get("bars", []))
        if not bars:
            continue
        p["est_entry"] = trading_day(bars[0][0], ENTRY_BAR + 1)  # from the real first bar (priced date can be the day before)
        p["est_exit"] = trading_day(bars[0][0], EXIT_BAR + 1)
        if abs((dt.date.fromisoformat(bars[0][0]) - dt.date.fromisoformat(r["date"])).days) > 7:
            p["state"] = "skipped"; p["why"] = f"first bar {bars[0][0]} far from IPO date (ticker reuse?)"
            continue
        p["bars"] = len(bars)
        if p["state"] == "upcoming" and len(bars) > ENTRY_BAR:
            e = bars[ENTRY_BAR]
            adv = statistics.median([x[4] * x[5] for x in bars[max(0, ENTRY_BAR - 4):ENTRY_BAR + 1]])
            want = a.size / 100 * a.nav
            p.update(state="open", entry_date=e[0], entry_px=e[4], adv=round(adv), notional=round(min(want, a.adv_pct / 100 * adv)),
                     adv_capped=want > a.adv_pct / 100 * adv)
            f = ib.get(r["t"])
            p["entry_borrow"] = {"read": read_t, "lag_d": (dt.date.today() - dt.date.fromisoformat(e[0])).days,
                                 "fee": f[0] if f else None, "avail": f[1] if f else None,
                                 "plus": f[2] if f else None, "listed": bool(f)}
            p["pre_start"] = e[0] < meta["start"]  # entered before the book started: price from bars, borrow read late
            n_ent += 1
        if p["state"] == "open":
            j = min(EXIT_BAR, len(bars) - 1)
            path = bars[ENTRY_BAR + 1:j + 1]
            hi = max([x[2] for x in path] or [p["entry_px"]])
            p["max_up_pct"] = round((hi / p["entry_px"] - 1) * 100, 1)
            p["liq"] = hi >= 2 * p["entry_px"]
            p["stop50_hit"] = hi >= 1.5 * p["entry_px"]  # information only, the rule has no stop
            p["mark_date"], p["mark_px"] = bars[j][0], bars[j][4]
            if len(bars) > EXIT_BAR:
                p.update(state="closed", exit_date=bars[EXIT_BAR][0], exit_px=bars[EXIT_BAR][4])
                n_exit += 1
            elif read_t and (not p["borrow"] or p["borrow"][-1]["day"] < today):
                f = ib.get(r["t"])
                p["borrow"].append({"day": today, "read": read_t, "fee": f[0] if f else None,
                                    "avail": f[1] if f else None, "plus": f[2] if f else None})
        time.sleep(a.pace)
    live = [p for p in book.values() if p["state"] in ("open", "closed") and p.get("entry_date")]
    n_h = 0
    if live:
        since = (dt.date.fromisoformat(min(p["entry_date"] for p in live)) - dt.timedelta(days=5)).isoformat()
        q = qqq_closes(d, since)
        for p in live:
            hedge_update(p, q)
            n_h += hedge_ret(p, a.hcost) is not None
    save(f"{d}/book.json", book)
    st = [p["state"] for p in book.values()]
    msg = (f"{dt.datetime.utcnow():%Y-%m-%d %H:%M} UTC sync: candidates {len(cands)}, new {n_new}, entries {n_ent}, "
           f"exits {n_exit}; upcoming {st.count('upcoming')} open {st.count('open')} closed {st.count('closed')}; "
           f"IBKR {'ok ' + str(len(ib)) + ' symbols' if read_t else 'FAILED'}; {HEDGE} hedge priced {n_h}/{len(live)}")
    with open(f"{d}/sync.log", "a") as f:
        f.write(msg + "\n")
    meta.update(last_sync=dt.datetime.utcnow().isoformat(timespec="seconds") + "Z", last_ibkr=read_t,
                last_ibkr_n=len(ib), last_msg=msg)
    save(f"{d}/meta.json", meta)
    print(msg)


def fmt(v, w=7):
    return f"{v:+{w}.1f}%" if v is not None else " " * (w - 2) + "n/a"


def cmd_report(a):
    book = load(f"{a.dir}/paper/book.json", {})
    if not book:
        print("no book yet: run sync first"); return
    ps = sorted(book.values(), key=lambda p: (p.get("est_entry") or "", p["t"]))
    print(f"IPO SHORT PAPER BOOK  (deal >= ${a.min_usd:.0f}M, short day-63 close, cover day-126 close, no stop; "
          f"backtest +{BT_MEAN}%/trade at 5% borrow)\n")
    print("UPCOMING (est. dates from the NYSE calendar; entry = US close that day, ~08:00 next day Melbourne)")
    for p in ps:
        if p["state"] == "upcoming":
            print(f"  {p['t']:<6} {p['name'][:28]:<28} IPO {p['ipo']} ${p['usd_m']:,}M  bars {p.get('bars', 0):>3}  "
                  f"entry ~{p['est_entry']}  exit ~{p['est_exit']}")
    for state in ("open", "closed"):
        rows = [p for p in ps if p["state"] == state]
        print(f"\n{state.upper()} ({len(rows)})")
        for p in rows:
            eb = p.get("entry_borrow") or {}
            fee = eb.get("fee")
            av = eb.get("avail")
            bor = (f"IBKR at entry fee {fee:.2f}%/yr avail {av:,.0f}{'+' if eb.get('plus') else ''} (read {eb.get('read')}, lag {eb.get('lag_d')} d)"
                   if fee is not None and fee == fee else f"IBKR at entry: {'not listed' if eb else 'no read'}")
            end = f"exit {p['exit_date']} @ {p['exit_px']:.2f}" if state == "closed" else f"mark {p.get('mark_date')} @ {p.get('mark_px', 0):.2f}"
            print(f"{'*' if p.get('pre_start') else ' '} {p['t']:<6} in {p['entry_date']} @ {p['entry_px']:.2f}  {end}  net b0 {fmt(net_at(p, 0))} b5 {fmt(net_at(p, 5))} "
                  f"real {fmt(net_real(p))}  max up {p.get('max_up_pct', 0):+.0f}%{'  LIQ' if p.get('liq') else ''}"
                  f"{'  (+50% stop would have hit)' if p.get('stop50_hit') else ''}  size ${p['notional']:,}{' adv-capped' if p.get('adv_capped') else ''}")
            hr = hedge_ret(p, a.hcost)
            hq = (f"{HEDGE} long ${p['notional']:,} in @ {p['h_entry_px']:.2f} -> {p.get('h_mark_px', 0):.2f} ({fmt(hr)})  hedged net b5 "
                  f"{fmt(hedged(net_at(p, 5), p, a.hcost))} real {fmt(hedged(net_real(p), p, a.hcost))}"
                  if hr is not None else f"{HEDGE} leg: not priced yet (QQQ close for {p.get('exit_date') or p.get('mark_date')} missing)")
            print(f"         {bor}")
            print(f"         {hq}")
    start = load(f"{a.dir}/paper/meta.json", {}).get("start", "?")
    print(f"\nbook started {start}; '*' = entry day was before the start (price from bars, borrow read late)")
    alld = [p for p in ps if p["state"] == "closed"]
    for tag, done in (("forward", [p for p in alld if not p.get("pre_start")]), ("incl. *", alld)):
        if not done or (tag == "incl. *" and len(done) == len([p for p in alld if not p.get("pre_start")])):
            continue
        for lbl, fn in (("b0", lambda p: net_at(p, 0)), ("b5", lambda p: net_at(p, 5)), ("real", net_real),
                        ("QQQ-hedged b5", lambda p: hedged(net_at(p, 5), p, a.hcost)),
                        ("QQQ-hedged real", lambda p: hedged(net_real(p), p, a.hcost))):
            xs = [v for v in (fn(p) for p in done) if v is not None]
            if xs:
                print(f"closed {tag} {lbl}: n {len(xs)} mean {statistics.mean(xs):+.1f}% median {statistics.median(xs):+.1f}% "
                      f"win {sum(x > 0 for x in xs) / len(xs) * 100:.0f}%  (backtest +{BT_MEAN}%)")
    for p in ps:
        if p["state"] == "skipped":
            print(f"skipped {p['t']} {p['ipo']}: {p.get('why')}")


def cmd_add(a):
    d = f"{a.dir}/paper"
    os.makedirs(d, exist_ok=True)
    dt.date.fromisoformat(a.date)
    m = load(f"{d}/manual.json", [])
    m = [r for r in m if not (r["t"] == a.t.upper() and r["date"] == a.date)]
    m.append({"t": a.t.upper(), "name": a.name or a.t.upper(), "ex": "", "px": float("nan"), "sh": float("nan"),
              "usd": a.usd_m * 1e6, "date": a.date, "id": "manual"})
    save(f"{d}/manual.json", m)
    print(f"added {a.t.upper()} IPO {a.date} ${a.usd_m:,.0f}M; est entry {trading_day(a.date, ENTRY_BAR + 1)}, "
          f"exit {trading_day(a.date, EXIT_BAR + 1)}; run sync to fetch bars")


def cmd_probe(a):
    ym = dt.date.today().strftime("%Y-%m")
    try:
        rows = [x for x in (S.norm(r) for r in S.priced_rows(S.get(S.CAL_URL.format(ym=ym)))) if x]
        print(f"calendar {ym}: {len(rows)} priced; biggest:",
              sorted(((r['usd'] if r['usd'] == r['usd'] else 0), r['t']) for r in rows)[-3:])
    except Exception as e:
        print("calendar FAILED:", repr(e)[:150])
    t = a.ticker or "AAPL"
    b = fetch_bars(t, (dt.date.today() - dt.timedelta(days=90)).isoformat())
    print(f"bars {t}: {len(b.get('bars', []))} via {b.get('src')}; last {b['bars'][-1] if b.get('bars') else None}")
    rt, ib = ibkr_read(verbose=True)
    print(f"IBKR: {'ok ' + str(len(ib)) + ' symbols at ' + rt if rt else 'FAILED'}; {t} -> {ib.get(t)}")


# 12-16 Jerome: ANT is in the book from the start on every machine (the chat mangles its date + size on a command line)
SEED = [{"t": "ANT", "date": "2026-11-19", "usd_m": 81000, "name": "Anthropic"}]


def seed(d):
    os.makedirs(d, exist_ok=True)
    m = load(f"{d}/manual.json", [])
    have = {(r["t"], r["date"]) for r in m}
    add = [{"t": x["t"], "name": x["name"], "ex": "", "px": float("nan"), "sh": float("nan"), "usd": x["usd_m"] * 1e6,
            "date": x["date"], "id": "manual"} for x in SEED if (x["t"], x["date"]) not in have]
    if add:
        save(f"{d}/manual.json", m + add)
    return len(add)


def _clean(v):
    if isinstance(v, float) and v != v:
        return None
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    return v


def feed(dirpath, hcost=0.02, now=None):
    """read-only dashboard payload from DIR/paper (book.json, meta.json, sync.log); no network."""
    d = f"{dirpath}/paper"
    book = load(f"{d}/book.json", {})
    meta = load(f"{d}/meta.json", {})
    rows = []
    for k, p in book.items():
        r = {x: p.get(x) for x in ("t", "name", "ipo", "usd_m", "state", "est_entry", "est_exit", "bars", "entry_date",
                                   "entry_px", "mark_date", "mark_px", "exit_date", "exit_px", "notional", "adv_capped",
                                   "max_up_pct", "liq", "stop50_hit", "pre_start", "why", "entry_borrow", "borrow_now",
                                   "h_entry_px", "h_mark_px", "h_mark_date")}
        r["key"] = k
        bl = [b for b in p.get("borrow", []) if b.get("fee") is not None]
        r["borrow_last"] = (p.get("borrow") or [None])[-1]
        r["borrow_days"] = len(p.get("borrow", []))
        if p["state"] in ("open", "closed") and p.get("entry_date"):
            r["net_b0"], r["net_b5"], r["net_real"] = net_at(p, 0), net_at(p, 5), net_real(p)
            r["qqq_ret"] = hedge_ret(p, hcost)
            r["hedged_b5"], r["hedged_real"] = hedged(r["net_b5"], p, hcost), hedged(r["net_real"], p, hcost)
            r["pnl_b5_usd"] = None if r["net_b5"] is None else round(r["net_b5"] / 100 * p["notional"], 2)
            r["pnl_hedged_b5_usd"] = None if r["hedged_b5"] is None else round(r["hedged_b5"] / 100 * p["notional"], 2)
            r["fee_avg"] = round(statistics.mean(b["fee"] for b in bl), 3) if bl else None
        rows.append(r)
    rows.sort(key=lambda r: (r.get("est_entry") or "", r["t"]))
    done = [r for r in rows if r["state"] == "closed" and not r.get("pre_start")]
    summ = {}
    for lbl in ("net_b0", "net_b5", "net_real", "hedged_b5", "hedged_real"):
        xs = [r[lbl] for r in done if r.get(lbl) is not None]
        summ[lbl] = ({"n": len(xs), "mean": statistics.mean(xs), "median": statistics.median(xs),
                      "win": sum(x > 0 for x in xs) / len(xs) * 100} if xs else {"n": 0})
    opn = [r for r in rows if r["state"] == "open"]
    try:
        with open(f"{d}/sync.log") as f:
            tail = f.read().splitlines()[-10:]
    except OSError:
        tail = []
    now = time.time() if now is None else now
    ls = meta.get("last_sync")
    age = None
    if ls:
        try:
            age = now - dt.datetime.fromisoformat(ls.rstrip("Z")).replace(tzinfo=dt.timezone.utc).timestamp()
        except ValueError:
            pass
    return _clean({
        "rule": {"min_usd_m": 500, "entry": "short at day-63 close", "exit": "cover at day-126 close", "stop": None,
                 "hedge": f"long {HEDGE}, same $", "hedge_cost_pct": hcost, "backtest_mean_pct": BT_MEAN,
                 "backtest_note": "205 trades 2019-26, 95% range +3.0..+13.9% at 5%/yr borrow"},
        "meta": meta, "sync_age_s": age, "log": tail, "rows": rows, "closed_forward": summ,
        "open_n": len(opn), "open_notional": sum(r.get("notional") or 0 for r in opn),
        "open_pnl_b5_usd": sum(r.get("pnl_b5_usd") or 0 for r in opn),
        "open_pnl_hedged_b5_usd": (sum(r["pnl_hedged_b5_usd"] for r in opn if r.get("pnl_hedged_b5_usd") is not None)
                                   if any(r.get("pnl_hedged_b5_usd") is not None for r in opn) else None),
        "built_ts": now})


def cmd_serve(a, block=True):
    """read-only feed on [::]:PORT/api/feed (Fly private network only; the app has no public service)."""
    import http.server, threading
    cache = {"t": 0, "body": b"{}"}
    lock = threading.Lock()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] not in ("/api/feed", "/health"):
                self.send_error(404); return
            with lock:
                if time.time() - cache["t"] > 20:
                    try:
                        cache["body"] = json.dumps(feed(a.dir, a.hcost)).encode()
                    except Exception as e:  # noqa: BLE001 (never kill the server on a bad read mid-write)
                        cache["body"] = json.dumps({"error": repr(e)[:200]}).encode()
                    cache["t"] = time.time()
                body = cache["body"] if self.path.startswith("/api/feed") else b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *x):
            pass

    import socket

    class Srv(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6  # Fly private network (.internal) is IPv6
        daemon_threads = True
    try:
        srv = Srv(("::", a.port), H)
    except OSError:  # no IPv6 here (a laptop / sandbox): plain IPv4
        Srv.address_family = socket.AF_INET
        srv = Srv(("0.0.0.0", a.port), H)
    print(f"serving {a.dir}/paper feed on [::]:{a.port}/api/feed", flush=True)
    if block:
        srv.serve_forever()
    else:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def cmd_run(a):
    """Fly machine loop: seed ANT, serve the feed, sync now and then every day at --at UTC (default 23:15 = 10:15
    Melbourne AEDT, after the US close; Tue-Sat Melbourne = Mon-Fri UTC). A failed sync retries in 30 min."""
    n = seed(f"{a.dir}/paper")
    print(f"seeded {n} manual IPO(s)", flush=True)
    cmd_serve(a, block=False)
    hh, mm = (int(x) for x in a.at.split(":"))
    last_ok = None
    while True:
        now = dt.datetime.utcnow()
        due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if last_ok is None or (now >= due and last_ok < due):  # last_ok = time of the last good sync
            try:
                cmd_sync(a)
                last_ok = now
            except Exception as e:  # noqa: BLE001
                print(f"{now:%Y-%m-%d %H:%M} UTC sync FAILED: {e!r}"[:300], flush=True)
                with open(f"{a.dir}/paper/sync.log", "a") as f:
                    f.write(f"{now:%Y-%m-%d %H:%M} UTC sync FAILED: {e!r}"[:300] + "\n")
                time.sleep(1800)
                continue
        time.sleep(60)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["sync", "report", "add", "probe", "serve", "run", "seed", "feed"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--dir", default=os.path.expanduser("~/ipo"))
    ap.add_argument("--min-usd", type=float, default=500)
    ap.add_argument("--months", type=int, default=8, help="calendar months to scan back")
    ap.add_argument("--nav", type=float, default=1e6, help="paper NAV for sizing")
    ap.add_argument("--size", type=float, default=10, help="% of NAV per trade")
    ap.add_argument("--adv-pct", type=float, default=2.0)
    ap.add_argument("--pace", type=float, default=2.0, help="seconds between bar fetches")
    ap.add_argument("--hcost", type=float, default=0.02, help="QQQ hedge round-trip cost %%")
    ap.add_argument("--name", default="")
    ap.add_argument("--port", type=int, default=8091, help="serve/run: feed port")
    ap.add_argument("--at", default="23:15", help="run: daily sync time UTC")
    a = ap.parse_args()
    if a.cmd == "seed":
        return print(f"seeded {seed(a.dir + '/paper')} manual IPO(s)")
    if a.cmd == "feed":
        return print(json.dumps(feed(a.dir, a.hcost), indent=1)[:4000])
    if a.cmd == "add":
        if len(a.args) != 3:
            ap.error("add T DATE USD_M")
        a.t, a.date, a.usd_m = a.args[0], a.args[1], float(a.args[2])
        return cmd_add(a)
    a.ticker = a.args[0] if a.args else None
    {"sync": cmd_sync, "report": cmd_report, "probe": cmd_probe, "serve": cmd_serve, "run": cmd_run}[a.cmd](a)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:  # 12-16: Fly stops machines with SIGINT; exit quietly, saves are atomic
        print("stopped (SIGINT)", flush=True)
