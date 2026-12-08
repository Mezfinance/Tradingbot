"""Token unlock shorts, step 1: which unlock calendar can we read for free, how far back, and how many unlock events
fall on coins with a Bybit or Gate USDT perp. Research only, public endpoints, stdlib only, read-only.

  python probe.py --out /tmp/ul > probe.out 2>&1

Parts (each fail-soft; a part that gets nothing says so and the rest still run):
  A  perp universe: Bybit linear + Gate USDT perps trading now, with open interest in USD (Bybit openInterestValue,
     Gate total_size x quanto_multiplier x mark_price).
  B  DefiLlama unlock data: tries the candidate public URLs (none is documented as free; the documented emissions
     API is pro-only), prints HTTP status, size and the JSON shape of each, saves raw bodies in OUT/raw/.
  C  if a protocol list answered: match protocols to perp bases by token symbol, fetch the schedule of up to
     --max-protocols matched ones (largest OI first), print the key tree of the first two, and count CLIFF events
     = a one-day rise in unlocked supply >= --cliff-pct of the final supply (linear vesting days stay below it).
     Prints events per month on perp coins, date range, and the 20 biggest cliffs with the coin's OI now.
  D  GitHub: does the open-source DefiLlama/emissions-adapters repo exist (fallback: run the adapters ourselves).
  E  optional keyed sources, only if the key is in env: CRYPTORANK_API_KEY (upcoming unlocks endpoint).
  F  events straight from DefiLlama's free emissionsIndex (12-08 probe: 374 protocols, each with events,
     maxSupply, gecko_id; no symbol): gecko_id -> symbol via CoinGecko coins/list, match to perps, events >=
     --cliff-pct % of max supply per month, by category and size, biggest past + next upcoming, OUT/events.json.
     `--index-only` runs A + F only.
Nothing here trades or needs an account key.
"""
import argparse
import datetime as dt
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (research)", "Accept-Encoding": "gzip"}
D = 86400
PREFIXES = (("1000000", 1_000_000), ("100000", 100_000), ("10000", 10_000), ("1000", 1000))

LIST_URLS = [
    "https://api.llama.fi/emissions",
    "https://defillama-datasets.llama.fi/emissionsProtocolsList",
    "https://defillama-datasets.llama.fi/emissionsIndex",
    "https://defillama-datasets.llama.fi/emissions/index.json",
]
DETAIL_URLS = [
    "https://api.llama.fi/emission/{slug}",
    "https://defillama-datasets.llama.fi/emissions/{slug}",
]
PAGE_URL = "https://defillama.com/unlocks"


def fetch(url, timeout=25, headers=None):
    """-> (status, bytes or None, content-type, error text)."""
    h = dict(UA)
    h.update(headers or {})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip" or body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            return r.status, body, r.headers.get("Content-Type", ""), ""
    except urllib.error.HTTPError as e:
        return e.code, None, "", f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return 0, None, "", f"{type(e).__name__}: {str(e)[:80]}"


def jload(body):
    try:
        return json.loads(body)
    except Exception:  # noqa: BLE001
        return None


def shape(x, depth=0, maxd=3):
    """Short key tree of a JSON value."""
    pad = "  " * depth
    if isinstance(x, dict):
        out = []
        for i, (k, v) in enumerate(x.items()):
            if i >= 15:
                out.append(f"{pad}... {len(x)} keys")
                break
            if isinstance(v, (dict, list)) and depth < maxd:
                n = len(v)
                out.append(f"{pad}{k}: {type(v).__name__}[{n}]")
                out.extend(shape(v, depth + 1, maxd))
            else:
                out.append(f"{pad}{k}: {str(v)[:60]!r}")
        return out
    if isinstance(x, list):
        if not x:
            return [f"{pad}(empty)"]
        return [f"{pad}[0] of {len(x)}:"] + (shape(x[0], depth + 1, maxd) if isinstance(x[0], (dict, list))
                                             else [f"{pad}  {str(x[0])[:60]!r}"])
    return [f"{pad}{str(x)[:60]!r}"]


def _utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc)


def base_of(sym):
    s = (sym or "").upper()
    for p, _m in PREFIXES:
        if s.startswith(p) and len(s) > len(p):
            return s[len(p):]
    return s


