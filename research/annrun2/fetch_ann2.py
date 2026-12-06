"""Step 1 of the SECOND announcement -> listing run-up study (smaller venues; MZFq, research only, no orders).

Same thesis as research/annrun/ (buy on a pre-existing venue at the listing notice, sell at listing open), run
separately for Bitget, KuCoin, Gate, MEXC, Kraken, Robinhood and Hyperliquid so it never touches the main study:
own folder, own output dir (default /tmp/ann2), own Fly machine. It imports helpers from research/annrun/fetch_ann.py
(get, iso, syms_of) without changing them: copy both files into the same folder on the machine.

  python fetch_ann2.py --probe                              # one page per source + raw shapes, X handle check
  python fetch_ann2.py --since 2024-10-01 --out /tmp/ann2   # full fetch -> <out>/ann_<venue>.json

Sources (each fails soft; a failed source prints FAILED and the rest still run):
  bitget      api.bitget.com /api/v2/public/annoucements (sic) annType=coin_listings, walked back in 30-day
              startTime/endTime windows (the API serves about one month per query), cursor = last annId.
  kucoin      api.kucoin.com /api/v3/announcements annType=new-listings, 30-day windows, currentPage paging.
  gate        www.gate.com/announcements/newlisting?page=N  (no REST history: the page's embedded JSON).
  mexc        www.mexc.com/announcements/new-listings?page=N (no public API: the page's embedded JSON).
  kraken      blog.kraken.com WordPress REST (category asset-listings), date_gmt; titles say either
              'Trading for X starts <date>' (a real pre-announcement) or 'X is available for trading' (at listing).
  robinhood   X timeline (default @RobinhoodApp); Robinhood mostly posts when the coin is already live.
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
X_CANDIDATES = ["RobinhoodApp", "RobinhoodCrypto", "HyperliquidX", "krakenfx", "gate", "gate_io", "MEXC_Listings",
                "MEXC_Official", "MEXC", "bitgetglobal", "kucoincom"]
X_DEFAULT = "robinhood:RobinhoodApp,hyperliquid:HyperliquidX"
UTC_ANY = re.compile(r"(20\d\d-\d\d-\d\d[ T]\d\d:\d\d)(?::\d\d)?\s*\(?UTC\)?")


def kind2(venue, title):
    t = title.lower()
    if any(w in t for w in ("delist", "removal", "will remove", "cease", "suspend", "maintenance", "rename",
                            "migration", "swap of", "token swap", "rebrand")):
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
    if any(w in t for w in ("will list", "listing", "lists", "spot", "world premiere", "launches", "will launch",
                            "available for trading", "trading starts", "gets listed", "now live")):
        return "spot"
    return "other"


def _windows(since, step=30 * DAY):
    e = time.time()
    while e > since:
        s = max(since, e - step)
        yield s, e
        e = s


# ---------------------------------------------------------------- API sources
def bitget(since, probe):
    U = "https://api.bitget.com/api/v2/public/annoucements"
    out, seen = [], set()
    for s, e in _windows(since):
        cursor = None
        for _ in range(500):
            p = {"annType": "coin_listings", "language": "en_US", "limit": 10,
                 "startTime": int(s * 1000), "endTime": int(e * 1000)}
            if cursor:
                p["cursor"] = cursor
            d = get(U, p)
            lst = d.get("data") or []
            if probe:
                print("  code", d.get("code"), "msg", d.get("msg"), "items", len(lst))
                print("  first raw item:", json.dumps(lst[0])[:700] if lst else json.dumps(d)[:400])
            new = [a for a in lst if a.get("annId") not in seen]
            for a in new:
                seen.add(a.get("annId"))
                out.append({"venue": "bitget", "id": a.get("annId"), "title": a.get("annTitle") or "",
                            "ts": int(a["cTime"]) / 1000, "sub": a.get("annSubType"), "url": a.get("annUrl"),
                            "desc": (a.get("annDesc") or "")[:300],
                            "raw_times": UTC_ANY.findall(a.get("annDesc") or "")})
            if probe or len(lst) < 10 or not new:
                break
            cursor = lst[-1].get("annId")
            time.sleep(0.25)
        if out:
            print(f"  bitget window to {iso(e)[:10]}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
        if probe:
            # one more call on an old window, to see whether history past a month is served
            old = since + 5 * DAY
            d = get(U, {"annType": "coin_listings", "language": "en_US", "limit": 10,
                        "startTime": int(old * 1000), "endTime": int((old + 30 * DAY) * 1000)})
            print(f"  old window {iso(old)[:10]}: items {len(d.get('data') or [])}",
                  json.dumps((d.get("data") or [{}])[0])[:200])
            break
    return [r for r in out if r["ts"] >= since or probe]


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
                            "raw_times": UTC_ANY.findall(a.get("annDesc") or "")})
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
    # Next.js app router: self.__next_f.push([1,"..."]) string chunks; join, unescape, scan for JSON arrays
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    if chunks:
        try:
            txt = json.loads('"' + "".join(chunks) + '"')
            out.append(("__next_f", txt))
        except ValueError:
            pass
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
        for i, v in enumerate(obj[:200]):
            _lists(v, f"{path}[{i}]", found)
    return found


def _ts(v):
    if isinstance(v, (int, float)) and v > 1e9:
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


def _rows_from_html(venue, html):
    best = []
    for name, blob in _blobs(html):
        if isinstance(blob, str):   # __next_f text: pull every JSON array that holds titled dicts
            for m in re.finditer(r'\[\{"[^\[\]]{0,4000}?"title"', blob):
                depth, j = 0, m.start()
                for j in range(m.start(), min(len(blob), m.start() + 400000)):
                    c = blob[j]
                    depth += c == "["
                    depth -= c == "]"
                    if depth == 0:
                        break
                try:
                    arr = json.loads(blob[m.start():j + 1])
                except ValueError:
                    continue
                for path, lst in _lists(arr, name):
                    if len(lst) > len(best):
                        best = lst
            continue
        for path, lst in _lists(blob, name):
            if len(lst) > len(best):
                best = lst
    rows = []
    for a in best:
        title = next((a[k] for k in TITLE_KEYS if isinstance(a.get(k), str)), None)
        tk = next((k for k in TIME_KEYS if a.get(k) is not None and _ts(a.get(k))), None)
        if not title or not tk:
            continue
        rows.append({"venue": venue, "id": a.get("id") or a.get("articleId") or a.get("url") or title,
                     "title": title, "ts": _ts(a[tk]), "time_key": tk,
                     "url": a.get("url") or a.get("link") or a.get("path")})
    return rows, best


def web_list(venue, url_tmpl, since, probe, max_pages=1500):
    out, seen = [], set()
    for p in range(1, max_pages):
        html = get(url_tmpl.format(page=p), raw=True)
        rows, best = _rows_from_html(venue, html)
        if probe:
            print(f"  page {p}: {len(html)} bytes, blobs {[n for n, _ in _blobs(html)]}, list {len(best)}, rows {len(rows)}")
            print("  first raw item:", json.dumps(best[0], ensure_ascii=False)[:700] if best else None)
            if not best:
                i = html.find('"title"')
                print("  no titled list found; html around first \"title\":", repr(html[max(0, i - 200):i + 400]) if i >= 0
                      else repr(html[:500]))
        new = [r for r in rows if r["id"] not in seen]
        for r in new:
            seen.add(r["id"])
            out.append(r)
        if out and not probe:
            print(f"  {venue} page {p}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
        if probe or not new or min(r["ts"] for r in new) < since:
            break
        time.sleep(0.8)
    return [r for r in out if r["ts"] >= since or probe]


def gate(since, probe):
    return web_list("gate", "https://www.gate.com/announcements/newlisting?page={page}", since, probe)


def mexc(since, probe):
    return web_list("mexc", "https://www.mexc.com/announcements/new-listings?page={page}", since, probe)


# ---------------------------------------------------------------- Kraken blog (WordPress REST)
def kraken(since, probe):
    B = "https://blog.kraken.com/wp-json/wp/v2"
    cats = get(B + "/categories", {"slug": "asset-listings"})
    if probe:
        print("  categories:", json.dumps(cats)[:300])
    if not cats:
        raise RuntimeError("no asset-listings category")
    cid = cats[0]["id"]
    after = dt.datetime.fromtimestamp(since, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    out = []
    for p in range(1, 100):
        try:
            lst = get(B + "/posts", {"categories": cid, "per_page": 5 if probe else 100, "page": p, "after": after,
                                     "_fields": "id,date_gmt,modified_gmt,title,link,excerpt"})
        except RuntimeError as e:
            if "400" in str(e) and p > 1:
                break   # WordPress answers 400 past the last page
            raise
        if probe:
            print("  first raw item:", json.dumps(lst[0])[:700] if lst else None)
        if not lst:
            break
        for a in lst:
            title = re.sub(r"<[^>]+>", "", (a.get("title") or {}).get("rendered", ""))
            title = title.replace("&#8211;", "-").replace("&#8217;", "'").replace("&amp;", "&")
            exc = re.sub(r"<[^>]+>", "", (a.get("excerpt") or {}).get("rendered", ""))
            ts = dt.datetime.fromisoformat(a["date_gmt"]).replace(tzinfo=dt.timezone.utc).timestamp()
            out.append({"venue": "kraken", "id": a.get("id"), "title": title, "ts": ts, "url": a.get("link"),
                        "desc": exc[:400], "raw_times": UTC_ANY.findall(exc)})
        print(f"  kraken page {p}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
        if probe or len(lst) < 100:
            break
        time.sleep(0.5)
    for r in out:   # blog titles often carry only the name: 'Trading for LayerZero (ZRO) starts now'
        if not syms_of(r["title"]):
            r["syms_from_desc"] = syms_of(r.get("desc") or "")
    return out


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
            r["syms"] = syms_of(r["title"]) or r.get("syms_from_desc") or []
            r["kind"] = kind2(r["venue"], r["title"])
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
