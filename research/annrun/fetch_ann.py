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
  bithumb  probe only: candidate notice endpoints, status printed (no parser until one answers).
Each row: {venue, id, title, ts (publish, s), syms [from '(SYM)' or a SYMUSDT pair], kind, raw_times, ...}.
kind: spot | perp | krw (Upbit/Bithumb KRW market) | other (Earn/margin/convert adds, delistings, etc).
Coinbase is not here: it has no notice API (listings are posted on X), so it needs a different source.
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


def syms_of(title):
    s = SYM_PAREN.findall(title)
    if not s:
        s = [m for m in SYM_PAIR.findall(title) if m not in ("USD", "USDT", "USDC")]
    return sorted(set(s))


def kind_of(venue, title):
    t = title.lower()
    if any(w in t for w in ("delist", "removal", "will remove", "cease", "suspend", "상장폐지", "유의")):
        return "other"
    if venue in ("upbit", "bithumb"):
        return "krw" if ("원화" in title or "krw" in t) else ("spot" if "마켓" in title or "market" in t else "other")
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
    ap.add_argument("--only", default="binance,bybit,okx,upbit,bithumb")
    ap.add_argument("--no-bodies", action="store_true")
    a = ap.parse_args(argv)
    since = dt.datetime.strptime(a.since, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()
    os.makedirs(a.out, exist_ok=True)
    srcs = {"binance": lambda: binance(since, a.probe, not a.no_bodies), "bybit": lambda: bybit(since, a.probe),
            "okx": lambda: okx(since, a.probe), "upbit": lambda: upbit(since, a.probe), "bithumb": bithumb_probe}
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
