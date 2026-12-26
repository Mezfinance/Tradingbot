#!/usr/bin/env python3
"""12-26 Jerome ('the issue right now is Helius. let's add one of the backup accounts to the box'): read-only check of
which Helius key each box process runs on and whether Helius is refusing it. Never prints a key: each key shows as
a fingerprint (sha256 first 8 hex + length).

  A. keys in this shell's env (source ~/.shredenv first): HELIUS_MAIN_KEY, HELIUS_API_KEY, HELIUS_BACKUP_KEY, and the
     api-key inside RPC / WS_ENDPOINT / HELIUS_WS_URL / GRAD_SENDER_URL; plus HELIUS_API_KEY from ~/.bashrc
     (start_dip10.sh loads it from there).
  B. per running process (grad_arm, gradlive, gradclose, gradship, gradmarks, dipship, run_localshred, shredwatch):
     pid, start, which fingerprint sits in each of those variables of ITS env (/proc/<pid>/environ).
  C. per distinct key: getSlot, getBalance, getMultipleAccounts, getTransactionsForAddress (limit 1; the paid history
     method grad_rts / gradlive / gradmarks use), then a burst of --burst getSlot calls at once (rate-limit test).
     Prints HTTP status, JSON error code + message (key scrubbed) and ms. ~1+1+1+10+burst credits per key.
     Reading: 'max usage' / 'credits' in the message or HTTP 402/403 = account out of credits or plan limit;
     HTTP 429 / -32429 = rate limit (calls per second); 401 = bad key; timeouts = network / Helius outage.
  D. last --lines lines of the box logs: counts of 429 / rate limit / max usage / credits / 401 / 402 / 403 /
     timeout / HTTPError / URLError, and the newest matching line of each log (keys scrubbed).

usage: set -a; . ~/.shredenv; set +a; ~/sv/bin/python heliuscheck.py [--burst 20] [--lines 4000] [--no-calls]
"""
import concurrent.futures as cf
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
VARS = ("HELIUS_MAIN_KEY", "HELIUS_API_KEY", "HELIUS_BACKUP_KEY", "RPC", "WS_ENDPOINT", "HELIUS_WS_URL",
        "GRAD_SENDER_URL")
PROCS = ("grad_arm.py", "gradlive.py", "gradclose.py", "gradship.py", "gradmarks.py", "dipship.py",
         "run_localshred.py", "shredwatch.py")
LOGS = ("grad-ride.log", "gradlive.log", "gradclose.log", "gradship.log", "gradmarks.log", "dip-measure.log",
        "shredwatch.log")
PATTERNS = (("429", r"\b429\b|Too Many Requests"), ("rate limit", r"rate.?limit|-32429"),
            ("max usage", r"max usage|usage reached|exceeded.*(credit|limit)"), ("credits", r"credit"),
            ("401", r"\b401\b|Unauthorized|invalid api key"), ("402/403", r"\b40[23]\b|Forbidden|Payment"),
            ("timeout", r"timed? ?out|TimeoutError"), ("HTTPError", r"HTTPError"), ("URLError", r"URLError"))
SCRUB = [re.compile(r"(api-key=)[^&\s\"']+", re.I),
         re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)]
TEST_ADDR = "So11111111111111111111111111111111111111112"


def scrub(s):
    s = str(s)
    s = SCRUB[0].sub(r"\1***", s)
    return SCRUB[1].sub("***", s)


def key_of(var, val):
    if not val:
        return None
    if var.endswith("_KEY"):
        return val.strip()
    m = re.search(r"api-key=([^&\s\"']+)", val)
    return m.group(1) if m else None


def fp(k):
    return "%s(%d)" % (hashlib.sha256(k.encode()).hexdigest()[:8], len(k)) if k else "-"


def bashrc_key():
    try:
        for line in open(os.path.expanduser("~/.bashrc")):
            m = re.match(r"\s*(?:export\s+)?HELIUS_API_KEY=['\"]?([^'\"\s]+)", line)
            if m:
                k = m.group(1)
        return k  # noqa: F821 - last match wins (as start_dip10.sh's tail -n 1)
    except Exception:  # noqa: BLE001
        return None


def proc_envs():
    out = []
    for pid in sorted((int(p) for p in os.listdir("/proc") if p.isdigit())):
        try:
            cmd = open("/proc/%d/cmdline" % pid, "rb").read().split(b"\0")
            cmd = [c.decode(errors="replace") for c in cmd if c]
        except Exception:  # noqa: BLE001
            continue
        name = next((p for p in PROCS if any(c.endswith(p) for c in cmd)), None)
        if not name or pid == os.getpid():
            continue
        env = {}
        try:
            for kv in open("/proc/%d/environ" % pid, "rb").read().split(b"\0"):
                k, _, v = kv.decode(errors="replace").partition("=")
                if k in VARS:
                    env[k] = v
            st = os.stat("/proc/%d" % pid).st_mtime
        except Exception as e:  # noqa: BLE001
            env, st = {"_err": repr(e)[:60]}, 0
        args = " ".join(c for c in cmd[1:] if not c.startswith("/") or c.endswith(".py"))
        out.append((name, pid, st, env, scrub(args)[:90]))
    return out


