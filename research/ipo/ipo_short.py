"""IPO short backtest (12-14, Jerome: expand the shortbook universe to IPOs to lift capacity).

Same simple rule as the shortbook: short a new listing, fixed hold, no stop, 1x (a +100% move = liquidated, -100%).
Universe: US IPOs priced on Nasdaq/NYSE/NYSE American (Nasdaq public IPO calendar), SPACs dropped.
Prices: Yahoo daily bars (split-adjusted). Runs on the Mac (stdlib only); the sandbox can't reach either host.

Stages (each checkpoints per month / per ticker with .tmp + os.replace; a rerun skips what is saved):
  probe                     one month of the calendar + one ticker's bars, prints the raw fields
  cal   --from 2019-01 --to 2026-11     -> DIR/cal/YYYY-MM.json
  bars                      -> DIR/bars/<TICKER>.json  (first --nbars (260) trading days after pricing)
  report [--cost 0.3] [--out report.txt]
  perps  [--perp-since 2024-01-01]  which IPO tickers have a Bybit / Gate / Hyperliquid perp (12-14: Jerome ruled
         crypto stock perps out; kept for reference)
  sources-probe / iborrow / shvol / si-probe / si / ftd / threshold   free borrow evidence, see ipo_borrow.py

Entries (trading day index from the first bar): d1open (first trade; usually NOT shortable, reference only),
d1close, d2open, d3close, d5close, d10close, d21close, d63close. Holds H = 5/10/21/42/63 trading days (~1w/2w/1m/2m/3m), exit at the
close H days after the entry day; H6m = fixed exit ~6 months after listing (close of trading day 126 = bar 125;
a file cut at the fetch cap before that exits at its last bar, ~day 120). Net = short return - round-trip cost - borrow (annual % x calendar days / 365),
borrow rows 0 / 20 / 50 / 100 % a year. Liquidation: high >= 2x entry anywhere in the hold -> -100%.
A ticker whose bars stop inside the hold (delisted / acquired) closes at its last close (counted, 'ended').
Ticker-reuse guard: the first bar must fall within 7 calendar days of the priced date, else MISMATCH (dropped).
Known bias: Yahoo drops many delisted tickers -> missing names skew toward survivors (understates short returns
on the worst names, but also drops ticker-reused ones).

Report: per entry x hold, mean / median / win / worst, 90% month-block bootstrap range of the mean, every
half-year, splits by deal size, first-day pop (d1 close / offer), offer price, exchange; capacity = per-trade
notional min(10% of NAV, PCT of the median $ volume of the 5 days from entry), $/yr by NAV, peak open notional.
Run: python3 ipo_short.py <stage> [--dir ~/ipo]"""
import argparse, datetime as dt, http.client, json, os, random, re, statistics, sys, time, urllib.parse, urllib.request, urllib.error

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0 Safari/537.36", "Accept": "application/json, text/plain, */*",
      "Accept-Language": "en-US,en;q=0.9"}
CAL_URL = "https://api.nasdaq.com/api/ipo/calendar?date={ym}"
BAR_URL = ("https://{host}/v8/finance/chart/{t}?period1={p1}&period2={p2}"
           "&interval=1d&events=splits&includeAdjustedClose=true")
YAHOO_HOSTS = ["query2.finance.yahoo.com", "query1.finance.yahoo.com"]
NQ_HIST = ("https://api.nasdaq.com/api/quote/{t}/historical?assetclass=stocks&fromdate={d1}&todate={d2}"
           "&limit=500")
YAHOO_DEAD = {"n": 0}  # consecutive Yahoo failures; after 3 the run goes straight to Nasdaq
ENTRIES = [("d1open", 0, "o"), ("d1close", 0, "c"), ("d2open", 1, "o"), ("d3close", 2, "c"),
           ("d5close", 4, "c"), ("d10close", 9, "c"),
           # later entries (Jerome 12-15): 1 month, 3 months, just before / after the usual 180-day lock-up
           ("d21close", 20, "c"), ("d63close", 62, "c")]
HOLDS = [5, 10, 21, 42, 63, "6m"]
SIDE = {"long": False}  # report --side long flips every trade to a 1x cash long
EXIT6M = 125  # bar index of the fixed 6-month exit (trading day 126 after listing)
NB = {'n': 260, 'win': 387}  # bars kept per IPO / calendar days fetched (old files: 120 bars, enough for the 6m exit)
YAHOO_SRCS = ('ycffi', 'yahoo', 'ycrumb')
BORROWS = [0, 20, 50, 100]
NAVS = [300e3, 1e6, 3e6, 10e6, 30e6, 100e6]
SPAC = re.compile(r"acqui|merger|blank check|spac\b", re.I)


def get(url, tries=3, timeout=15):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1) * (3 if e.code == 429 else 1))
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def months(a, b):
    y, m = map(int, a.split("-")); y2, m2 = map(int, b.split("-"))
    while (y, m) <= (y2, m2):
        yield f"{y}-{m:02d}"
        m += 1
        if m == 13:
            y, m = y + 1, 1


def money(s):
    try:
        return float(str(s).replace("$", "").replace(",", "").strip() or "nan")
    except ValueError:
        return float("nan")


def priced_rows(js):
    d = (js or {}).get("data") or {}
    p = d.get("priced") or {}
    return p.get("rows") or []


def norm(r):
    try:
        pd = dt.datetime.strptime(r.get("pricedDate", ""), "%m/%d/%Y").date()
    except ValueError:
        return None
    return {"t": (r.get("proposedTickerSymbol") or "").strip().upper(), "name": r.get("companyName") or "",
            "ex": r.get("proposedExchange") or "", "px": money(r.get("proposedSharePrice")),
            "sh": money(r.get("sharesOffered")), "usd": money(r.get("dollarValueOfSharesOffered")),
            "date": pd.isoformat(), "id": r.get("dealID")}


def _nq_num(x):
    try:
        return float(str(x).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def get_raw(url, timeout=15, headers=None, opener=None):
    """One request, no retries: returns text, raises on HTTP errors / timeouts."""
    h = dict(UA); h.update(headers or {})
    op = opener.open if opener else urllib.request.urlopen
    with op(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


YC = {"opener": None, "crumb": None}


def _ycrumb(verbose=False):
    """Yahoo cookie + crumb (what a browser session has); urllib without it gets 429."""
    if YC["crumb"]:
        return YC
    import http.cookiejar
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    for u in ("https://fc.yahoo.com/", "https://finance.yahoo.com/"):
        try:
            get_raw(u, timeout=12, opener=op, headers={"Accept": "text/html"})
        except Exception as e:
            if verbose:
                print("  cookie", u, repr(e)[:80], flush=True)
    crumb = get_raw("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=12, opener=op).strip()
    if not crumb or "<" in crumb or len(crumb) > 40:
        raise RuntimeError("no crumb: " + crumb[:80])
    YC.update(opener=op, crumb=crumb)
    return YC


def _yahoo_parse(js):
    res = ((js or {}).get("chart") or {}).get("result") or []
    if not res:
        return {"bars": [], "err": "no_result"}
    r = res[0]; ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    bars = []
    for i, x in enumerate(ts):
        o, h, l, c, v = (q.get(k, [None] * len(ts))[i] for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c):
            continue
        bars.append([dt.datetime.fromtimestamp(x, dt.timezone.utc).date().isoformat(), o, h, l, c, v or 0])
    return {"bars": bars[:NB['n']], "tz": (r.get("meta") or {}).get("exchangeTimezoneName")}


def ycrumb_bars(t, date, verbose=False):
    y = _ycrumb(verbose)
    d0 = dt.date.fromisoformat(date)
    p1 = int(dt.datetime(d0.year, d0.month, d0.day).timestamp()) - 3 * 86400
    url = BAR_URL.format(host="query1.finance.yahoo.com", t=t.replace(".", "-"), p1=p1, p2=p1 + NB['win'] * 86400)
    url += "&crumb=" + urllib.request.quote(y["crumb"])
    if verbose:
        print("  ycrumb:", url[:140], flush=True)
    for i in range(3):
        try:
            b = _yahoo_parse(json.loads(get_raw(url, timeout=12, opener=y["opener"])))
            b["src"] = "ycrumb"
            return b
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"bars": [], "err": "404", "src": "ycrumb"}
            if i == 2:
                raise
            time.sleep(5 * (i + 1))


CF = {"s": None}


def ycffi_bars(t, date, verbose=False):
    """Yahoo chart through curl_cffi with a Chrome TLS fingerprint (pip install curl_cffi). Yahoo answers 429 to
    Python's own TLS handshake whatever the pace; yfinance moved to curl_cffi for the same reason."""
    if CF["s"] is None:
        from curl_cffi import requests as cr
        CF["s"] = cr.Session(impersonate="chrome")
        try:
            CF["s"].get("https://fc.yahoo.com/", timeout=12)
        except Exception:
            pass
    d0 = dt.date.fromisoformat(date)
    p1 = int(dt.datetime(d0.year, d0.month, d0.day).timestamp()) - 3 * 86400
    url = BAR_URL.format(host="query2.finance.yahoo.com", t=t.replace(".", "-"), p1=p1, p2=p1 + NB['win'] * 86400)
    if verbose:
        print("  ycffi:", url[:140], flush=True)
    try:
        r = CF["s"].get(url, timeout=15)
    except Exception as e:  # curl errors (DNS, timeout, reset) -> OSError so bars waits and retries
        raise OSError(repr(e)[:150])
    if r.status_code in (400, 422):
        # Yahoo answers 400 'Data doesn't exist for startDate...' when the symbol has
        # no bars in the window (ticker reused, renamed or history purged): a fixed
        # per-ticker reply, so save it as no result instead of refetching every run
        try: desc = (r.json().get("chart") or {}).get("error", {}).get("description", "")
        except Exception: desc = r.text[:120]
        if verbose: print("  ycffi", r.status_code, desc)
        return {"bars": [], "err": "%d %s" % (r.status_code, desc[:100]), "src": "ycffi"}
    if r.status_code == 404:
        return {"bars": [], "err": "404", "src": "ycffi"}
    if r.status_code != 200:
        raise urllib.error.HTTPError(url, r.status_code, "ycffi", {}, None)
    b = _yahoo_parse(r.json())
    b["src"] = "ycffi"
    return b


def stooq_bars(t, date, verbose=False):
    d0 = dt.date.fromisoformat(date)
    url = (f"https://stooq.com/q/d/l/?s={t.lower().replace('.', '-')}.us&i=d"
           f"&d1={(d0 - dt.timedelta(days=3)):%Y%m%d}&d2={(d0 + dt.timedelta(days=NB['win'])):%Y%m%d}")
    if verbose:
        print("  stooq:", url, flush=True)
    raw = get_raw(url, timeout=15, headers={"Accept": "text/csv,*/*"})
    if verbose:
        print("  stooq raw:", raw[:200].replace("\n", " | "), flush=True)
    bars = []
    for ln in raw.splitlines()[1:]:
        f = ln.split(",")
        if len(f) < 5:
            continue
        try:
            bars.append([f[0], float(f[1]), float(f[2]), float(f[3]), float(f[4]), float(f[5]) if len(f) > 5 and f[5] else 0])
        except ValueError:
            continue
    return {"bars": bars[:NB['n']], "src": "stooq"} if bars else {"bars": [], "err": "no_result", "src": "stooq"}


