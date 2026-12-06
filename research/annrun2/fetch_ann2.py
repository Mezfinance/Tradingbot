"""Step 1 of the SECOND announcement -> listing run-up study (smaller venues; MZFq, research only, no orders).

Same thesis as research/annrun/ (buy on a pre-existing venue at the listing notice, sell at listing open), run
separately for Bitget, KuCoin, Gate, MEXC, Kraken, Robinhood and Hyperliquid so it never touches the main study:
own folder, own output dir (default /tmp/ann2), own Fly machine. It imports helpers from research/annrun/fetch_ann.py
(get, iso, syms_of) without changing them: copy both files into the same folder on the machine.

  python fetch_ann2.py --probe                              # one page per source + raw shapes, X handle check
  python fetch_ann2.py --since 2024-10-01 --out /tmp/ann2   # full fetch -> <out>/ann_<venue>.json

Sources (each fails soft; a failed source prints FAILED and the rest still run):
  bitget      api.bitget.com /api/v2/public/annoucements (sic) annType=coin_listings: cursor walk (annId) with no
              time window, then 30-day windows; kind from annSubType (spot / futures / copy_trading / ...).
  kucoin      api.kucoin.com /api/v3/announcements annType=new-listings, 30-day windows, currentPage paging;
              annDesc 'Trading: 09:00 on December 3, 2026 (UTC)' -> raw_times.
  gate        gate.com / gate.io newlisting pages (no REST history; the page's embedded JSON). Probe 1: 403.
  mexc        www.mexc.com/announcements/new-listings?page=N (no public API: the page's embedded JSON).
  kraken      blog.kraken.com: WordPress REST via ?rest_route= (the /wp-json path 404s), else the category RSS feed
              (?paged=N), else the listing pages' <article> cards. 'Trading for X starts <date>' posts are real
              pre-announcements, 'X is available for trading' posts come at listing.
  robinhood   X timeline (default @RobinhoodCrypto; @RobinhoodApp is mostly marketing). Mostly posts at go-live.
  hyperliquid X timeline (default @HyperliquidX); listings usually go live with the post.
X needs X_BEARER_TOKEN in env (the supermeme secret). Pay-per-use X bills per post read: --x-max-posts caps each
account (default 3200, the timeline limit). --x-accounts venue:handle,... overrides; e.g. add gate:<handle> or
mexc:<handle> only if their web pages fail. The probe resolves a list of candidate handles first (one cheap call).
Each row: {venue, id, title, ts (publish, s), syms, kind (spot|perp|other), raw_times, ...}.
"""
import argparse, json, os, re, sys, time, urllib.request, urllib.parse, datetime as dt
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "annrun")]
from fetch_ann import get, iso, syms_of, UA  # noqa: E402

DAY = 86400
X_CANDIDATES = ["bitget", "Bitget_Listing", "BitgetListing", "GateListing", "Gate_Listing", "MEXC_Listing",
                "MEXCListing", "MEXC_NewListing", "KrakenListings", "KuCoinListings"]
X_DEFAULT = "robinhood:RobinhoodCrypto,hyperliquid:HyperliquidX"
UTC_ANY = re.compile(r"(20\d\d-\d\d-\d\d[ T]\d\d:\d\d)(?::\d\d)?\s*\(?UTC\)?")


def kind2(venue, title):
    t = title.lower()
    if any(w in t for w in ("delist", "removal", "will remove", "cease", "suspend", "maintenance", "rename",
                            "migration", "swap of", "token swap", "rebrand", "tokenized", "stock", "copy trade")):
        return "other"
    if any(w in t for w in ("perpetual", "futures", "usdt-m", "usdⓢ-m", "contract", " perp", "perps",
                            "pre-market", "premarket", "leverage")):
        return "perp"
    if any(w in t for w in ("margin", " earn", "staking", "launchpool", "launchpad", "kickstarter", "airdrop",
                            "convert", "copy trading", "trading bot", "candy", "poolx", "savings", "loans", "competition",
                            "giveaway", "new pairs", "adds the")):
        return "other"
    if venue in ("robinhood", "hyperliquid", "kraken"):
        if any(w in t for w in ("now available", "now live", "available for trading", "available to trade",
                                "trading starts", "trading for", "is live", "are live", "now on robinhood",
                                "listing", "listed", "#cryptolisting", "spot")):
            return "spot" if venue != "hyperliquid" or "spot" in t else "perp"
        return "other"
    if any(w in t for w in ("will list", "listing", "lists", "listed", "spot", "world premiere", "launches", "will launch",
                            "available for trading", "trading starts", "gets listed", "now live")):
        return "spot"
    return "other"