# ---------- A: perp universe ----------
def perp_universe():
    perps = {}  # base -> {venue: oi_usd}
    st, b, _, err = fetch("https://api.bybit.com/v5/market/tickers?category=linear")
    j = jload(b) if b else None
    n_by = 0
    for t in ((j or {}).get("result") or {}).get("list") or []:
        s = t.get("symbol", "")
        if not s.endswith("USDT"):
            continue
        base = base_of(s[:-4])
        try:
            oi = float(t.get("openInterestValue") or 0)
        except ValueError:
            oi = 0.0
        perps.setdefault(base, {})["bybit"] = oi
        n_by += 1
    print(f"A bybit linear USDT perps: {n_by} ({err or st})")
    st, b, _, err = fetch("https://api.gateio.ws/api/v4/futures/usdt/contracts")
    j = jload(b) if b else None
    n_g = 0
    for c in j or []:
        if c.get("in_delisting"):
            continue
        name = c.get("name", "")
        if not name.endswith("_USDT"):
            continue
        base = base_of(name[:-5])
        try:
            oi = float(c.get("position_size") or 0) * float(c.get("quanto_multiplier") or 0) * float(
                c.get("mark_price") or 0)
        except ValueError:
            oi = 0.0
        perps.setdefault(base, {})["gate"] = oi
        n_g += 1
    print(f"A gate USDT perps: {n_g} ({err or st})")
    big = sum(1 for v in perps.values() if max(v.values()) >= 10e6)
    print(f"A bases with a perp: {len(perps)}, with OI >= $10M on one venue: {big}")
    return perps


# ---------- B/C: DefiLlama ----------
def protocols_from(j):
    """Find a list of protocol dicts in a list endpoint answer -> [(slug, symbol, name)]."""
    cands = []
    if isinstance(j, list):
        cands = j
    elif isinstance(j, dict):
        for v in j.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                cands = v
                break
    out = []
    for p in cands:
        if isinstance(p, str):
            out.append((p, "", p))
            continue
        if not isinstance(p, dict):
            continue
        slug = p.get("protocolSlug") or p.get("slug") or p.get("token") or p.get("protocolId") or p.get("name") or ""
        if isinstance(slug, str) and slug.startswith("coingecko:"):
            slug = p.get("name") or slug
        sym = p.get("tSymbol") or p.get("symbol") or p.get("tokenSymbol") or ""
        out.append((str(slug), str(sym).upper(), str(p.get("name") or slug)))
    return out


def series_from(j):
    """Find unlocked-supply time series in a schedule -> {label: [(ts, value)]}. Takes every list of
    {timestamp, unlocked|value|amount} dicts or [ts, value] pairs with >= 10 points."""
    found = {}

    def walk(x, path):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, path + [str(k)])
        elif isinstance(x, list):
            pts = [] if len(x) >= 10 else None
            for e in (x if pts is not None else []):
                if isinstance(e, dict):
                    ts = e.get("timestamp") or e.get("date") or e.get("t")
                    val = e.get("unlocked", e.get("value", e.get("amount")))
                elif isinstance(e, (list, tuple)) and len(e) == 2:
                    ts, val = e
                else:
                    pts = None
                    break
                try:
                    ts = float(ts)
                    val = float(val)
                except (TypeError, ValueError):
                    pts = None
                    break
                if ts > 1e12:
                    ts /= 1000
                pts.append((ts, val))
            if pts and 1.2e9 < pts[0][0] < 2.5e9:
                found["/".join(path[-3:])] = pts
            elif pts is None:
                for i, e in enumerate(x[:50]):
                    walk(e, path + [f"[{i}]"])

    walk(j, [])
    return found


