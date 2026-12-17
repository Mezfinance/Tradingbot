"""Graduation snipe: who carries the COMPLETING buy, and would the big bundled buy still land if WE complete?
(Jerome 12-17, after gradcomplete: the whole gain sits in pools where the big first buy rode the migration's own
Jito bundle; 84 of 199 pools were 'bundle lookup error'.)

FREE (bundles.jito.wtf public API, no RPC key). Reads grtiming.jsonl (gradcheck --timing --jito rows), and for every
pool:
  * retries the migration / first-buy bundle lookups that errored before (slow pace + retries),
  * looks up the bundle of the tx that COMPLETED the bonding curve (done_sig, never looked up before).
Rows are saved to OUT as they come (resumes; a rerun skips finished pools).

Then it prints, per class of the first buy:
  * completion tx in the SAME bundle as the migration (and the big buy): if we complete first, that bundle's curve
    buy fails (curve already complete) and Jito drops the whole bundle -> the big buy never lands behind us;
  * completion tx OUTSIDE the migration bundle (separate tx, earlier slot or same slot): the rival's bundle is
    [migrate + big buy] only; MigrateV2 on an already-migrated curve returns success (no-op, 12-17 box selftest),
    so that bundle can still land after our completion + crank and the big buy lands BEHIND us;
  * who paid the completion (cranker / big buyer / someone else), completion -> migration lag in slots.

  python3 research/creationbuy/bundlefix.py --timing grc/grtiming.jsonl --out grc/grbundles.jsonl
"""
import argparse
import json
import os
import time
import urllib.error
import urllib.request

API = "https://bundles.jito.wtf/api/v1/bundles/transaction/"


def lookup(sig, pace, tries=4):
    """Bundle id of a tx, None if Jito has no bundle for it, 'err ...' after `tries` failures."""
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(API + sig, headers={"User-Agent": "research-client"})
            with urllib.request.urlopen(req, timeout=15) as f:
                d = json.loads(f.read() or b"null")
            time.sleep(pace)
            if isinstance(d, list) and d:
                return d[0].get("bundle_id")
            return None
        except urllib.error.HTTPError as e:  # noqa: PERF203
            last = f"err HTTP {e.code}"
            if e.code == 404:  # no bundle for this tx
                time.sleep(pace)
                return None
        except Exception as e:  # noqa: BLE001
            last = f"err {type(e).__name__}"
        time.sleep(pace * (3 ** (k + 1)))
    return last


def is_err(v):
    return isinstance(v, str) and v.startswith("err")


def load(path):
    out = {}
    if path and os.path.exists(path):
        for line in open(path):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("pool"):
                out[r["pool"]] = r
    return out


def fetch(timing, out, pace):
    done = load(out)
    def needs(p):
        d = done.get(p)
        return d is None or any(is_err(d.get(k)) for k in ("mig_bundle", "big_bundle", "done_bundle"))
    todo = [done.get(p, r) for p, r in timing.items() if r.get("mig_sig") and needs(p)]
    print(f"{len(todo)} pools to look up, {len(done)} saved in {out}", flush=True)
    errs = {}
    for j, r in enumerate(todo):
        rec = dict(r)
        for key, sk in (("mig_bundle", "mig_sig"), ("big_bundle", "big_sig")):
            if rec.get(sk) and (key not in rec or is_err(rec.get(key))):
                rec[key] = lookup(rec[sk], pace)
        if rec.get("done_sig") and ("done_bundle" not in rec or is_err(rec.get("done_bundle"))):
            rec["done_bundle"] = lookup(rec["done_sig"], pace)
        rec.setdefault("done_bundle", None)
        for key in ("mig_bundle", "big_bundle", "done_bundle"):
            if is_err(rec.get(key)):
                errs[rec[key]] = errs.get(rec[key], 0) + 1
        with open(out, "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())
        done[r["pool"]] = rec
        if (j + 1) % 20 == 0:
            print(f"  {j + 1}/{len(todo)}  lookup errors so far {errs}", flush=True)
    if errs:
        print(f"lookup errors still left: {errs} (rerun the same command to retry them)")
    return done


def report(rows):
    rows = [r for r in rows.values() if r.get("mig_sig")]
    print(f"\n=== WHO CARRIES THE COMPLETING BUY ({len(rows)} pools with a migration)")
    groups = {}
    for r in rows:
        mb, bb, db = r.get("mig_bundle"), r.get("big_bundle"), r.get("done_bundle")
        if not r.get("big_sig"):
            k = "no first buy"
        elif any(is_err(x) for x in (mb, bb)):
            k = "big buy: lookup error"
        elif mb and mb == bb:
            k = "big buy SAME bundle as migration"
        else:
            k = "big buy own bundle / none"
        if r.get("done_sig") == r.get("mig_sig"):
            d = "completion IN the migration tx"
        elif is_err(db) or (not r.get("done_sig")):
            d = "completion: lookup error / unknown"
        elif db and db == mb:
            d = "completion SAME bundle as migration"
        elif db:
            d = "completion in ANOTHER bundle"
        else:
            d = "completion not in a bundle"
        groups.setdefault(k, []).append((d, r))
    for k in ("big buy SAME bundle as migration", "big buy own bundle / none", "big buy: lookup error",
              "no first buy"):
        g = groups.get(k, [])
        if not g:
            continue
        print(f"\n  [{k}] n {len(g)}")
        sub = {}
        for d, r in g:
            sub.setdefault(d, []).append(r)
        for d, rs in sorted(sub.items(), key=lambda x: -len(x[1])):
            lag0 = sum(1 for r in rs if r.get("lag") == 0)
            pc = sum(1 for r in rs if r.get("done_payer") and r.get("done_payer") == r.get("cranker"))
            pb = sum(1 for r in rs if r.get("done_payer") and r.get("done_payer") == r.get("buyer"))
            print(f"    {d:38s} {len(rs):4d}   lag 0 slots {lag0:3d}   paid by cranker {pc:3d}"
                  f"   by big buyer {pb:3d}")
    print("\n  Reading: 'completion SAME bundle as migration' / 'IN the migration tx' = if we complete first,"
          " that bundle's curve buy fails and the big buy does NOT land behind us (bag ~ opening reserves)."
          "\n  'completion in ANOTHER bundle' / 'not in a bundle' = the rival's [migrate + buy] bundle can still"
          " land after us (MigrateV2 no-op success), so the big buy may follow our completion.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--timing", required=True, help="grtiming.jsonl (gradcheck --timing --jito)")
    ap.add_argument("--out", required=True, help="rows saved here as they come (resumes)")
    ap.add_argument("--pace", type=float, default=1.5, help="seconds between Jito API calls")
    ap.add_argument("--report-only", action="store_true")
    a = ap.parse_args()
    timing = load(a.timing)
    rows = load(a.out) if a.report_only else fetch(timing, a.out, a.pace)
    report(rows)


if __name__ == "__main__":
    main()