def nasdaq_bars(t, date, verbose=False):
    """Fallback daily bars from Nasdaq's quote history (raw prices, not split-adjusted; listed tickers only)."""
    d0 = dt.date.fromisoformat(date)
    url = NQ_HIST.format(t=t.replace(".", "-"), d1=(d0 - dt.timedelta(days=3)).isoformat(),
                         d2=(d0 + dt.timedelta(days=NB['win'])).isoformat())
    if verbose:
        print("  nasdaq:", url, flush=True)
    raw = get_raw(url, timeout=15, headers={"Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"})
    if verbose:
        print("  nasdaq raw:", raw[:300].replace("\n", " "), flush=True)
    try:
        js = json.loads(raw)
    except ValueError:
        js = None
    rows = ((((js or {}).get("data") or {}).get("tradesTable") or {}).get("rows")) or []
    bars = []
    for r in rows:
        try:
            d = dt.datetime.strptime(r["date"], "%m/%d/%Y").date().isoformat()
        except (KeyError, ValueError):
            continue
        o, h, l, c, v = (_nq_num(r.get(k)) for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c):
            continue
        bars.append([d, o, h, l, c, v or 0])
    bars.sort()
    return {"bars": bars[:NB['n']], "src": "nasdaq"} if bars else {"bars": [], "err": "no_result", "src": "nasdaq"}