def kind_bitget(sub, title):
    """Bitget tags every coin_listings notice with annSubType (spot, futures, copy_trading, margin, ...)."""
    s = (sub or "").lower()
    if not s:
        return kind2("bitget", title)
    if s in ("spot", "spot_listing", "new_listing", "innovation"):
        return kind2("bitget", title) if kind2("bitget", title) == "other" else "spot"
    if any(w in s for w in ("future", "contract", "perp", "swap", "usdt_m", "coin_m")):
        return "perp"
    return "other"


MONTH_TIME = re.compile(r"(\d{1,2}:\d{2})\s*(?:\(UTC\)\s*)?on\s+([A-Z][a-z]+\s+\d{1,2},\s*20\d\d)\s*\(?UTC")


def times_in(text):
    """'2026-12-03 09:00 (UTC)' and KuCoin's '09:00 on December 3, 2026 (UTC)' -> ['YYYY-MM-DD HH:MM', ...]."""
    out = [x.replace("T", " ") for x in UTC_ANY.findall(text or "")]
    for hm, day in MONTH_TIME.findall(text or ""):
        try:
            out.append(dt.datetime.strptime(f"{' '.join(day.replace(',', ', ').split())} {hm}",
                                            "%B %d, %Y %H:%M").strftime("%Y-%m-%d %H:%M"))
        except ValueError:
            pass
    return out


def _windows(since, step=30 * DAY):
    e = time.time()
    while e > since:
        s = max(since, e - step)
        yield s, e
        e = s


