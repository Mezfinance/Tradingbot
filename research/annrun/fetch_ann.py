"""Step 1 of the announcement -> listing run-up study (MZFq, research only, places no orders, no keys).

Collects listing announcements with their publish time (as published, ms) from each exchange's public
notice feed, newest first, back to --since. Stdlib only, so it runs on the Mac or a throwaway Fly machine.

  python fetch_ann.py --probe            # one page per source; prints status + the first raw item (keys)
  python fetch_ann.py --since 2024-10-01 --out /tmp/ann   # full fetch -> <out>/ann_<venue>.json

Sources (each fails soft; a failed source prints FAILED and the rest still run):
  binance  cms catalog 48 'New Cryptocurrency Listing' (releaseDate). With --bodies (default on) each
           article's body is read for '(YYYY-MM-DD HH:MM) (UTC)' times = the stated trading start.
  bybit    /v5/announcements/index type=new_crypto (publishTime, dateTimestamp, startDateTimestamp).
  okx      /api/v5/support/announcements annType=announcements-new-listings (pTime).
  upbit    api-manager notices category=trade (listed_at / first_listed_at). Cloudflare may block it.
  bithumb  api.bithumb.com/v1/notices (published_at, read as KST = UTC+9; step 2 checks it against the
           first KRW candle), paged with page/count until no new ids.
  coinbase X API v2 timeline of @CoinbaseAssets (needs X_BEARER_TOKEN in env, read access = Basic tier or
           pay-per-use; the timeline endpoint only reaches the account's latest 3,200 posts). Every post is
           kept with its created_at; kind 'roadmap' (added to the roadmap / will add support) or 'live'
           (trading is live / now available) or 'other'. --x-max-posts caps the reads (default 3200).
Each row: {venue, id, title, ts (publish, s), syms [from '(SYM)' or a SYMUSDT pair], kind, raw_times, ...}.
kind: spot | perp | krw (Upbit/Bithumb KRW market) | other (Earn/margin/convert adds, delistings, etc).
"""
import argparse, json, os, re, sys, time, urllib.request, urllib.parse, datetime as dt

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36",
      "Accept": "application/json, text/plain, */*"}


def get(url, params=None, tries=4, raw=False):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    last = None
    for a in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=25) as r:
                body = r.read().decode("utf-8", "replace")
                return body if raw else json.loads(body)
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (403, 404, 451):
                break
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        time.sleep(1.5 * (a + 1))
    raise RuntimeError(f"{url[:110]} -> {last}")


SYM_PAREN = re.compile(r"\(([A-Z0-9]{2,15})\)")
SYM_PAIR = re.compile(r"\b(?:1000|1M|10000)?([A-Z0-9]{2,15})/?(?:USDT|USDC)\b")
UTC_TIME = re.compile(r"(20\d\d-\d\d-\d\d \d\d:\d\d)(?::\d\d)?\s*\(UTC\)")


CASHTAG = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,14})\b")


def syms_of(title):
    s = SYM_PAREN.findall(title) or [m.upper() for m in CASHTAG.findall(title)]
    if not s:
        s = [m for m in SYM_PAIR.findall(title) if m not in ("USD", "USDT", "USDC")]
    return sorted(set(s))


def kind_of(venue, title):
    t = title.lower()
    if any(w in t for w in ("delist", "removal", "will remove", "cease", "suspend", "상장폐지", "유의")):
        return "other"
    if venue == "coinbase":
        if any(w in t for w in ("roadmap", "will add support", "will be adding", "plans to add")):
            return "roadmap"
        if any(w in t for w in ("is now live", "are now live", "now available", "trading is live", "has launched")):
            return "live"
        return "other"
    if venue in ("upbit", "bithumb"):
        if "원화" in title or "krw" in t or "신규 거래지원" in title or "마켓 추가" in title:
            return "krw"   # Upbit/Bithumb new-listing notices; the market list is in the body, step 2 checks KRW
        return "spot" if ("마켓" in title or "market" in t) else "other"
    if any(w in t for w in ("perpetual", "futures will launch", "pre-market", "premarket", " perp")):
        return "perp"
    if venue == "binance" and ("will list" in t or "will add" in t and "spot" in t):
        return "spot"
    if venue in ("bybit", "okx") and any(w in t for w in ("spot", "will list", "listing", "lists")):
        return "spot"
    if venue == "binance" and "alpha" in t:
        return "other"
    return "other"


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- sources
def binance(since, probe, bodies):
    U = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
    D = "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
    out = []
    for p in range(1, 400):
        d = get(U, {"type": 1, "catalogId": 48, "pageNo": p, "pageSize": 50})
        arts = d["data"]["catalogs"][0]["articles"]
        if probe:
            print("  first raw item:", json.dumps(arts[0])[:600] if arts else None)
        if not arts:
            break
        for a in arts:
            out.append({"venue": "binance", "id": a.get("code") or a.get("id"), "title": a["title"],
                        "ts": a["releaseDate"] / 1000})
        print(f"  binance page {p}: {len(out)} rows, oldest {iso(out[-1]['ts'])}", flush=True)
        if probe or out[-1]["ts"] < since:
            break
        time.sleep(0.4)
    out = [r for r in out if r["ts"] >= since or probe]
    if bodies:
        for i, r in enumerate(out):
            if probe and i >= 2:
                break
            try:
                d = get(D, {"articleCode": r["id"]})
                body = json.dumps(d.get("data", {}).get("body", ""))
                r["raw_times"] = UTC_TIME.findall(body)
                if probe:
                    print("  body times:", r["title"][:70], "->", r["raw_times"][:6])
            except Exception as e:  # noqa: BLE001
                r["raw_times"] = None
                r["body_err"] = str(e)[:120]
            if i % 50 == 0:
                print(f"  binance bodies {i}/{len(out)}", flush=True)
            time.sleep(0.35)
    return out