TIINGO_URL = "https://api.tiingo.com/tiingo/daily/{t}/prices?startDate={d1}&endDate={d2}&format=json"


def tiingo_bars(t, date, verbose=False):
    """Tiingo EOD (free key in env TIINGO_KEY): keeps delisted / acquired tickers that Yahoo purged.
    Unadjusted o/h/l/c/v (IPO windows rarely have splits; the report's reuse guard still applies)."""
    key = os.environ.get("TIINGO_KEY", "").strip()
    if not key:
        raise SystemExit("tiingo needs a free key: export TIINGO_KEY=... (read -rs TIINGO_KEY; export TIINGO_KEY)")
    d0 = dt.date.fromisoformat(date)
    url = TIINGO_URL.format(t=urllib.parse.quote(t.replace(".", "-").lower()),
                            d1=(d0 - dt.timedelta(days=3)).isoformat(), d2=(d0 + dt.timedelta(days=NB['win'])).isoformat())
    if verbose:
        print("  tiingo:", url, flush=True)
    try:
        txt = get_raw(url, timeout=20, headers={"Authorization": "Token " + key, "Content-Type": "application/json"})
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            try: body = e.read().decode()[:120]
            except Exception: body = ""
            return {"bars": [], "err": f"{e.code} {body}", "src": "tiingo"}
        if e.code in (401, 403):
            raise SystemExit(f"tiingo {e.code}: key refused (check TIINGO_KEY)")
        raise
    rows = json.loads(txt or "[]")
    if isinstance(rows, dict):  # error object
        return {"bars": [], "err": str(rows)[:120], "src": "tiingo"}
    bars = [[r["date"][:10], r["open"], r["high"], r["low"], r["close"], r.get("volume") or 0]
            for r in rows if None not in (r.get("open"), r.get("high"), r.get("low"), r.get("close"))]
    return ({"bars": bars[:NB['n']], "src": "tiingo"} if bars
            else {"bars": [], "err": "no_rows", "src": "tiingo"})