# ---------------------------------------------------------------- API sources
def bitget(since, probe):
    """Cursor walk with no time window first (probe 1: a 30-day window back in 2024 returned nothing), then the
    30-day windows, deduped by annId. Probe prints how far back the cursor walk reaches and the subtypes."""
    U = "https://api.bitget.com/api/v2/public/annoucements"
    out, seen = [], set()

    def take(lst):
        new = [a for a in lst if a.get("annId") not in seen]
        for a in new:
            seen.add(a.get("annId"))
            out.append({"venue": "bitget", "id": a.get("annId"), "title": a.get("annTitle") or "",
                        "ts": int(a["cTime"]) / 1000, "sub": a.get("annSubType"), "url": a.get("annUrl"),
                        "desc": (a.get("annDesc") or "")[:300], "raw_times": times_in(a.get("annDesc"))})
        return new

    cursor = None
    for page in range(1, 40 if probe else 3000):
        p = {"annType": "coin_listings", "language": "en_US", "limit": 10}
        if cursor:
            p["cursor"] = cursor
        d = get(U, p)
        lst = d.get("data") or []
        if probe and page == 1:
            print("  code", d.get("code"), "msg", d.get("msg"), "items", len(lst))
            print("  first raw item:", json.dumps(lst[0])[:500] if lst else json.dumps(d)[:300])
        new = take(lst)
        if not new or len(lst) < 10 or min(int(a["cTime"]) / 1000 for a in lst) < since:
            break
        cursor = lst[-1].get("annId")
        if page % 50 == 0:
            print(f"  bitget cursor page {page}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
        time.sleep(0.25)
    if out:
        print(f"  bitget cursor walk: {len(out)} rows after {page} pages, oldest {iso(min(r['ts'] for r in out))}"
              f"{' (probe stops at 39 pages)' if probe else ''}", flush=True)
    if probe:
        print("  subtypes:", dict(Counter(r["sub"] for r in out)))
        for r in [r for r in out if r["sub"] != "copy_trading"][:25]:
            print(f"    {iso(r['ts'])} [{r['sub']}] {r['title'][:90]}")
        return out
    for s, e in _windows(since):
        cursor = None
        for _ in range(500):
            p = {"annType": "coin_listings", "language": "en_US", "limit": 10,
                 "startTime": int(s * 1000), "endTime": int(e * 1000)}
            if cursor:
                p["cursor"] = cursor
            lst = get(U, p).get("data") or []
            if not take(lst) or len(lst) < 10:
                break
            cursor = lst[-1].get("annId")
            time.sleep(0.25)
    print(f"  bitget total {len(out)} rows, oldest {iso(min(r['ts'] for r in out)) if out else None}", flush=True)
    return [r for r in out if r["ts"] >= since]


def kucoin(since, probe):
    U = "https://api.kucoin.com/api/v3/announcements"
    out, seen = [], set()
    for s, e in _windows(since):
        for page in range(1, 200):
            d = get(U, {"annType": "new-listings", "lang": "en_US", "pageSize": 50, "currentPage": page,
                        "startTime": int(s * 1000), "endTime": int(e * 1000)})
            data = d.get("data") or {}
            lst = data.get("items") or []
            if probe:
                print("  code", d.get("code"), "totalNum", data.get("totalNum"), "totalPage", data.get("totalPage"))
                print("  first raw item:", json.dumps(lst[0])[:700] if lst else json.dumps(d)[:400])
            for a in lst:
                if a.get("annId") in seen:
                    continue
                seen.add(a.get("annId"))
                out.append({"venue": "kucoin", "id": a.get("annId"), "title": a.get("annTitle") or "",
                            "ts": int(a["cTime"]) / 1000, "url": a.get("annUrl"), "desc": (a.get("annDesc") or "")[:300],
                            "raw_times": times_in(a.get("annDesc"))})
            if probe or page >= int(data.get("totalPage") or 1) or not lst:
                break
            time.sleep(0.3)
        if out:
            print(f"  kucoin window to {iso(e)[:10]}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
        if probe:
            old = since + 5 * DAY
            d = get(U, {"annType": "new-listings", "lang": "en_US", "pageSize": 10, "currentPage": 1,
                        "startTime": int(old * 1000), "endTime": int((old + 30 * DAY) * 1000)})
            print(f"  old window {iso(old)[:10]}: totalNum {(d.get('data') or {}).get('totalNum')}")
            break
    return [r for r in out if r["ts"] >= since or probe]


# ---------------------------------------------------------------- web pages with embedded JSON (Gate, MEXC)
TITLE_KEYS = ("title", "annTitle", "name", "subject")
TIME_KEYS = ("release_timestamp", "releaseTime", "release_time", "publishTime", "publish_time", "published_at",
             "publishedAt", "publishDate", "showTime", "createTime", "created_at", "createdAt", "cTime", "ctime",
             "time", "date", "updated_at")


HTML_H = {"User-Agent": UA["User-Agent"], "Accept-Language": "en-US,en;q=0.9",
          "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


def get_html(url, tries=3):
    last = None
    for a in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HTML_H), timeout=25) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (403, 404, 410, 451):
                break
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        time.sleep(1.5 * (a + 1))
    raise RuntimeError(f"{url[:110]} -> {last}")


def _blobs(html):
    out = []
    for m in re.finditer(r'<script[^>]*id="(__NEXT_DATA__|__NUXT_DATA__)"[^>]*>(.*?)</script>', html, re.S):
        try:
            out.append((m.group(1), json.loads(m.group(2))))
        except ValueError:
            pass
    for m in re.finditer(r"window\.(__INITIAL_STATE__|__NUXT__|__PRELOADED_STATE__)\s*=\s*(\{.*?\});?\s*</script>", html, re.S):
        try:
            out.append((m.group(1), json.loads(m.group(2))))
        except ValueError:
            pass
    # Next.js app router: self.__next_f.push([1,"..."]) string chunks; join + unescape, then decode every
    # JSON array that starts with an object (nesting-safe raw_decode)
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    if chunks:
        try:
            txt = json.loads('"' + "".join(chunks) + '"')
        except ValueError:
            txt = None
        if txt:
            dec, arrs, i = json.JSONDecoder(), [], 0
            while True:
                i = txt.find('[{"', i)
                if i < 0:
                    break
                try:
                    v, j = dec.raw_decode(txt, i)
                    arrs.append(v)
                    i = j
                except ValueError:
                    i += 3
            out.append(("__next_f", arrs))
    return out


def _lists(obj, path="$", found=None):
    found = [] if found is None else found
    if isinstance(obj, dict):
        for k, v in obj.items():
            _lists(v, f"{path}.{k}", found)
    elif isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if len(dicts) >= 3 and any(any(k in x for k in TITLE_KEYS) for x in dicts[:3]):
            found.append((path, dicts))
        for i, v in enumerate(obj[:300]):
            _lists(v, f"{path}[{i}]", found)
    return found


def _ts(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 1e9:
        return v / 1000 if v > 1e11 else float(v)
    if isinstance(v, str):
        if v.isdigit():
            return _ts(int(v))
        try:
            d = dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp()   # naive = UTC; probe shows key
    return None


def _time_key(a):
    return next((k for k in TIME_KEYS if a.get(k) is not None and _ts(a.get(k))), None) or \
        next((k for k, v in a.items() if re.search(r"(time|date|_at|At)$", k) and _ts(v)), None)


def _candidates(html):
    """Every list of titled dicts in the page's embedded JSON, best first: those with a time key, then size."""
    c = []
    for name, blob in _blobs(html):
        for path, lst in _lists(blob, name):
            tk = _time_key(lst[0])
            c.append((bool(tk), len(lst), path, lst, tk))
    c.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return c


API_PATH = re.compile(r'["\'(]((?:https?://[a-z0-9.\-]+)?/[A-Za-z0-9_\-./]*(?:announce|article|notice|section|cms)'
                      r'[A-Za-z0-9_\-./{}]*)')


def _rows_from_html(venue, html):
    c = _candidates(html)
    best = c[0][3] if c and c[0][0] else []
    rows = []
    for a in best:
        title = next((a[k] for k in TITLE_KEYS if isinstance(a.get(k), str)), None)
        tk = _time_key(a)
        if not title or not tk:
            continue
        rows.append({"venue": venue, "id": a.get("id") or a.get("articleId") or a.get("url") or title,
                     "title": title, "ts": _ts(a[tk]), "time_key": tk,
                     "url": a.get("url") or a.get("link") or a.get("path") or a.get("urlLink")})
    return rows, best


def discover(url):
    """Probe helper: fetch a page and print what it holds (status, embedded lists with their keys, API paths)."""
    try:
        html = get_html(url, tries=1)
    except Exception as e:  # noqa: BLE001
        print(f"  {url} -> {e}")
        return None
    c = _candidates(html)
    print(f"  {url} -> {len(html)} bytes, blobs {[n for n, _ in _blobs(html)]}, titled lists {len(c)}")
    for has_t, n, path, lst, tk in c[:5]:
        print(f"    list {n:3} time_key {tk} keys {list(lst[0])[:14]}")
        print(f"      first: {json.dumps(lst[0], ensure_ascii=False)[:300]}")
    paths = []
    for m in API_PATH.findall(html):
        if m not in paths and not m.endswith((".js", ".css", ".png", ".svg", ".webp")):
            paths.append(m)
    print(f"    paths: {paths[:15]}")
    if html.lstrip()[:1] in "[{":
        print("    json:", html.strip()[:300])
    if "<item>" in html or "<entry>" in html:
        print(f"    feed items {html.count('<item>') + html.count('<entry>')}, first:",
              repr(html[html.find('<item>'):html.find('<item>') + 400]))
    if not c:
        i = html.find('"title"')
        print("    html around first \"title\":", repr(html[max(0, i - 150):i + 300]) if i >= 0 else repr(html[:300]))
    return html


def web_list(venue, url_tmpl, since, probe, max_pages=1500):
    out, seen = [], set()
    for p in range(1, max_pages):
        url = url_tmpl.format(page=p)
        if probe:
            html = discover(url)
            if html is None:
                raise RuntimeError("page not reachable")
            rows, _ = _rows_from_html(venue, html)
            print(f"  parsed rows {len(rows)}" + (f", first {rows[0]}" if rows else ""))
            return rows
        html = get_html(url)
        rows, _ = _rows_from_html(venue, html)
        new = [r for r in rows if r["id"] not in seen]
        for r in new:
            seen.add(r["id"])
            out.append(r)
        if out:
            print(f"  {venue} page {p}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
        if not new or min(r["ts"] for r in new) < since:
            break
        time.sleep(0.8)
    return [r for r in out if r["ts"] >= since or probe]


GATE_URLS = ["https://www.gate.com/announcements/newlisting?page={page}",
             "https://www.gate.io/announcements/newlisting?page={page}",
             "https://www.gate.com/en/announcements/newlisting?page={page}",
             "https://www.gate.com/announcements/newlisting/{page}"]


def _first_working(venue, urls, since, probe):
    errs = []
    for u in urls:
        try:
            rows = web_list(venue, u, since, probe)
        except Exception as e:  # noqa: BLE001
            errs.append(str(e)[:120])
            continue
        if rows:
            return rows
        errs.append(f"{u[:70]}: no rows")
    if probe:
        return []
    raise RuntimeError("; ".join(errs))


def gate(since, probe):
    return _first_working("gate", GATE_URLS, since, probe)


def mexc(since, probe):
    return _first_working("mexc", ["https://www.mexc.com/announcements/new-listings?page={page}",
                                   "https://www.mexc.com/en-GB/announcements/new-listings?page={page}"], since, probe)


# ---------------------------------------------------------------- Kraken blog (REST, RSS feed, or HTML)
def _clean(t):
    t = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", t or "", flags=re.S)
    t = re.sub(r"<[^>]+>", "", t)
    for k, v in (("&#8211;", "-"), ("&#8217;", "'"), ("&amp;", "&"), ("&#038;", "&"), ("&quot;", '"'), ("&#8220;", '"'),
                 ("&#8221;", '"'), ("&nbsp;", " ")):
        t = t.replace(k, v)
    return " ".join(t.split())


def parse_feed(xml, venue):
    import email.utils
    out = []
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
        title = _clean((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
        pub = (re.search(r"<pubDate>(.*?)</pubDate>", it, re.S) or [None, ""])[1].strip()
        link = _clean((re.search(r"<link>(.*?)</link>", it, re.S) or [None, ""])[1])
        desc = _clean((re.search(r"<description>(.*?)</description>", it, re.S) or [None, ""])[1])
        if not title or not pub:
            continue
        ts = email.utils.parsedate_to_datetime(pub).timestamp()
        out.append({"venue": venue, "id": link or title, "title": title, "ts": ts, "url": link, "desc": desc[:400],
                    "raw_times": times_in(desc)})
    return out


def parse_articles_html(html, venue):
    """Blog listing pages without embedded JSON: one <article> (or card) per post with a <time datetime=...>."""
    out = []
    for chunk in re.split(r"<article\b", html)[1:]:
        tm = re.search(r'<time[^>]*datetime="([^"]+)"', chunk)
        hd = re.search(r"<h[1-4][^>]*>(.*?)</h[1-4]>", chunk, re.S)
        ln = re.search(r'href="([^"]+)"', chunk)
        if tm and hd and _ts(tm.group(1)):
            out.append({"venue": venue, "id": ln.group(1) if ln else _clean(hd.group(1)), "title": _clean(hd.group(1)),
                        "ts": _ts(tm.group(1)), "url": ln.group(1) if ln else None})
    return out


KRAKEN_REST = "https://blog.kraken.com/?rest_route=/wp/v2/"
KRAKEN_FEEDS = ["https://blog.kraken.com/category/product/asset-listings/feed?paged={page}",
                "https://blog.kraken.com/category/asset-listings/feed?paged={page}"]
KRAKEN_HTML = ["https://blog.kraken.com/category/product/asset-listings/page/{page}",
               "https://blog.kraken.com/category/asset-listings/page/{page}"]


def kraken(since, probe):
    if probe:   # show what each route returns; the full run uses the first that yields rows
        for u in [KRAKEN_REST + "categories&slug=asset-listings"] + [f.format(page=1) for f in KRAKEN_FEEDS] + \
                 [h.format(page=1) for h in KRAKEN_HTML]:
            html = discover(u)
            if html and "<item>" in html:
                rows = parse_feed(html, "kraken")
                print(f"    feed rows {len(rows)}" + (f", oldest {iso(min(r['ts'] for r in rows))}" if rows else ""))
            elif html and "<article" in html:
                rows = parse_articles_html(html, "kraken")
                print(f"    article rows {len(rows)}" + (f", first {rows[0]}" if rows else ""))
        return []
    errs = []
    # 1. WordPress REST through ?rest_route= (the /wp-json path answered 404)
    try:
        cats = get(KRAKEN_REST + "categories", {"slug": "asset-listings"})
        cid = cats[0]["id"]
        out = []
        for p in range(1, 100):
            try:
                lst = get(KRAKEN_REST + "posts", {"categories": cid, "per_page": 100, "page": p,
                                                  "_fields": "id,date_gmt,title,link,excerpt"})
            except RuntimeError:
                break
            if not lst:
                break
            for a in lst:
                exc = _clean((a.get("excerpt") or {}).get("rendered", ""))
                out.append({"venue": "kraken", "id": a.get("id"), "title": _clean((a.get("title") or {}).get("rendered")),
                            "ts": dt.datetime.fromisoformat(a["date_gmt"]).replace(tzinfo=dt.timezone.utc).timestamp(),
                            "url": a.get("link"), "desc": exc[:400], "raw_times": times_in(exc)})
            print(f"  kraken rest page {p}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
            if min(r["ts"] for r in out) < since or len(lst) < 100:
                break
        if out:
            return [r for r in out if r["ts"] >= since]
    except Exception as e:  # noqa: BLE001
        errs.append(f"rest: {str(e)[:100]}")
    # 2. RSS feed pages, 3. HTML listing pages
    for tmpls, parse in ((KRAKEN_FEEDS, parse_feed), (KRAKEN_HTML, parse_articles_html)):
        for tmpl in tmpls:
            out, seen = [], set()
            for p in range(1, 300):
                try:
                    rows = parse(get_html(tmpl.format(page=p)), "kraken")
                except Exception as e:  # noqa: BLE001
                    if p == 1:
                        errs.append(f"{tmpl[:60]}: {str(e)[:80]}")
                    break
                new = [r for r in rows if r["id"] not in seen]
                if not new:
                    break
                seen.update(r["id"] for r in new)
                out += new
                print(f"  kraken page {p}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
                if min(r["ts"] for r in new) < since:
                    break
                time.sleep(0.6)
            if out:
                return [r for r in out if r["ts"] >= since]
    raise RuntimeError("; ".join(errs) or "no kraken route gave rows")


# ---------------------------------------------------------------- X timelines (Robinhood, Hyperliquid, fallbacks)
def _xget(path, params):
    tok = os.environ.get("X_BEARER_TOKEN", "")
    if not tok:
        raise RuntimeError("X_BEARER_TOKEN not set")
    url = "https://api.x.com/2" + path + "?" + urllib.parse.urlencode(params)
    for _ in range(4):
        try:
            req = urllib.request.Request(url, headers=dict(UA, Authorization=f"Bearer {tok}"))
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code == 429:
                reset = int(e.headers.get("x-rate-limit-reset") or 0)
                wait = max(15, min(900, reset - time.time() + 2)) if reset else 60
                print(f"  x 429, waiting {wait:.0f}s", flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(f"X HTTP {e.code}: {body}")
    raise RuntimeError("X: too many retries")


def x_handles():
    d = _xget("/users/by", {"usernames": ",".join(X_CANDIDATES), "user.fields": "public_metrics,description"})
    for u in d.get("data") or []:
        m = u.get("public_metrics") or {}
        print(f"  @{u['username']:16} id {u['id']:>20} followers {m.get('followers_count')} posts {m.get('tweet_count')}"
              f"  {u.get('description', '')[:70]!r}")
    for e in d.get("errors") or []:
        print("  not found:", e.get("value"), e.get("title"))


def x_timeline(venue, handle, since, probe, max_posts):
    u = _xget(f"/users/by/username/{handle}", {})
    uid = (u.get("data") or {}).get("id")
    if not uid:
        raise RuntimeError(f"no user id for @{handle}: {u}")
    out, token, got = [], None, 0
    start = dt.datetime.fromtimestamp(since, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    while got < max_posts:
        p = {"max_results": 5 if probe else 100, "tweet.fields": "created_at", "exclude": "retweets,replies",
             "start_time": start}
        if token:
            p["pagination_token"] = token
        d = _xget(f"/users/{uid}/tweets", p)
        lst = d.get("data") or []
        got += len(lst)
        if probe:
            for a in lst:
                print("   ", a["created_at"], a["text"].replace("\n", " ")[:140])
        for a in lst:
            ts = dt.datetime.fromisoformat(a["created_at"].replace("Z", "+00:00")).timestamp()
            out.append({"venue": venue, "id": a["id"], "title": a["text"].replace("\n", " ")[:400], "ts": ts,
                        "handle": handle})
        if out and not probe:
            print(f"  {venue}(@{handle}) {len(out)} posts, oldest {iso(out[-1]['ts'])}", flush=True)
        token = (d.get("meta") or {}).get("next_token")
        if probe or not token or not lst:
            break
        time.sleep(1.1)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--since", default="2024-10-01")
    ap.add_argument("--out", default="/tmp/ann2")
    ap.add_argument("--only", default="bitget,kucoin,gate,mexc,kraken,robinhood,hyperliquid")
    ap.add_argument("--x-accounts", default=X_DEFAULT, help="venue:handle,... read from X")
    ap.add_argument("--x-max-posts", type=int, default=3200)
    ap.add_argument("--no-x-check", action="store_true", help="probe: skip the candidate-handle lookup")
    a = ap.parse_args(argv)
    since = dt.datetime.strptime(a.since, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()
    os.makedirs(a.out, exist_ok=True)
    xacc = {}
    for pair in filter(None, a.x_accounts.split(",")):
        v, h = pair.split(":")
        xacc.setdefault(v, []).append(h)
    srcs = {"bitget": lambda: bitget(since, a.probe), "kucoin": lambda: kucoin(since, a.probe),
            "gate": lambda: gate(since, a.probe), "mexc": lambda: mexc(since, a.probe),
            "kraken": lambda: kraken(since, a.probe)}
    if a.probe and not a.no_x_check:
        print("== x handles", flush=True)
        try:
            x_handles()
        except Exception as e:  # noqa: BLE001
            print("  x handles FAILED:", e, flush=True)
    names = a.only.split(",")
    names += [v for v in xacc if v not in names and v not in srcs]
    for name in names:
        print(f"== {name}", flush=True)
        rows, failed = [], False
        jobs = ([srcs[name]] if name in srcs else []) + \
               [(lambda h=h, v=name: x_timeline(v, h, since, a.probe, a.x_max_posts)) for h in xacc.get(name, [])]
        if not jobs:
            print(f"  {name}: no source (add --x-accounts {name}:<handle>)")
            continue
        for job in jobs:
            try:
                rows += job()
            except Exception as e:  # noqa: BLE001
                print(f"  {name} FAILED: {e}", flush=True)
                failed = True
        for r in rows:
            r["syms"] = syms_of(r["title"]) or (syms_of(r.get("desc") or "") if r["venue"] == "kraken" else [])
            r["kind"] = kind_bitget(r.get("sub"), r["title"]) if r["venue"] == "bitget" else kind2(r["venue"], r["title"])
        if rows and not a.probe:
            json.dump(rows, open(os.path.join(a.out, f"ann_{name}.json"), "w"), ensure_ascii=False)
        k = Counter(r["kind"] for r in rows)
        print(f"  {name}: {len(rows)} rows {dict(k)}" + (" (partial)" if failed and rows else "")
              + (f", {iso(min(r['ts'] for r in rows))} .. {iso(max(r['ts'] for r in rows))}" if rows else ""), flush=True)
        for r in sorted(rows, key=lambda r: -r["ts"])[:3]:
            print(f"    {iso(r['ts'])} [{r['kind']}] {r['syms']} {r['title'][:90]}")
    print("done", flush=True)


if __name__ == "__main__":
    sys.exit(main())