def bybit(since, probe):
    U = "https://api.bybit.com/v5/announcements/index"
    out = []
    for p in range(1, 400):
        d = get(U, {"locale": "en-US", "type": "new_crypto", "page": p, "limit": 20})
        lst = (d.get("result") or {}).get("list") or []
        if probe:
            print("  retCode", d.get("retCode"), "total", (d.get("result") or {}).get("total"))
            print("  first raw item:", json.dumps(lst[0])[:700] if lst else None)
        if not lst:
            break
        for a in lst:
            ts = (a.get("publishTime") or a.get("dateTimestamp")) / 1000
            out.append({"venue": "bybit", "id": a.get("url"), "title": a["title"], "ts": ts,
                        "date_ts": (a.get("dateTimestamp") or 0) / 1000,
                        "start_ts": (a.get("startDateTimestamp") or 0) / 1000,
                        "tags": a.get("tags"), "desc": (a.get("description") or "")[:300],
                        "raw_times": UTC_TIME.findall(a.get("description") or "")})
        print(f"  bybit page {p}: {len(out)} rows, oldest {iso(out[-1]['ts'])}", flush=True)
        if probe or min(r["ts"] for r in out[-len(lst):]) < since:
            break
        time.sleep(0.3)
    return [r for r in out if r["ts"] >= since or probe]


def okx(since, probe):
    U = "https://www.okx.com/api/v5/support/announcements"
    out = []
    for p in range(1, 400):
        d = get(U, {"annType": "announcements-new-listings", "page": p})
        data = d.get("data") or [{}]
        lst = data[0].get("details") or []
        if probe:
            print("  code", d.get("code"), "totalPage", data[0].get("totalPage"))
            print("  first raw item:", json.dumps(lst[0])[:600] if lst else None)
        if not lst:
            break
        for a in lst:
            out.append({"venue": "okx", "id": a.get("url"), "title": a["title"], "ts": int(a["pTime"]) / 1000})
        print(f"  okx page {p}: {len(out)} rows, oldest {iso(out[-1]['ts'])}", flush=True)
        if probe or out[-1]["ts"] < since or p >= int(data[0].get("totalPage") or 1):
            break
        time.sleep(0.6)
    return [r for r in out if r["ts"] >= since or probe]


def upbit(since, probe):
    U = "https://api-manager.upbit.com/api/v1/announcements"
    out = []
    for p in range(1, 400):
        d = get(U, {"os": "web", "page": p, "per_page": 20, "category": "trade"})
        lst = ((d.get("data") or {}).get("notices")) or []
        if probe:
            print("  success", d.get("success"), "first raw item:", json.dumps(lst[0], ensure_ascii=False)[:600] if lst else None)
        if not lst:
            break
        for a in lst:
            t = a.get("first_listed_at") or a.get("listed_at")
            ts = dt.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() if t else None
            if ts is None:
                continue
            out.append({"venue": "upbit", "id": a.get("id"), "title": a["title"], "ts": ts,
                        "listed_at": a.get("listed_at"), "first_listed_at": a.get("first_listed_at")})
        print(f"  upbit page {p}: {len(out)} rows, oldest {iso(out[-1]['ts'])}", flush=True)
        if probe or out[-1]["ts"] < since:
            break
        time.sleep(0.5)
    return [r for r in out if r["ts"] >= since or probe]