def cmd_tprobe(a):
    """Try Tiingo on tickers whose saved bars came back empty (Yahoo 404/400)."""
    d = f"{a.dir}/bars"
    empty = []
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.endswith(".json"):
            try: b = json.load(open(f"{d}/{f}"))
            except Exception: continue
            if not b.get("bars"):
                empty.append(f[:-5].rsplit("_", 1))
    picks = empty[:8] or [["KRTX", "2019-06-28"], ["CHNG", "2019-06-27"]]
    print(f"{len(empty)} empty bar files; trying Tiingo on {len(picks)}", flush=True)
    ok = 0
    for t, date in picks:
        try:
            b = tiingo_bars(t, date, verbose=False)
        except urllib.error.HTTPError as e:
            print(f"  {t} {date}: HTTP {e.code}", flush=True); continue
        n = len(b["bars"])
        if n:
            first = b["bars"][0][0]
            gap = (dt.date.fromisoformat(first) - dt.date.fromisoformat(date)).days
            ok += gap <= 7
            print(f"  {t} {date}: {n} bars, first {first} (day {gap}) open {b['bars'][0][1]} last {b['bars'][-1][0]}"
                  + ("" if gap <= 7 else "  <- starts late: ticker reused?"), flush=True)
        else:
            print(f"  {t} {date}: none ({b.get('err', '')[:80]})", flush=True)
        time.sleep(2)
    print(f"TIINGO {'OK' if ok else 'NO'}: {ok}/{len(picks)} empty tickers recovered from the IPO date", flush=True)


SOURCES = {}  # filled after the source functions exist
SRC = {"name": None}


def fetch_bars(t, date, verbose=False):
    """Daily bars from the source `probe` picked (DIR/bars_src.json) or --src."""
    return SOURCES[SRC["name"]](t, date, verbose)


def yahoo_bars(t, date, verbose=False):
    d0 = dt.date.fromisoformat(date)
    p1 = int(dt.datetime(d0.year, d0.month, d0.day).timestamp()) - 3 * 86400
    p2 = p1 + NB['win'] * 86400
    js, err = None, None
    for host in YAHOO_HOSTS:
        url = BAR_URL.format(host=host, t=t.replace(".", "-"), p1=p1, p2=p2)
        if verbose:
            print("  yahoo:", url, flush=True)
        try:
            js = get(url, tries=1, timeout=12)
            break
        except Exception as e:
            err = e
            if verbose:
                print("  yahoo error:", repr(e)[:120], flush=True)
    if js is None and err is not None:
        raise err
    res = ((js or {}).get("chart") or {}).get("result") or []
    if not res:
        return {"bars": [], "err": "no_result", "src": "yahoo"}
    r = res[0]; ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    bars = []
    for i, x in enumerate(ts):
        o, h, l, c, v = (q.get(k, [None] * len(ts))[i] for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c):
            continue
        bars.append([dt.datetime.fromtimestamp(x, dt.timezone.utc).date().isoformat(), o, h, l, c, v or 0])
    return {"bars": bars[:NB['n']], "tz": (r.get("meta") or {}).get("exchangeTimezoneName"), "src": "yahoo"}


SOURCE_ORDER = ["ycffi", "yahoo", "ycrumb", "stooq", "nasdaq"]
SOURCES.update(tiingo=tiingo_bars, ycffi=ycffi_bars, yahoo=yahoo_bars, ycrumb=ycrumb_bars, stooq=stooq_bars, nasdaq=nasdaq_bars)


def cmd_probe(a):
    print("1. Nasdaq IPO calendar 2024-03 ...", flush=True)
    js = get(CAL_URL.format(ym="2024-03"))
    rows = priced_rows(js)
    print("calendar keys:", list(((js or {}).get("data") or {}).keys()), "priced rows:", len(rows))
    if rows:
        print("raw row:", json.dumps(rows[0])[:600]); print("norm:", norm(rows[0]))
    good = lambda b: len(b["bars"]) > 50 and b["bars"][0][0] == "2024-03-21"
    src = None
    for k, name in enumerate(SOURCE_ORDER, 2):
        print(f"{k}. daily bars RDDT from {name} ...", flush=True)
        try:
            b = SOURCES[name]("RDDT", "2024-03-20", verbose=True)
        except Exception as e:
            b = {"bars": [], "err": repr(e)[:150]}
        print(f"  {name}: {len(b['bars'])} bars {b['bars'][:2]} {b.get('err', '')}", flush=True)
        if good(b) and not src:
            src = name
    if src:
        os.makedirs(a.dir, exist_ok=True)
        save(f"{a.dir}/bars_src.json", {"src": src})
    print("PROBE", ("OK, bars from " + src) if (rows and src) else "FAILED")


def cmd_cal(a):
    os.makedirs(f"{a.dir}/cal", exist_ok=True)
    n = 0
    for ym in months(a.frm, a.to):
        p = f"{a.dir}/cal/{ym}.json"
        if os.path.exists(p) and ym < time.strftime("%Y-%m"):
            continue
        rows = [x for x in (norm(r) for r in priced_rows(get(CAL_URL.format(ym=ym)))) if x]
        save(p, rows); n += 1
        print(ym, len(rows), "priced", flush=True); time.sleep(1.0)
    print("cal done, fetched", n, "months")


def universe(d):
    out, seen = [], set()
    for f in sorted(os.listdir(f"{d}/cal")):
        if not f.endswith(".json"):
            continue
        for r in json.load(open(f"{d}/cal/{f}")):
            k = (r["t"], r["date"])
            if not r["t"] or k in seen:
                continue
            seen.add(k)
            r["spac"] = bool(SPAC.search(r["name"])) or r["t"].endswith("U") and r["px"] == 10
            out.append(r)
    return out