def call(url, method, params, timeout=15):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read())
        ms = (time.time() - t0) * 1000
        if out.get("error"):
            e = out["error"]
            return {"http": 200, "ms": ms, "err": "%s %s" % (e.get("code"), scrub(e.get("message"))[:120])}
        return {"http": 200, "ms": ms, "ok": True}
    except urllib.error.HTTPError as e:
        try:
            txt = e.read().decode(errors="replace")
        except Exception:  # noqa: BLE001
            txt = ""
        return {"http": e.code, "ms": (time.time() - t0) * 1000, "err": scrub(txt)[:120] or e.reason}
    except Exception as e:  # noqa: BLE001
        return {"http": None, "ms": (time.time() - t0) * 1000, "err": scrub(type(e).__name__ + " " + str(e))[:120]}


def show(tag, r):
    print("    %-26s http %-4s %6.0f ms  %s" % (tag, r["http"], r["ms"], "OK" if r.get("ok") else r.get("err")))


def test_key(k, burst):
    url = "https://mainnet.helius-rpc.com/?api-key=" + k
    show("getSlot", call(url, "getSlot", [{"commitment": "processed"}]))
    show("getBalance", call(url, "getBalance", [TEST_ADDR]))
    show("getMultipleAccounts", call(url, "getMultipleAccounts", [[TEST_ADDR], {"encoding": "base64"}]))
    show("getTransactionsForAddress", call(url, "getTransactionsForAddress", [TEST_ADDR, {
        "transactionDetails": "signatures", "limit": 1}], timeout=30))
    if burst > 0:
        with cf.ThreadPoolExecutor(burst) as ex:
            rs = list(ex.map(lambda _: call(url, "getSlot", [{"commitment": "processed"}]), range(burst)))
        codes = {}
        for r in rs:
            c = "OK" if r.get("ok") else ("http %s" % r["http"] if r["http"] != 200 else r.get("err", "?")[:40])
            codes[c] = codes.get(c, 0) + 1
        print("    burst %d getSlot at once: %s  (median %.0f ms)" % (
            burst, ", ".join("%s %d" % kv for kv in sorted(codes.items())), sorted(r["ms"] for r in rs)[len(rs) // 2]))


def scan_logs(n):
    for name in LOGS:
        p = os.path.join(HERE, name)
        if not os.path.exists(p):
            continue
        try:
            with open(p, "rb") as fh:
                fh.seek(max(0, os.path.getsize(p) - n * 300))
                lines = fh.read().decode(errors="replace").splitlines()[-n:]
        except Exception as e:  # noqa: BLE001
            print("  %s: %s" % (name, e))
            continue
        cnt, last = {}, None
        for line in lines:
            hit = [t for t, rx in PATTERNS if re.search(rx, line, re.I)]
            for t in hit:
                cnt[t] = cnt.get(t, 0) + 1
            if hit:
                last = line
        age = time.time() - os.path.getmtime(p)
        print("  %-16s last write %5.0f s ago | %s" % (name, age, ", ".join("%s %d" % kv for kv in cnt.items())
                                                       or "no Helius error words"))
        if last:
            print("      newest: %s" % scrub(last)[:220])


def main(a):
    opt = lambda k, d: type(d)(a[a.index(k) + 1]) if k in a else d  # noqa: E731
    burst, n = opt("--burst", 20), opt("--lines", 4000)
    names = {}
    print("== A. keys in this shell (source ~/.shredenv first)")
    for v in VARS:
        k = key_of(v, os.environ.get(v))
        if k:
            names.setdefault(k, []).append(v)
        print("  %-18s %s" % (v, fp(k) if k else ("set, no api-key in it" if os.environ.get(v) else "unset")))
    bk = bashrc_key()
    if bk:
        names.setdefault(bk, []).append("~/.bashrc HELIUS_API_KEY")
    print("  %-18s %s" % ("~/.bashrc API_KEY", fp(bk)))
    print("\n== B. keys each running process holds")
    procs = proc_envs()
    if not procs:
        print("  none of %s running" % ", ".join(PROCS))
    for name, pid, st, env, args in procs:
        print("  %-17s pid %-7s up since %s UTC  %s" % (name, pid, time.strftime("%m-%d %H:%M", time.gmtime(st)), args))
        for v in VARS:
            k = key_of(v, env.get(v))
            if k:
                names.setdefault(k, []).append("%s:%s" % (name, v))
                print("      %-18s %s" % (v, fp(k)))
            elif env.get(v):
                print("      %-18s set, no api-key in it" % v)
        if env.get("_err"):
            print("      env unreadable: %s" % env["_err"])
    if "--no-calls" not in a:
        print("\n== C. Helius answers per key")
        for k, where in names.items():
            print("  key %s  (in: %s)" % (fp(k), ", ".join(sorted(set(where)))[:200]))
            test_key(k, burst)
    print("\n== D. Helius error words in the last %d lines of each log" % n)
    scan_logs(n)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