def coinbase_x(since, probe, max_posts):
    tok = os.environ.get("X_BEARER_TOKEN", "")
    if not tok:
        raise RuntimeError("X_BEARER_TOKEN not set")
    H = dict(UA, Authorization=f"Bearer {tok}")
    B = "https://api.x.com/2"

    def xget(path, params):
        url = B + path + "?" + urllib.parse.urlencode(params)
        for a in range(4):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=25) as r:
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

    u = xget("/users/by/username/CoinbaseAssets", {})
    uid = (u.get("data") or {}).get("id")
    if probe:
        print("  user:", json.dumps(u)[:300])
    if not uid:
        raise RuntimeError(f"no user id: {u}")
    out, token, got = [], None, 0
    start = dt.datetime.fromtimestamp(since, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    while got < max_posts:
        p = {"max_results": 5 if probe else 100, "tweet.fields": "created_at", "exclude": "retweets,replies",
             "start_time": start}
        if token:
            p["pagination_token"] = token
        d = xget(f"/users/{uid}/tweets", p)
        lst = d.get("data") or []
        got += len(lst)
        if probe:
            print("  first raw item:", json.dumps(lst[0])[:400] if lst else json.dumps(d)[:400])
        for a in lst:
            ts = dt.datetime.fromisoformat(a["created_at"].replace("Z", "+00:00")).timestamp()
            out.append({"venue": "coinbase", "id": a["id"], "title": a["text"].replace("\n", " ")[:400], "ts": ts})
        if out:
            print(f"  coinbase(X) {len(out)} posts, oldest {iso(out[-1]['ts'])}", flush=True)
        token = (d.get("meta") or {}).get("next_token")
        if probe or not token or not lst:
            break
        time.sleep(1.1)
    return out


def bithumb(since, probe):
    U = "https://api.bithumb.com/v1/notices"
    out, seen = [], set()
    kst = dt.timezone(dt.timedelta(hours=9))
    for p in range(1, 1000):
        lst = get(U, {"page": p, "count": 20})
        if isinstance(lst, dict):
            lst = lst.get("data") or []
        if probe:
            print("  page", p, "items", len(lst), "first raw item:", json.dumps(lst[0], ensure_ascii=False)[:400] if lst else None)
        new = [a for a in lst if a.get("pc_url") not in seen]
        if not new:
            break
        for a in new:
            seen.add(a.get("pc_url"))
            ts = dt.datetime.strptime(a["published_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=kst).timestamp()
            out.append({"venue": "bithumb", "id": a.get("pc_url"), "title": a["title"], "ts": ts,
                        "cats": a.get("categories"), "published_at": a.get("published_at")})
        print(f"  bithumb page {p}: {len(out)} rows, oldest {iso(min(r['ts'] for r in out))}", flush=True)
        if (probe and p >= 2) or min(r["ts"] for r in out[-len(new):]) < since:
            break
        time.sleep(0.4)
    return [r for r in out if r["ts"] >= since or probe]


def bithumb_probe():
    for u in ("https://api.bithumb.com/v1/notices", "https://feed.bithumb.com/notice?category=9",
              "https://api.bithumb.com/public/notice"):
        try:
            b = get(u, raw=True, tries=1)
            print(f"  {u} -> ok, {len(b)} bytes: {b[:300]!r}")
        except Exception as e:  # noqa: BLE001
            print(f"  {u} -> {e}")
    return []


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--since", default="2024-10-01")
    ap.add_argument("--out", default="/tmp/ann")
    ap.add_argument("--only", default="binance,bybit,okx,upbit,bithumb,coinbase")
    ap.add_argument("--x-max-posts", type=int, default=3200)
    ap.add_argument("--no-bodies", action="store_true")
    a = ap.parse_args(argv)
    since = dt.datetime.strptime(a.since, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()
    os.makedirs(a.out, exist_ok=True)
    srcs = {"binance": lambda: binance(since, a.probe, not a.no_bodies), "bybit": lambda: bybit(since, a.probe),
            "okx": lambda: okx(since, a.probe), "upbit": lambda: upbit(since, a.probe), "bithumb": lambda: bithumb(since, a.probe),
            "coinbase": lambda: coinbase_x(since, a.probe, a.x_max_posts)}
    for name in a.only.split(","):
        print(f"== {name}", flush=True)
        try:
            rows = srcs[name]()
        except Exception as e:  # noqa: BLE001
            print(f"  {name} FAILED: {e}", flush=True)
            continue
        for r in rows:
            r["syms"] = syms_of(r["title"])
            r["kind"] = kind_of(r["venue"], r["title"])
        if rows and not a.probe:
            json.dump(rows, open(os.path.join(a.out, f"ann_{name}.json"), "w"), ensure_ascii=False)
        from collections import Counter
        k = Counter(r["kind"] for r in rows)
        print(f"  {name}: {len(rows)} rows {dict(k)}"
              + (f", {iso(min(r['ts'] for r in rows))} .. {iso(max(r['ts'] for r in rows))}" if rows else ""), flush=True)
        for r in rows[:3]:
            print(f"    {iso(r['ts'])} [{r['kind']}] {r['syms']} {r['title'][:90]}")
    print("done", flush=True)


if __name__ == "__main__":
    sys.exit(main())