def cmd_bars(a):
    os.makedirs(f"{a.dir}/bars", exist_ok=True)
    pick = a.src or (json.load(open(f"{a.dir}/bars_src.json"))["src"] if os.path.exists(f"{a.dir}/bars_src.json") else None)
    if pick not in SOURCES:
        sys.exit("no working price source picked: run `probe` first (it saves DIR/bars_src.json) or pass --src")
    SRC["name"] = pick
    if pick == "ycffi":
        try:
            import curl_cffi  # noqa: F401
        except ImportError:
            sys.exit("ycffi needs curl_cffi: python3 -m pip install curl_cffi")
    print("bars source:", pick, flush=True)
    U = [r for r in universe(a.dir) if not r["spac"]]
    def _need(r):
        p = f"{a.dir}/bars/{r['t']}_{r['date']}.json"
        if not os.path.exists(p):
            return not (a.refill or a.extend)
        if a.extend:
            try: b = json.load(open(p))
            except Exception: return False
            same = (b.get("src") == pick) or (b.get("src") in YAHOO_SRCS and pick in YAHOO_SRCS)
            return same and len(b.get("bars") or []) >= b.get("nb", 120) and b.get("nb", 120) < NB["n"]
        if not a.refill:
            return False
        try: b = json.load(open(p))
        except Exception: return True
        return not b.get("bars") and b.get("src") != pick  # empty and not already tried on this source
    todo = [r for r in U if _need(r)]
    if a.extend:
        print(f"extend: refetch files capped below {NB['n']} bars from source {pick}", flush=True)
    if a.refill:
        print("refill: only saved files with no bars, not yet tried on", pick, flush=True)
    print(f"universe {len(U)} non-SPAC, to fetch {len(todo)}", flush=True)
    sleep = a.sleep if a.sleep != 0.7 else (5.0 if pick in ("yahoo", "ycrumb", "ycffi") else 75.0 if pick == "tiingo" else 0.7)
    print(f"pace: {sleep:.1f} s between tickers, 429 -> wait {a.cool:.0f} s (doubling, max {a.cool_max:.0f} s), "
          f"start wait {a.start_wait:.0f} s", flush=True)
    if a.start_wait > 0:
        time.sleep(a.start_wait)
    cool, n_ok, i, net_wait = a.cool, 0, 0, 60.0
    while i < len(todo):
        r = todo[i]
        try:
            b = fetch_bars(r["t"], r["date"])
        except urllib.error.HTTPError as e:
            if e.code == 429:
                print(time.strftime("%H:%M:%S"), f"429 on {r['t']} after {n_ok} ok: waiting {cool:.0f} s, "
                      "then the same ticker again", flush=True)
                time.sleep(cool); cool = min(cool * 2, a.cool_max); n_ok = 0
                continue
            print("ERR", r["t"], repr(e)[:120], flush=True); time.sleep(sleep); i += 1; continue
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            # network down / DNS / timeout / reset: nothing saved, wait and retry the same ticker
            print(time.strftime("%H:%M:%S"), f"network error on {r['t']} ({repr(e)[:80]}): waiting {net_wait:.0f} s, "
                  "then the same ticker again", flush=True)
            time.sleep(net_wait); net_wait = min(net_wait * 2, 600)
            continue
        except Exception as e:
            print("ERR", r["t"], repr(e)[:120], flush=True); time.sleep(sleep); i += 1; continue
        if a.extend:
            prev = json.load(open(f"{a.dir}/bars/{r['t']}_{r['date']}.json"))
            if len(b["bars"]) < len(prev["bars"]):
                print(time.strftime("%H:%M:%S"), f"{r['t']} extend gave {len(b['bars'])} < {len(prev['bars'])} bars: kept old", flush=True)
                i += 1; time.sleep(sleep); continue
        b["nb"] = NB["n"]
        if a.refill and not b["bars"]:
            prev = json.load(open(f"{a.dir}/bars/{r['t']}_{r['date']}.json"))
            b["err"] = f"{prev.get('src', '?')}: {prev.get('err', '')[:60]} | {pick}: {b.get('err', '')[:60]}"
        save(f"{a.dir}/bars/{r['t']}_{r['date']}.json", b)
        n_ok += 1; cool = a.cool if n_ok >= 20 else cool; net_wait = 60.0
        if not b["bars"]:
            print(time.strftime("%H:%M:%S"), f"{i + 1}/{len(todo)} {r['t']} no bars ({b.get('err', '')[:90]}), saved", flush=True)
        elif i % 25 == 0 or n_ok == 1:
            print(time.strftime("%H:%M:%S"), f"{i + 1}/{len(todo)} {r['t']} {r['date']} bars={len(b['bars'])}",
                  flush=True)
        i += 1
        time.sleep(sleep)
    print("bars done")


def half(d):
    return f"{d[:4]}H{1 if int(d[5:7]) <= 6 else 2}"


