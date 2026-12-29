#!/usr/bin/env python3
"""mainswitch.py (12-27, Jerome: 'I've enabled autoscaling for the main helius account, let's switch things back to
normal as the backup key and this way of doing things isn't working').

Moves box processes from the Helius BACKUP key back to the MAIN key. Never prints a key: each key shows as a
fingerprint (sha256 first 8 hex + length) and a role (main / backup / other).

  check     (read-only, ~40 + burst credits on the main key)
            A. keys in this shell (source ~/.shredenv first): HELIUS_MAIN_KEY must be set and differ from
               HELIUS_BACKUP_KEY; RPC / WS_ENDPOINT / HELIUS_API_KEY / HELIUS_WS_URL / GRAD_SENDER_URL roles.
            B. the MAIN key over HTTP: getSlot, getBalance, getMultipleAccounts, getTransactionsForAddress (limit 1,
               signatures), getProgramAccounts-free; over WS: slotSubscribe on wss://mainnet.helius-rpc.com, waits for
               one slot push. Any 401 / 402 / 403 / 'max usage' / 'credits' / no WS push = FAIL.
            C. rate probe: --burst getSlot calls at once (default 60) and --hburst getTransactionsForAddress calls at
               once (default 12): how many came back 429 -> which plan limit the key sits on (Helius docs 12-27:
               RPC 10 / 50 / 200 / 500 req/s on Free / Developer / Business / Professional; sendTransaction on the RPC
               1 / 5 / 50 / 100 per s; getProgramAccounts 5 / 25 / 50 / 75 per s).
            D. per running process (grad_arm, gradlive, gradclose, gradmarks, gradship, run_localshred, shredwatch,
               dipship): which key role sits in each key variable of ITS env, and whether it needs a restart. Writes a
               key-free settings snapshot per process (mainswitch-<name>.json: cmdline, cwd, log, non-key env) so a
               stopped process can be started again with --settings.
            Last line 'MAINKEY OK ...' (exit 0) or 'MAINKEY FAIL ...' (exit 2).

  restart NAME [--set K=V ...] [--settings mainswitch-NAME.json] [--go]   NAME = grad_arm | gradlive | gradmarks
            12-29: prints every GRAD_* / CONFIRM setting + cmd flags it starts with, ride / bundle trader armed or
            not, and (grad_arm) the wallet balance vs a full-cap buy; an armed ride start refuses on a short wallet
            unless --low-ok.
            Runs check first and refuses on FAIL. Takes the RUNNING process's cmdline, cwd, stdout log and env (or the
            snapshot with --settings when it is stopped), replaces every Helius key that isn't the main key (in
            HELIUS_MAIN_KEY / HELIUS_API_KEY and the api-key inside RPC / WS_ENDPOINT / HELIUS_WS_URL /
            GRAD_SENDER_URL, helius-rpc.com hosts only) with the main key, applies --set (GRAD_* / GL_* names only, no
            KEY / URL / RPC names), prints every non-key difference, and only with --go: kills the pid, waits for it
            to exit (30 s), starts the same cmdline with the new env (log appended), then prints the start lines.
            grad_arm extra guards: grad_arm.py md5 must match --md5 (default 9bf2b32d), grad_rts.py --rts-md5
            (default a41fc725); running = grad-trade-open.json must say open false with t under 5 s old; stopped =
            the sniper wallet must hold no token balance (else refuse unless --bags-ok).

usage (in /root/ls/prev2):
  set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u mainswitch.py check
  set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u mainswitch.py restart grad_arm --set GRAD_RTS_RPS=10 [--go]
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
KEYVARS = ("HELIUS_MAIN_KEY", "HELIUS_API_KEY", "HELIUS_BACKUP_KEY", "RPC", "WS_ENDPOINT", "HELIUS_WS_URL",
           "GRAD_SENDER_URL")
SECRETISH = re.compile(r"KEY|SECRET|TOKEN|URL|RPC|PASS|ENDPOINT", re.I)
RATE_NAMES = ("GRAD_RPC_RPS", "GRAD_RPC_BURST")   # 12-27: rate settings whose name holds "RPC" (numbers, not keys)


def secretish(k):
    """True for env names that may hold a key / url (never printed, never --set)."""
    return k not in RATE_NAMES and bool(SECRETISH.search(k))
PROCS = ("grad_arm.py", "gradlive.py", "gradclose.py", "gradmarks.py", "gradship.py", "run_localshred.py",
         "shredwatch.py", "dipship.py")
RESTARTABLE = ("grad_arm", "gradlive", "gradmarks", "gradclose")
HTTP_BASE = "https://mainnet.helius-rpc.com/?api-key="
WS_BASE = "wss://mainnet.helius-rpc.com/?api-key="
APIKEY = re.compile(r"(api-key=)([^&\s\"']+)", re.I)
TEST_ADDR = "So11111111111111111111111111111111111111112"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def fp(k):
    return ("%s/%d" % (hashlib.sha256(k.encode()).hexdigest()[:8], len(k))) if k else "-"


def scrub(s):
    s = APIKEY.sub(r"\1***", str(s))
    return re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "***", s, flags=re.I)


def key_in(var, val):
    if not val:
        return None
    if var.endswith("_KEY"):
        return val.strip()
    m = APIKEY.search(val)
    return m.group(2) if m else None


def role(k, main, backup):
    if not k:
        return "-"
    if k == main:
        return "main"
    if backup and k == backup:
        return "backup"
    return "other(%s)" % fp(k)


def b58(b):
    n = int.from_bytes(b, "big")
    s = ""
    while n:
        n, r = divmod(n, 58)
        s = B58[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


# -- HTTP / WS ------------------------------------------------------------------------------------------------------
def call(url, method, params, timeout=15):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode(errors="ignore")
            st = r.status
    except urllib.error.HTTPError as e:
        txt, st = e.read().decode(errors="ignore"), e.code
    except Exception as e:  # noqa: BLE001
        return {"status": None, "err": scrub(repr(e))[:160], "ms": int((time.time() - t0) * 1000)}
    out = {"status": st, "ms": int((time.time() - t0) * 1000)}
    try:
        j = json.loads(txt)
        if isinstance(j, dict) and j.get("error"):
            out["err"] = scrub(json.dumps(j["error"]))[:200]
        elif isinstance(j, dict):
            out["ok"] = True
    except ValueError:
        out["err"] = scrub(txt)[:200]
    return out


BAD = re.compile(r"max usage|usage reached|credit|exceeded|unauthori|invalid api key|forbidden|payment", re.I)


def bad(r):
    return r.get("status") in (401, 402, 403) or bool(BAD.search(r.get("err") or ""))


def ws_check(key, wait=12):
    url = WS_BASE + key
    try:
        try:
            import websocket
            ws = websocket.create_connection(url, timeout=10)
            recv = lambda: ws.recv()                     # noqa: E731
        except ImportError:
            from websockets.sync.client import connect
            ws = connect(url, open_timeout=10, max_size=None)
            recv = lambda: ws.recv(timeout=wait)         # noqa: E731
        t0 = time.time()
        ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "slotSubscribe"}))
        sub = None
        while time.time() - t0 < wait:
            m = json.loads(recv())
            if m.get("id") == 1:
                if m.get("error"):
                    return False, "subscribe error " + scrub(json.dumps(m["error"]))[:150]
                sub = m.get("result")
            elif m.get("method") == "slotNotification":
                slot = m["params"]["result"]["slot"]
                try:
                    ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "slotUnsubscribe", "params": [sub]}))
                    ws.close()
                except Exception:  # noqa: BLE001
                    pass
                return True, "slot push %s after %.2f s" % (slot, time.time() - t0)
        return False, "no slot push in %d s" % wait
    except Exception as e:  # noqa: BLE001
        return False, scrub(repr(e))[:200]


def burst(url, method, params, n):
    with cf.ThreadPoolExecutor(n) as ex:
        rs = list(ex.map(lambda _: call(url, method, params, timeout=20), range(n)))
    st = {}
    for r in rs:
        e = r.get("err") or ""
        if r.get("status") == 429 or "-32005" in e or "-32429" in e or "oo many" in e:
            k = 429
        elif e:
            k = "err %s" % r.get("status")
        else:
            k = r.get("status")
        st[k] = st.get(k, 0) + 1
    return st, rs


# -- processes ------------------------------------------------------------------------------------------------------
def procs():
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmd = open("/proc/%s/cmdline" % pid, "rb").read().split(b"\0")
        except OSError:
            continue
        cmd = [c.decode(errors="ignore") for c in cmd if c]
        if not cmd or "python" not in os.path.basename(cmd[0]):
            continue
        name = next((os.path.basename(c)[:-3] for c in cmd[1:3] if os.path.basename(c) in PROCS), None)
        if not name or "mainswitch" in " ".join(cmd):
            continue
        try:
            raw = open("/proc/%s/environ" % pid, "rb").read().split(b"\0")
            env = dict(x.decode(errors="ignore").split("=", 1) for x in raw if b"=" in x)
            cwd = os.readlink("/proc/%s/cwd" % pid)
            log = os.readlink("/proc/%s/fd/1" % pid)
        except OSError:
            continue
        out.append({"pid": int(pid), "name": name, "cmd": cmd, "env": env, "cwd": cwd, "log": log})
    return out


def snapshot(p):
    keep = {k: v for k, v in p["env"].items() if not secretish(k)}
    return {"name": p["name"], "cmd": p["cmd"], "cwd": p["cwd"], "log": p["log"], "env": keep, "t": time.time()}


def snap_path(name):
    return os.path.join(HERE, "mainswitch-%s.json" % name)


def save_snapshot(p):
    tmp = snap_path(p["name"]) + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(snapshot(p), fh)
    os.replace(tmp, snap_path(p["name"]))


def switch_env(env, main, set_=None, force_vars=()):
    """New env: every Helius key that isn't main -> main (HELIUS_MAIN_KEY / HELIUS_API_KEY values, api-key inside
    helius-rpc.com urls); HELIUS_BACKUP_KEY itself left as is. force_vars: set even if absent."""
    new = dict(env)
    for v in ("HELIUS_MAIN_KEY", "HELIUS_API_KEY"):
        if v in new or v in force_vars:
            new[v] = main
    for v in ("RPC", "WS_ENDPOINT", "HELIUS_WS_URL", "GRAD_SENDER_URL"):
        val = new.get(v)
        if val and "helius-rpc.com" in val and APIKEY.search(val):
            new[v] = APIKEY.sub(lambda m: m.group(1) + main, val)
    for k, val in (set_ or {}).items():
        new[k] = val
    return new


# -- check ----------------------------------------------------------------------------------------------------------
def check(a):
    E = os.environ
    main, backup = (E.get("HELIUS_MAIN_KEY") or "").strip(), (E.get("HELIUS_BACKUP_KEY") or "").strip()
    fails = []
    print("== A. keys in this shell (source ~/.shredenv first)")
    if not main:
        fails.append("HELIUS_MAIN_KEY not set (run: set -a; . ~/.shredenv; set +a)")
    for v in KEYVARS:
        k = key_in(v, E.get(v))
        print("  %-17s %-10s %s" % (v, role(k, main, backup) if v != "HELIUS_MAIN_KEY" else "main", fp(k)))
    if main and backup and main == backup:
        fails.append("HELIUS_MAIN_KEY equals HELIUS_BACKUP_KEY in ~/.shredenv (main was overwritten)")
    plan = "?"
    if main and not fails:
        url = HTTP_BASE + main
        print("== B. main key over HTTP")
        tests = (("getSlot", []), ("getBalance", [TEST_ADDR]),
                 ("getMultipleAccounts", [[TEST_ADDR], {"encoding": "base64", "dataSlice": {"offset": 0, "length": 8}}]),
                 ("getTransactionsForAddress", [TEST_ADDR, {"transactionDetails": "signatures", "limit": 1}]))
        for m, prm in tests:
            r = call(url, m, prm)
            print("  %-26s status %s %s ms %s" % (m, r.get("status"), r.get("ms"), "ok" if r.get("ok") else r.get("err")))
            if bad(r) or not r.get("ok"):
                fails.append("%s: %s %s" % (m, r.get("status"), r.get("err")))
        print("== B. main key over WS")
        ok, msg = ws_check(main)
        print("  slotSubscribe: %s" % msg)
        if not ok:
            fails.append("WS: " + msg)
        if not fails and a.burst:
            print("== C. rate probe (%d getSlot at once, %d getTransactionsForAddress at once)" % (a.burst, a.hburst))
            st, rs = burst(url, "getSlot", [], a.burst)
            print("  getSlot x%d: %s | max ms %s" % (a.burst, st, max(r.get("ms") or 0 for r in rs)))
            n429 = st.get(429, 0)
            plan = ("Free-like (10/s)" if n429 >= a.burst * 0.6 else "Developer-like (50/s)" if n429 > 0 else
                    ">= %d/s (Business or above, or burst allowance)" % a.burst)
            time.sleep(1.5)
            if a.hburst:
                st2, rs2 = burst(url, "getTransactionsForAddress",
                                 [TEST_ADDR, {"transactionDetails": "signatures", "limit": 1}], a.hburst)
                print("  getTransactionsForAddress x%d: %s | max ms %s" % (a.hburst, st2,
                                                                       max(r.get("ms") or 0 for r in rs2)))
                if any(bad(r) for r in rs + rs2):
                    fails.append("credit / plan refusal during the burst")
            print("  plan read: %s" % plan)
    print("== D. running processes (key role per variable; restart = holds a non-main Helius key)")
    for p in sorted(procs(), key=lambda x: x["name"]):
        roles = {v: role(key_in(v, p["env"].get(v)), main, backup) for v in KEYVARS if p["env"].get(v)}
        nonmain = [v for v, r in roles.items() if r not in ("main", "-") and v != "HELIUS_BACKUP_KEY"]
        up = subprocess.getoutput("ps -o etimes= -p %d" % p["pid"]).strip() or "?"
        print("  %-14s pid %-8d up ~%ss | %s" % (p["name"], p["pid"], up,
                                                  " ".join("%s=%s" % kv for kv in roles.items()) or "no key vars"))
        flags = [x for x in p["cmd"] if x in ("--fire", "--arm")]
        if p["name"] == "run_localshred":
            print("      cmd flags %s (measure only = no --fire)" % (flags or "none"))
        print("      -> %s" % ("RESTART to move to main" if nonmain else "ok, no restart needed"))
        if p["name"] in RESTARTABLE:
            g = {k: v for k, v in p["env"].items() if k.startswith(("GRAD_", "GL_", "CONFIRM"))
                 and not secretish(k)}
            print("      settings: %s" % " ".join("%s=%s" % kv for kv in sorted(g.items())))
        try:
            save_snapshot(p)
        except OSError as e:
            print("      snapshot not saved: %s" % e)
    if fails:
        print("MAINKEY FAIL: " + " | ".join(fails))
        return 2
    print("MAINKEY OK main %s | plan %s" % (fp(main), plan))
    return 0


# -- restart --------------------------------------------------------------------------------------------------------
def md5(path):
    try:
        return hashlib.md5(open(path, "rb").read()).hexdigest()[:8]
    except OSError:
        return None


def token_balances(main, owner):
    tot = []
    for prog in ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"):
        r = None
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner",
                           "params": [owner, {"programId": prog}, {"encoding": "jsonParsed"}]}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(HTTP_BASE + main, body,
                                                               {"Content-Type": "application/json"}), timeout=20) as h:
                r = json.loads(h.read())
        except Exception as e:  # noqa: BLE001
            raise RuntimeError("token balance read failed: %s" % scrub(repr(e))[:120])
        for acc in (r.get("result") or {}).get("value") or []:
            info = acc["account"]["data"]["parsed"]["info"]
            amt = int(info["tokenAmount"]["amount"])
            if amt > 0:
                tot.append((info["mint"], amt))
    return tot


def restart(a):
    if a.name not in RESTARTABLE:
        print("REFUSED: restart is for %s only" % ", ".join(RESTARTABLE))
        return 2
    sets = {}
    for kv in a.set or []:
        k, _, v = kv.partition("=")
        if not k.startswith(("GRAD_", "GL_")) or secretish(k) or not _ or not re.fullmatch(r"[0-9A-Za-z_.,:-]*", v):
            print("REFUSED: --set %s (GRAD_* / GL_* names only, plain values; no KEY / URL / RPC names except GRAD_RPC_RPS / GRAD_RPC_BURST)" % k)
            return 2
        sets[k] = v
    if check(a) != 0:
        print("REFUSED: main key check failed, nothing touched")
        return 2
    main = os.environ["HELIUS_MAIN_KEY"].strip()
    backup = (os.environ.get("HELIUS_BACKUP_KEY") or "").strip()
    run = [p for p in procs() if p["name"] == a.name]
    if len(run) > 1:
        print("REFUSED: %d %s processes running (pids %s): stop the extras first" % (
            len(run), a.name, " ".join(str(p["pid"]) for p in run)))
        return 2
    p = run[0] if run else None
    if p is None:
        if not a.settings or not os.path.exists(a.settings):
            print("REFUSED: %s is not running and no --settings snapshot given (mainswitch-%s.json is written by "
                  "check while it runs)" % (a.name, a.name))
            return 2
        s = json.load(open(a.settings))
        base = {k: v for k, v in os.environ.items()}
        base.update(s["env"])
        p = {"pid": None, "name": a.name, "cmd": s["cmd"], "cwd": s["cwd"], "log": s["log"], "env": base}
        print("== %s is STOPPED: starting from snapshot %s (written %s UTC)" % (
            a.name, a.settings, time.strftime("%m-%d %H:%M", time.gmtime(s.get("t", 0)))))
    print("== restart %s (pid %s) cwd %s log %s" % (a.name, p["pid"], p["cwd"], p["log"]))
    print("   cmd: %s" % " ".join(p["cmd"][1:]))
    if a.name == "grad_arm":
        m1, m2 = md5(os.path.join(p["cwd"], "grad_arm.py")), md5(os.path.join(p["cwd"], "grad_rts.py"))
        print("   grad_arm.py md5 %s (want %s) | grad_rts.py md5 %s (want %s)" % (m1, a.md5, m2, a.rts_md5))
        if m1 != a.md5 or m2 != a.rts_md5:
            print("REFUSED: copy the right files first")
            return 2
        if p["pid"]:
            try:
                fl = json.load(open(os.path.join(p["cwd"], "grad-trade-open.json")))
            except (OSError, ValueError) as e:
                print("REFUSED: grad-trade-open.json unreadable (%s)" % e)
                return 2
            age = time.time() - float(fl.get("t") or 0)
            print("   trade flag: open %s, t %.1f s old" % (fl.get("open"), age))
            if fl.get("open") or age > 5:
                print("REFUSED: a trade is open or the flag is stale (> 5 s): wait and run again")
                return 2
        else:
            kpath = p["env"].get("GRAD_KEY", "/root/grad_key.json")
            owner = b58(bytes(json.load(open(kpath)))[32:64])
            bags = token_balances(main, owner)
            print("   sniper stopped: wallet %s.. holds %d token balance(s)%s" % (
                owner[:8], len(bags), "" if not bags else ": " + ", ".join("%s.. %d" % (m[:8], n) for m, n in bags[:8])))
            if bags and not a.bags_ok:
                print("REFUSED: tokens in the wallet (an open bag?) -- sell / check first, or --bags-ok if they "
                      "are dust / spam")
                return 2
    force = ("HELIUS_API_KEY",) if a.name in ("grad_arm", "gradlive", "gradclose") else ()
    new = switch_env(p["env"], main, sets, force_vars=force)
    print("== key variables (old -> new)")
    for v in KEYVARS:
        o, n = key_in(v, p["env"].get(v)), key_in(v, new.get(v))
        if o or n:
            print("   %-17s %s -> %s" % (v, role(o, main, backup), role(n, main, backup)))
    diff = [(k, p["env"].get(k), new.get(k)) for k in sorted(set(p["env"]) | set(new))
            if not secretish(k) and p["env"].get(k) != new.get(k)]
    print("== other env changes: %s" % (" ".join("%s %s -> %s" % d for d in diff) or "none (trading settings kept)"))
    # 12-29: print every setting it will start with (a stopped start takes them from the snapshot, so nothing hides)
    flags = [x for x in p["cmd"] if x.startswith("--")]
    show = sorted((k, v) for k, v in new.items() if k.startswith(("GRAD_", "GL_", "CONFIRM")) and not secretish(k))
    print("== starts with: cmd flags %s | %s" % (" ".join(flags) or "none", " ".join("%s=%s" % kv for kv in show)))
    if a.name == "grad_arm":
        armed = "--fire" in p["cmd"] and new.get("CONFIRM") == "1"
        ride = new.get("GRAD_RIDE_FIRE", "1") == "1"
        crew = new.get("GRAD_CREW", "0") == "1" and new.get("GRAD_CREW_FIRE", "0") == "1"
        print("   ride %s | bundle trader %s" % ("ARMED" if armed and ride else "measure / dry",
                                                 "ARMED" if armed and crew else "measure / off"))
        try:
            kpath = new.get("GRAD_KEY", "/root/grad_key.json")
            owner = b58(bytes(json.load(open(kpath)))[32:64])
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getBalance",
                               "params": [owner, {"commitment": "confirmed"}]}).encode()
            with urllib.request.urlopen(urllib.request.Request(HTTP_BASE + main, body,
                                                               {"Content-Type": "application/json"}), timeout=20) as h:
                bal = int(json.loads(h.read())["result"]["value"]) / 1e9
        except Exception as e:  # noqa: BLE001
            print("REFUSED: wallet balance read failed: %s" % scrub(repr(e))[:120])
            return 2
        cap = float(new.get("GRAD_COMPLETE_MAX_SOL", "5.0"))
        hr = float(new.get("GRAD_RIDE_HEADROOM_PCT", "10")) / 100
        slip = float(new.get("GRAD_COMPLETE_SLIP_BPS", "500")) / 1e4
        need = cap * (1 + hr) * 1.0125 * (1 + slip) + float(new.get("GRAD_RESERVE_SOL", "0.01")) + 0.05
        print("   wallet %s holds %.4f SOL | a full-cap ride buy needs ~%.2f SOL (cap %.2f + headroom %.0f%% + fee "
              "+ slip %.0f bps + reserve + tx costs); short = that buy is skipped, no tx" % (
                  owner, bal, need, cap, hr * 100, slip * 1e4))
        if a.go and armed and ride and bal < need and not a.low_ok:
            print("REFUSED: fund the wallet to >= %.2f SOL first (or --low-ok to start anyway)" % need)
            return 2
    if not a.go:
        print("DRY RUN: nothing touched. Add --go to restart.")
        return 0
    if p["pid"]:
        os.kill(p["pid"], signal.SIGTERM)
        t0 = time.time()
        while os.path.exists("/proc/%d" % p["pid"]) and time.time() - t0 < 30:
            time.sleep(0.5)
        if os.path.exists("/proc/%d" % p["pid"]):
            print("REFUSED: pid %d still alive 30 s after SIGTERM; not starting a second copy" % p["pid"])
            return 2
        print("   old pid %d exited after %.1f s" % (p["pid"], time.time() - t0))
    with open(p["log"], "ab") as lg:
        np_ = subprocess.Popen(p["cmd"], cwd=p["cwd"], env=new, stdout=lg, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, start_new_session=True)
    print("   started pid %d; waiting 25 s for its start lines" % np_.pid)
    time.sleep(25)
    alive = np_.poll() is None
    try:
        tail = open(p["log"], errors="ignore").read()[-40000:].splitlines()
    except OSError:
        tail = []
    pat = re.compile(r"RTS CHECKS|RPC gate|RIDE|CREW GATES|Traceback|Error|error", re.I)
    for ln in [x for x in tail if pat.search(x)][-14:]:
        print("   log: " + scrub(ln)[:220])
    print("RESTART %s: pid %d %s" % ("OK" if alive else "FAILED", np_.pid, "running" if alive else "exited"))
    return 0 if alive else 2


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("check", "restart"):
        s = sub.add_parser(n)
        s.add_argument("--burst", type=int, default=60)
        s.add_argument("--hburst", type=int, default=12)
        if n == "restart":
            s.add_argument("name")
            s.add_argument("--set", action="append")
            s.add_argument("--settings")
            s.add_argument("--md5", default="9bf2b32d")
            s.add_argument("--rts-md5", default="a41fc725")
            s.add_argument("--bags-ok", action="store_true")
            s.add_argument("--low-ok", action="store_true")
            s.add_argument("--go", action="store_true")
    a = ap.parse_args()
    if a.cmd == "restart":
        a.burst = 0              # the rate probe ran in check; no burst right before a live restart
    sys.exit(check(a) if a.cmd == "check" else restart(a))


if __name__ == "__main__":
    main()