def cliffs(series, cliff_pct):
    """Sum all series to total unlocked per day; a cliff = daily rise >= cliff_pct% of the final total."""
    day = {}
    for pts in series.values():
        pts = sorted(pts)
        for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
            if v1 > v0:
                d = int(t1 // D) * D
                day[d] = day.get(d, 0.0) + (v1 - v0)
    if not day:
        return [], 0.0
    final = sum(max(v for _, v in pts) for pts in series.values() if pts)
    if final <= 0:
        return [], 0.0
    ev = [(d, inc / final * 100) for d, inc in sorted(day.items()) if inc / final * 100 >= cliff_pct]
    return ev, final


def defillama(out, perps, max_protocols, cliff_pct, rps):
    raw = os.path.join(out, "raw")
    os.makedirs(raw, exist_ok=True)
    protos, list_url = [], None
    for u in LIST_URLS:
        st, b, ct, err = fetch(u)
        j = jload(b) if b else None
        print(f"B {u}: {err or st} {len(b or b'')} bytes {ct[:30]} json={'yes' if j is not None else 'no'}")
        if j is not None:
            with open(os.path.join(raw, re.sub(r"\W+", "_", u)[-60:] + ".json"), "wb") as f:
                f.write(b)
            for line in shape(j, maxd=2)[:20]:
                print("    " + line)
            p = protocols_from(j)
            if p and not protos:
                protos, list_url = p, u
    st, b, _, err = fetch(PAGE_URL)
    html = (b or b"").decode("utf-8", "replace")
    m = re.search(r'"buildId":"([^"]+)"', html)
    print(f"B {PAGE_URL}: {err or st} {len(html)} chars, __NEXT_DATA__={'yes' if '__NEXT_DATA__' in html else 'no'}"
          f", buildId={m.group(1) if m else '-'}")
    if m:
        u = f"https://defillama.com/_next/data/{m.group(1)}/unlocks.json"
        st, b, _, err = fetch(u)
        j = jload(b) if b else None
        print(f"B {u}: {err or st} {len(b or b'')} bytes json={'yes' if j is not None else 'no'}")
        if j is not None:
            with open(os.path.join(raw, "next_unlocks.json"), "wb") as f:
                f.write(b)
            for line in shape(j, maxd=3)[:30]:
                print("    " + line)
            if not protos:
                pp = (j.get("pageProps") or {}) if isinstance(j, dict) else {}
                for v in pp.values():
                    p = protocols_from(v) if isinstance(v, (list, dict)) else []
                    if p:
                        protos, list_url = p, u
                        break
    if not protos:
        print("C no protocol list from any DefiLlama URL: free route closed -> see D and the keyed options")
        return
    print(f"C protocol list from {list_url}: {len(protos)} protocols; first 5 {protos[:5]}")
    matched = []
    for slug, sym, name in protos:
        b0 = base_of(sym) if sym else ""
        if b0 and b0 in perps:
            matched.append((max(perps[b0].values()), slug, b0, name))
    matched.sort(reverse=True)
    print(f"C matched to a Bybit/Gate perp by symbol: {len(matched)} of {len(protos)}"
          f" (OI >= $10M: {sum(1 for m in matched if m[0] >= 10e6)})")
    if not matched:
        print("C no symbol field matched; first protocol entries printed above show what to key on")
        return
    allev, shown, ok_url = [], 0, None
    for oi, slug, base, name in matched[:max_protocols]:
        j = None
        urls = [ok_url] if ok_url else DETAIL_URLS
        for pat in urls:
            u = pat.format(slug=urllib.parse.quote(slug, safe=""))
            st, b, _, err = fetch(u)
            j = jload(b) if b else None
            if shown == 0 and not ok_url:
                print(f"C detail {u}: {err or st} {len(b or b'')} bytes")
            if j is not None:
                ok_url = pat
                with open(os.path.join(raw, f"emission_{re.sub(r'[^A-Za-z0-9]+', '_', slug)[:40]}.json"), "wb") as f:
                    f.write(b)
                break
        time.sleep(1.0 / rps)
        if j is None:
            continue
        if shown < 2:
            print(f"C key tree {name} ({base}):")
            for line in shape(j, maxd=3)[:40]:
                print("    " + line)
            shown += 1
        ser = series_from(j)
        ev, final = cliffs(ser, cliff_pct)
        for d, pct in ev:
            allev.append((d, pct, base, oi))
        rng = (f"{_utc(min(p[0][0] for p in ser.values())).date()}.."
               f"{_utc(max(p[-1][0] for p in ser.values())).date()}") if ser else "-"
        print(f"C {base:<10} OI ${oi/1e6:7.1f}M series {len(ser):3d} range {rng} cliffs>={cliff_pct}%: {len(ev)}")
    if not ok_url:
        print("C no detail URL answered for any matched protocol")
        return
    now = time.time()
    past = [e for e in allev if now - 730 * D <= e[0] <= now]
    fut = [e for e in allev if now < e[0] <= now + 180 * D]
    print(f"\nC SUMMARY ({min(len(matched), max_protocols)} protocols read, cliff >= {cliff_pct}% of final supply)")
    print(f"  past 2 years: {len(past)} cliffs = {len(past)/24:.1f}/month; on OI >= $10M coins:"
          f" {sum(1 for e in past if e[3] >= 10e6)/24:.1f}/month")
    print(f"  next 6 months: {len(fut)} cliffs")
    by_m = {}
    for d, _p, _b, _o in past:
        k = _utc(d).strftime("%Y-%m")
        by_m[k] = by_m.get(k, 0) + 1
    print("  per month: " + " ".join(f"{k}:{v}" for k, v in sorted(by_m.items())))
    print("  20 biggest past cliffs (date, % of supply, coin, OI now):")
    for d, pct, base, oi in sorted(past, key=lambda e: -e[1])[:20]:
        print(f"    {_utc(d).date()}  {pct:6.2f}%  {base:<10} ${oi/1e6:.1f}M")
    with open(os.path.join(out, "cliffs.json"), "w") as f:
        json.dump([{"ts": d, "pct": p, "base": b0, "oi": o} for d, p, b0, o in allev], f)
    print(f"  saved {os.path.join(out, 'cliffs.json')}")


# ---------- F: events from the emissions index ----------
INDEX_URL = "https://defillama-datasets.llama.fi/emissionsIndex"
CG_LIST = "https://api.coingecko.com/api/v3/coins/list"


def _as_list(v):
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v.strip().startswith("["):
        j = jload(v.encode())
        if j is None:
            import ast
            try:
                j = ast.literal_eval(v)
            except Exception:  # noqa: BLE001
                j = None
        return j if isinstance(j, list) else []
    return []


def _fnum(x):
    if isinstance(x, (list, tuple)):
        return sum(v for v in (_fnum(e) for e in x) if v is not None) if x else None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def event_of(e):
    """One index event -> (ts, tokens, category, type) or None. Keys seen in DefiLlama data: timestamp,
    noOfTokens (list), category, unlockType; fallbacks for date/amount/toUnlock."""
    if not isinstance(e, dict):
        return None
    ts = _fnum(e.get("timestamp", e.get("date", e.get("t"))))
    amt = _fnum(e.get("noOfTokens", e.get("amount", e.get("toUnlock"))))
    if ts is None or amt is None:
        return None
    if ts > 1e12:
        ts /= 1000
    return ts, amt, str(e.get("category") or "?"), str(e.get("unlockType") or e.get("type") or "?")


def index_events(out, perps, cliff_pct, body=None):
    if body is None:
        st, body, _, err = fetch(INDEX_URL, timeout=90)
        if not body:
            print(f"F {INDEX_URL}: {err or st}")
            return
    j = jload(body)
    rows = (j or {}).get("data") if isinstance(j, dict) else j
    if not isinstance(rows, list) or not rows:
        print("F index has no data list")
        return
    sample = next((r for r in rows if _as_list(r.get("events"))), rows[0])
    print(f"F index: {len(rows)} protocols; every key of one entry with events ({sample.get('name')}):")
    for k, v in sample.items():
        print(f"    {k}: {type(v).__name__} {str(v)[:90]!r}")
    evs = _as_list(sample.get("events"))
    print(f"F its events: {len(evs)}; first 3:")
    for e in evs[:3]:
        print(f"    {str(e)[:300]}")
    # gecko_id -> symbol
    st, b, _, err = fetch(CG_LIST, timeout=60)
    cg = {c.get("id"): (c.get("symbol") or "").upper() for c in (jload(b) or []) if isinstance(c, dict)} if b else {}
    print(f"F coingecko coins/list: {err or st}, {len(cg)} ids")
    out_rows, unmatched, n_ev, n_bad = [], 0, 0, 0
    now = time.time()
    for r in rows:
        sym = (r.get("symbol") or r.get("tSymbol") or cg.get(r.get("gecko_id")) or "").upper()
        base = base_of(sym)
        if not base or base not in perps:
            unmatched += 1
            continue
        oi = max(perps[base].values())
        mx = _fnum(r.get("maxSupply")) or 0.0
        circ = _fnum(r.get("circSupply")) or 0.0
        sup = mx if mx > 0 else circ + (_fnum(r.get("totalLocked")) or 0.0)
        for e in _as_list(r.get("events")):
            ev = event_of(e)
            if not ev:
                n_bad += 1
                continue
            n_ev += 1
            ts, amt, cat, typ = ev
            pct = amt / sup * 100 if sup > 0 else None
            out_rows.append({"ts": ts, "base": base, "slug": r.get("protocolSlug"), "tokens": amt, "pct": pct,
                             "cat": cat, "type": typ, "oi": oi, "max": mx, "circ": circ})
    print(f"F matched protocols' events: {n_ev} (unparsed {n_bad}); protocols not on a Bybit/Gate perp: {unmatched}")
    with open(os.path.join(out, "events.json"), "w") as f:
        json.dump(out_rows, f)
    big = [e for e in out_rows if e["pct"] is not None and e["pct"] >= cliff_pct]
    past = [e for e in big if now - 730 * D <= e["ts"] <= now]
    fut = [e for e in big if now < e["ts"] <= now + 180 * D]
    if out_rows:
        lo = min(e["ts"] for e in out_rows)
        hi = max(e["ts"] for e in out_rows)
        print(f"F event dates {_utc(lo).date()} .. {_utc(hi).date()}; coins {len({e['base'] for e in out_rows})}")
    print(f"F SUMMARY (event >= {cliff_pct}% of max supply, coin on a Bybit/Gate perp)")
    print(f"  past 2 years: {len(past)} = {len(past)/24:.1f}/month; OI >= $10M: "
          f"{sum(1 for e in past if e['oi'] >= 10e6)/24:.1f}/month; coins {len({e['base'] for e in past})}")
    print(f"  next 6 months: {len(fut)} (OI >= $10M: {sum(1 for e in fut if e['oi'] >= 10e6)})")
    by_m, by_c = {}, {}
    for e in past:
        k = _utc(e["ts"]).strftime("%Y-%m")
        by_m[k] = by_m.get(k, 0) + 1
        by_c[e["cat"]] = by_c.get(e["cat"], 0) + 1
    print("  per month: " + " ".join(f"{k}:{v}" for k, v in sorted(by_m.items())))
    print("  by category: " + " ".join(f"{k}:{v}" for k, v in sorted(by_c.items(), key=lambda x: -x[1])))
    print("  size buckets (% of max supply): " + " ".join(
        f"{a}-{b}%:{sum(1 for e in past if a <= e['pct'] < b)}" for a, b in ((0.5, 1), (1, 2), (2, 5), (5, 1e9))))
    print("  20 biggest past events (date, %, coin, category, OI now):")
    for e in sorted(past, key=lambda e: -e["pct"])[:20]:
        print(f"    {_utc(e['ts']).date()}  {e['pct']:6.2f}%  {e['base']:<10} {e['cat']:<12} ${e['oi']/1e6:.1f}M")
    print("  next 10 upcoming (date, %, coin, category, OI now):")
    for e in sorted(fut, key=lambda e: e["ts"])[:10]:
        print(f"    {_utc(e['ts']).date()}  {e['pct']:6.2f}%  {e['base']:<10} {e['cat']:<12} ${e['oi']/1e6:.1f}M")
    print(f"  saved {os.path.join(out, 'events.json')} ({len(out_rows)} events)")


def github():
    st, b, _, err = fetch("https://api.github.com/repos/DefiLlama/emissions-adapters")
    j = jload(b) if b else None
    if j:
        print(f"D github DefiLlama/emissions-adapters: exists, pushed {j.get('pushed_at')}, "
              f"size {j.get('size')} KB, language {j.get('language')}")
    else:
        print(f"D github DefiLlama/emissions-adapters: {err or st}")


def keyed():
    k = os.environ.get("CRYPTORANK_API_KEY")
    if not k:
        print("E CRYPTORANK_API_KEY not set: skipped")
        return
    st, b, _, err = fetch("https://api.cryptorank.io/v3/token-unlocks/upcoming", headers={"X-Api-Key": k})
    j = jload(b) if b else None
    print(f"E cryptorank upcoming: {err or st} {len(b or b'')} bytes")
    if j is not None:
        for line in shape(j, maxd=2)[:15]:
            print("    " + line)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default="/tmp/ul")
    ap.add_argument("--max-protocols", type=int, default=60)
    ap.add_argument("--cliff-pct", type=float, default=0.5)
    ap.add_argument("--rps", type=float, default=2.0)
    ap.add_argument("--index-only", action="store_true", help="skip parts B/C, read events from the index (part F)")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    t0 = time.time()
    perps = perp_universe()
    if not a.index_only:
        defillama(a.out, perps, a.max_protocols, a.cliff_pct, a.rps)
    index_events(a.out, perps, a.cliff_pct)
    github()
    keyed()
    print(f"done in {time.time() - t0:.0f} s")


if __name__ == "__main__":
    sys.exit(main())