def stats(xs):
    if not xs:
        return None
    s = sorted(xs)
    return {"n": len(xs), "mean": statistics.mean(xs), "med": statistics.median(xs),
            "win": sum(x > 0 for x in xs) / len(xs), "worst": s[0]}


def boot(trs, key, it=2000, seed=1):
    by = {}
    for t in trs:
        by.setdefault(t["date"][:7], []).append(t[key])
    ks = list(by); rnd = random.Random(seed); ms = []
    for _ in range(it):
        xs = [x for k in (rnd.choice(ks) for _ in ks) for x in by[k]]
        ms.append(statistics.mean(xs))
    ms.sort()
    return ms[int(0.05 * it)], ms[int(0.95 * it)]


def trade(r, bars, ent, H, cost, borrow):
    _, i, fld = ent
    if len(bars) <= i:
        return None
    e = bars[i][1] if fld == "o" else bars[i][4]
    if H == "6m":
        j = EXIT6M; ended = False
        if j >= len(bars) and len(bars) >= r.get("nb", 120):
            j = len(bars) - 1  # capped file (old 120-bar fetch): exit at its last bar, ~day 120
        if j <= i:
            return None
    else:
        j = i + H; ended = False
    if j >= len(bars):
        if len(bars) >= r.get("nb", 120):
            return None  # file stops at the fetch cap, not a delisting: hold not covered
        last = dt.date.fromisoformat(bars[-1][0])
        if (dt.date.today() - last).days < 10:
            return None  # still trading, hold not finished
        j = len(bars) - 1; ended = True
    path = bars[i:j + 1] if fld == "o" else bars[i + 1:j + 1]
    hi = max([b[2] for b in path] or [e])
    x = bars[j][4]
    days = (dt.date.fromisoformat(bars[j][0]) - dt.date.fromisoformat(bars[i][0])).days
    adv = statistics.median([b[4] * b[5] for b in bars[i:i + 5]])
    if SIDE["long"]:  # 1x cash long: no liquidation, no borrow, loss floor -100%
        g = (x - e) / e
        return {"g": g, "net": max(-1.0, g - cost / 100), "ended": ended, "liq": False, "adv": adv, "days": days}
    g = -1.0 if hi >= 2 * e else (e - x) / e
    net = max(-1.0, g - cost / 100 - borrow / 100 * days / 365)
    return {"g": g, "net": net, "ended": ended, "liq": hi >= 2 * e, "adv": adv, "days": days}


def line(lbl, s, rng=None):
    if not s:
        return f"  {lbl:<22} n 0"
    r = f" 90% [{rng[0]*100:+.1f},{rng[1]*100:+.1f}]" if rng else ""
    return (f"  {lbl:<22} n {s['n']:>4}  mean {s['mean']*100:+6.1f}%  med {s['med']*100:+6.1f}%  "
            f"win {s['win']*100:4.0f}%  worst {s['worst']*100:+6.0f}%{r}")


def bucket(v, edges, names):
    for e, n in zip(edges, names):
        if v < e:
            return n
    return names[-1]


def cmd_report(a):
    U = [r for r in universe(a.dir) if not r["spac"]]
    data, mism, nob = [], 0, 0
    for r in U:
        p = f"{a.dir}/bars/{r['t']}_{r['date']}.json"
        if not os.path.exists(p):
            continue
        js = json.load(open(p)); bars = js["bars"]
        if not bars:
            nob += 1; continue
        r["nb"] = js.get("nb", 120)
        if not (0 <= (dt.date.fromisoformat(bars[0][0]) - dt.date.fromisoformat(r["date"])).days <= 7):
            mism += 1; continue
        r["bars"] = bars
        r["pop"] = bars[0][4] / r["px"] - 1 if r["px"] == r["px"] and r["px"] > 0 else float("nan")
        data.append(r)
    out = []
    P = out.append
    P(f"IPO {'LONG' if SIDE['long'] else 'short'} backtest  {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}")
    P(f"universe non-SPAC {len(U)}; with bars {len(data)}; no bars {nob}; ticker mismatch {mism}; "
      f"cost {a.cost}% round trip; " + ("LONG 1x cash, no borrow, no liquidation" if SIDE["long"]
                                          else "SHORT 1x, +100% = liquidated"))
    sel = [r for r in data if (r["usd"] != r["usd"] or r["usd"] >= a.min_usd * 1e6) and
           (r["px"] != r["px"] or r["px"] >= a.min_px)]
    P(f"filter: deal >= ${a.min_usd:.0f}M (or unknown), offer >= ${a.min_px}: {len(sel)} IPOs, "
      f"{sel[0]['date'] if sel else '-'} .. {sel[-1]['date'] if sel else '-'}")
    P("\n== GRID (borrow 0%): entry x hold")
    grid = {}
    for ent in ENTRIES:
        for H in HOLDS:
            trs = []
            for r in sel:
                t = trade(r, r["bars"], ent, H, a.cost, 0)
                if t:
                    t.update(date=r["date"], r=r); trs.append(t)
            grid[(ent[0], H)] = trs
            s = stats([t["net"] for t in trs])
            P(line(f"{ent[0]} H{H}", s, boot(trs, "net") if s else None) +
              (f"  liq {sum(t['liq'] for t in trs)} ended {sum(t['ended'] for t in trs)}" if s else ""))
    P("\n== BORROW (annual %) on realistic entries" + (": n/a for longs" if SIDE["long"] else ""))
    for e in (() if SIDE["long"] else ("d2open", "d3close", "d5close", "d21close", "d63close")):
        for H in (5, 21, 63, "6m"):
            for b in BORROWS:
                xs = [t["g"] if t["liq"] else t["net"] - b / 100 * t["days"] / 365 for t in grid[(e, H)]]
                xs = [max(-1.0, x) for x in xs]
                P(line(f"{e} H{H} b{b}%", stats(xs)))
    focus = [(e, H) for e in ("d1close", "d3close", "d21close", "d63close") for H in (5, 21, "6m")]
    for e, H in focus:
        trs = grid[(e, H)]
        P(f"\n== {e} H{H}: by half-year")
        hs = {}
        for t in trs:
            hs.setdefault(half(t["date"]), []).append(t["net"])
        for h in sorted(hs):
            P(line(h, stats(hs[h])))
        for name, fn in (("deal size", lambda r: bucket(r["usd"] / 1e6 if r["usd"] == r["usd"] else -1,
                                                          [0, 100, 300, 1000], ["unknown", "<$100M", "$100-300M",
                                                                                "$300M-1B", "$1B+"])),
                         ("day-1 pop", lambda r: bucket(r["pop"] if r["pop"] == r["pop"] else -9,
                                                        [-8, 0, 0.2, 0.5], ["unknown", "<0", "0-20%", "20-50%",
                                                                            "50%+"])),
                         ("offer price", lambda r: bucket(r["px"] if r["px"] == r["px"] else -1,
                                                          [0, 5, 10, 20], ["unknown", "<$5", "$5-10", "$10-20",
                                                                           "$20+"])),
                         ("exchange", lambda r: "NYSE" if "NYSE" in r["ex"].upper() else
                          ("Nasdaq" if "NASDAQ" in r["ex"].upper() else r["ex"] or "?"))):
            P(f"  -- by {name}")
            g = {}
            for t in trs:
                g.setdefault(fn(t["r"]), []).append(t["net"])
            for k in sorted(g):
                P(line(str(k), stats(g[k])))
        ys = (dt.date.fromisoformat(trs[-1]["date"]) - dt.date.fromisoformat(trs[0]["date"])).days / 365 if trs else 1
        P(f"  -- capacity ({len(trs)/ys:.0f} trades/yr; notional = min(10% NAV, {a.adv_pct}% of 5-day median $ vol))")
        for nav in NAVS:
            pnl, opens = 0.0, []
            for t in trs:
                n = min(0.1 * nav, a.adv_pct / 100 * t["adv"])
                pnl += n * t["net"]
                opens.append((t["date"], t["days"], n))
            evs = []
            for d, days, n in opens:
                d0 = dt.date.fromisoformat(d)
                evs += [(d0, n), (d0 + dt.timedelta(days=days), -n)]
            cur = pk = 0.0
            for _, n in sorted(evs, key=lambda z: (z[0], z[1])):
                cur += n; pk = max(pk, cur)
            P(f"    NAV ${nav/1e6:>6.1f}M  ${pnl/ys/1e3:>8.0f}k/yr  = {pnl/ys/nav*100:+6.1f}%/yr (simple)  "
              f"peak open notional {pk/nav*100:.0f}% of NAV")
    if SIDE["long"]:
        P("  (long report: no borrow)")
    else:
        import ipo_borrow
        ipo_borrow.report_extra(a, sel, grid, P, line, stats, boot, trade)
    txt = "\n".join(out)
    print(txt)
    tmp = a.out + ".tmp"
    open(tmp, "w").write(txt + "\n"); os.replace(tmp, a.out)


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def cmd_perps(a):
    """Which IPO tickers have a crypto-venue perp, and how many days after the IPO it launched (read-only, public).
    Bybit linear instruments (launchTime), Gate USDT contracts (launch_time), Hyperliquid HIP-3 dexes (listed now,
    no launch time). Matches are by ticker only (same ticker, other asset possible: check the name)."""
    U = [r for r in universe(a.dir) if not r["spac"] and r["date"] >= a.perp_since]
    tick = {r["t"]: r for r in U}
    found = []
    cur, by = "", {}
    while True:
        js = get("https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000" +
                 (f"&cursor={cur}" if cur else ""))
        res = (js or {}).get("result") or {}
        for x in res.get("list") or []:
            by[x["symbol"]] = x
        cur = res.get("nextPageCursor") or ""
        if not cur:
            break
    print("bybit linear instruments:", len(by))
    for t, r in tick.items():
        x = by.get(t + "USDT")
        if x:
            lt = int(x.get("launchTime") or 0) / 1000
            found.append(("bybit", t, r, dt.datetime.fromtimestamp(lt, dt.timezone.utc).date().isoformat() if lt else "?"))
    gs = get("https://api.gateio.ws/api/v4/futures/usdt/contracts") or []
    print("gate usdt contracts:", len(gs))
    gm = {g["name"]: g for g in gs}
    for t, r in tick.items():
        g = gm.get(t + "_USDT") or gm.get(t + "X_USDT")
        if g:
            lt = g.get("launch_time") or g.get("create_time") or 0
            found.append(("gate", t, r, dt.datetime.fromtimestamp(int(lt), dt.timezone.utc).date().isoformat() if lt else "?"))
    try:
        dexes = [d["name"] for d in post("https://api.hyperliquid.xyz/info", {"type": "perpDexs"}) if d]
        names = set()
        for d in dexes:
            for u in (post("https://api.hyperliquid.xyz/info", {"type": "meta", "dex": d}) or {}).get("universe", []):
                names.add(u["name"].split(":")[-1].upper())
        print("hyperliquid HIP-3 dexes:", len(dexes), "markets:", len(names))
        for t, r in tick.items():
            if t in names:
                found.append(("hl", t, r, "listed now"))
    except Exception as e:
        print("hyperliquid read failed:", repr(e)[:120])
    print(f"\nIPOs since {a.perp_since}: {len(U)}; with a perp on any venue (ticker match): {len({f[1] for f in found})}")
    for v, t, r, lt in sorted(found, key=lambda z: z[2]["date"]):
        lag = (dt.date.fromisoformat(lt) - dt.date.fromisoformat(r["date"])).days if lt[:2] == "20" else None
        print(f"  {v:<6} {t:<6} IPO {r['date']}  perp {lt}  lag {lag if lag is not None else '-':>5} d  "
              f"deal ${r['usd']/1e6 if r['usd'] == r['usd'] else 0:,.0f}M  {r['name'][:40]}")


def borrow_stage(name):
    def run(a):
        import ipo_borrow
        os.makedirs(a.dir, exist_ok=True)
        if name == "sources-probe":
            U = []  # the probe uses its own fixed sample tickers
        elif not os.path.isdir(f"{a.dir}/cal"):
            sys.exit(f"no IPO calendar in {a.dir}/cal: run `probe`, `cal` and `bars` first")
        else:
            U = [r for r in universe(a.dir) if not r["spac"]]
        getattr(ipo_borrow, "cmd_" + name.replace("-", "_"))(a, U)
    return run


BORROW_STAGES = ["sources-probe", "iborrow", "shvol", "si-probe", "si", "ftd", "threshold"]


def main():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["probe", "cal", "bars", "report", "perps", "tprobe"] + BORROW_STAGES)
    ap.add_argument("--dir", default=os.path.expanduser("~/ipo"))
    ap.add_argument("--from", dest="frm", default="2019-01")
    ap.add_argument("--to", default=time.strftime("%Y-%m"))
    ap.add_argument("--sleep", type=float, default=0.7)
    ap.add_argument("--cost", type=float, default=0.3)
    ap.add_argument("--min-usd", type=float, default=0, help="min deal size $M")
    ap.add_argument("--min-px", type=float, default=0, help="min offer price $")
    ap.add_argument("--adv-pct", type=float, default=2.0)
    ap.add_argument("--out", default=None)
    ap.add_argument("--side", choices=["short", "long"], default="short",
                    help="report only: long = same grid as 1x cash longs (cost, no borrow), default file report_long.txt")
    ap.add_argument("--perp-since", default="2024-01-01")
    ap.add_argument("--cool", type=float, default=600, help="bars: seconds to wait after a 429 (doubles)")
    ap.add_argument("--cool-max", type=float, default=3600, help="bars: longest 429 wait")
    ap.add_argument("--start-wait", type=float, default=0, help="bars: seconds to wait before the first request")
    ap.add_argument("--src", default=None, help="bars source: ycffi | yahoo | ycrumb | stooq | nasdaq | tiingo (default: probe's pick)")
    ap.add_argument("--extend", action="store_true", help="bars: refetch files cut at an older bar cap (120) to --nbars, same source family only")
    ap.add_argument("--nbars", type=int, default=260, help="bars kept per IPO (120 is enough for the 6-month exit)")
    ap.add_argument("--refill", action="store_true", help="bars: refetch only saved files with no bars (e.g. --src tiingo for tickers Yahoo purged)")
    ap.add_argument("--probe-ticker", default="RDDT")
    ap.add_argument("--probe-date", default="2024-03-20")
    ap.add_argument("--rps", type=float, default=1.0, help="requests per second for iborrow")
    a = ap.parse_args()
    NB["n"] = a.nbars; NB["win"] = int(a.nbars * 1.45) + 10
    os.makedirs(a.dir, exist_ok=True)
    SIDE["long"] = a.side == "long"
    a.out = a.out or f"{a.dir}/report{'_long' if SIDE['long'] else ''}.txt"
    fns = {"probe": cmd_probe, "cal": cmd_cal, "bars": cmd_bars, "report": cmd_report, "perps": cmd_perps, "tprobe": cmd_tprobe}
    fns.update({n: borrow_stage(n) for n in BORROW_STAGES})
    fns[a.stage](a)


if __name__ == "__main__":
    main()
