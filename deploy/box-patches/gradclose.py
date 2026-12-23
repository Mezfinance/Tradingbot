#!/usr/bin/env python3
"""gradclose.py (12-18, Jerome: "you need to give me a close button on the dashboard").

Box worker behind the Grad sniper tab's Close button. The dashboard can't reach the box, so a close is a request:
the signed-in page queues it on supermeme (typed confirm CLOSE, only for a mint the live card shows as an open bag),
and this worker polls supermeme every POLL_S for pending requests (box token, same as gradship / gradlive), then for
each request ONCE:

  1. refuses it if older than MAX_AGE_S (never sells late) or already handled (checkpoint file, survives a restart),
  2. refuses it if the sniper wallet holds none of that mint (Helius getTokenAccountsByOwner, mint filter),
  3. reports 'running', runs the sniper's own sell: `grad_arm.py sellbag MINT --apply` (e74d26c, md5 a0a88ac8) from
     /root/ls/prev2 with the RUNNING grad_arm.py's own environment (key, RPC, CONFIRM; copied from /proc, never
     printed or logged), else this process's env + CONFIRM=1; timeout SELL_TIMEOUT_S,
  4. posts 'done' / 'failed' with the exit code, the output tail and, if the command's last stdout line is JSON,
     its sig / sol_out / where.

12-23 also syncs the per-coin block list (Block button): every BLOCK_POLL_S it posts grad-blocks.json + grad_arm's
heartbeat (grad-blocks.active.json) and applies each queued block / unblock once via grad_blocks.apply (own thread).

It never buys, never transfers, never touches grad_arm.py; the only sniper file it writes is grad-blocks.json. One copy (flock /tmp/gradclose.lock).

    cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; nohup ~/sv/bin/python -u gradclose.py run > gradclose.log 2>&1 & echo started
    ~/sv/bin/python -u gradclose.py check          # token, wallet, sellbag present, one poll; sells nothing
(--wallet ADDR defaults to the running gradship.py's --wallet; --url defaults to https://supermeme.fly.dev)
"""
import fcntl
import glob
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.request

POLL_S = 1.0
MAX_AGE_S = 120.0
SELL_TIMEOUT_S = 120
DONE_FILE = "grad-closes.jsonl"
SELL_CMD = "{py} -u grad_arm.py sellbag {mint} --apply"   # sells only with --apply AND CONFIRM=1 (e74d26c)
URL = "https://supermeme.fly.dev"
B58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


# -- pure helpers (tested) ------------------------------------------------------------------------------------------
def load_done(path):
    done = set()
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    done.add(json.loads(line)["id"])
                except (ValueError, KeyError, TypeError):
                    pass
    except OSError:
        pass
    return done


def last_json(out):
    """The command's last stdout line if it is a JSON object, else {}."""
    for line in reversed((out or "").strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            v = json.loads(line)
        except ValueError:
            return {}
        return v if isinstance(v, dict) else {}
    return {}


def check_request(req, now, done, held):
    """None = go, else why refused. held(mint) -> raw token amount in the sniper wallet (None = read failed)."""
    mint = req.get("mint")
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44 or not set(mint) <= B58:
        return "bad mint"
    if req.get("id") in done:
        return "already handled"
    if now - float(req.get("t") or 0) > MAX_AGE_S:
        return "request older than %.0f s" % MAX_AGE_S
    amt = held(mint)
    if amt is None:
        return "could not read the wallet's balance"
    if amt <= 0:
        return "the sniper wallet holds none of this mint"
    return None


def result_from(rc, out):
    j = last_json(out)
    # sellbag: exit 0 + {"ok": true, "sig", ...} only when a sell landed and the balance reads 0; a dry run
    # ({"dry": true}) or no JSON at all never counts as done
    ok = rc == 0 and j.get("ok") is True and not j.get("dry")
    res = {"state": "done" if ok else "failed", "rc": rc, "out": (out or "")[-3000:]}
    for k in ("sig", "sol_out", "where", "msg", "left", "sold_by"):
        if k in j:
            res[k] = j[k]
    if "msg" not in res:
        res["msg"] = j.get("error") or ("dry run: nothing sent" if j.get("dry") else
                                        ("sold" if ok else "sellbag rc %s" % rc))
    return res


# -- box I/O --------------------------------------------------------------------------------------------------------
def proc_cmd(name, need=None):
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as fh:
                c = fh.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        if any(name in x for x in c) and (need is None or need in c):
            return p.split("/")[2], c
    return None, None


def shipper_wallet():
    _, c = proc_cmd("gradship.py", "--wallet")
    return c[c.index("--wallet") + 1] if c and c.index("--wallet") + 1 < len(c) else None


def sniper_env():
    """Full env of the running grad_arm.py (its key + RPC), or None. Never printed."""
    pid, c = proc_cmd("grad_arm.py", "run")
    if not pid:
        return None
    try:
        with open("/proc/%s/environ" % pid, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    env = {}
    for kv in raw.split(b"\0"):
        k, _, v = kv.decode("utf-8", "replace").partition("=")
        if k:
            env[k] = v
    return env


def rpc_url():
    for k in ("HELIUS_API_KEY", "HELIUS_MAIN_KEY"):
        if os.environ.get(k):
            return "https://mainnet.helius-rpc.com/?api-key=" + os.environ[k], k
    return None, None


def held_amount(url, wallet, mint):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner",
                       "params": [wallet, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}]})
    try:
        req = urllib.request.Request(url, data=body.encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as r:
            res = json.load(r).get("result") or {}
    except Exception:  # noqa: BLE001
        return None
    tot = 0
    for a in res.get("value") or []:
        info = (((a.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        tot += int((info.get("tokenAmount") or {}).get("amount") or 0)
    return tot


def token():
    t = os.environ.get("DIPSHIP_TOKEN", "").strip()
    if not t:
        try:
            with open(os.path.expanduser("~/.dipship_token")) as fh:
                t = fh.read().strip()
        except OSError:
            t = ""
    return t


def post(url, tok, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Box-Token": tok,
                                          "User-Agent": "gradclose/1"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.load(r)


def run_sell(mint, d):
    env = sniper_env()
    src = "running grad_arm.py env" if env else "this process env"
    env = dict(env or os.environ)
    env["CONFIRM"] = "1"
    cmd = SELL_CMD.format(py=shlex.quote(sys.executable), mint=shlex.quote(mint))
    try:
        p = subprocess.run(shlex.split(cmd), cwd=d, env=env, capture_output=True, text=True, timeout=SELL_TIMEOUT_S)
        return p.returncode, (p.stdout or "") + ("\n[stderr]\n" + p.stderr if p.stderr else ""), src
    except subprocess.TimeoutExpired as e:
        return -9, "timeout after %d s\n%s" % (SELL_TIMEOUT_S, (e.stdout or b"")[-2000:]), src


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), msg, flush=True)


# -- 12-23 Block button: block list sync (Jerome: "block a potential trade on the dashboard") -------------------------
BLOCK_POLL_S = 1.0
BLOCK_DONE_FILE = "grad-blocks-req.jsonl"


def _gblk(d):
    """grad_blocks.py from the sniper dir (flat copy beside grad_arm.py)."""
    if d not in sys.path:
        sys.path.insert(0, d)
    import grad_blocks  # noqa: E402
    return grad_blocks


def block_step(base, tok, d, post_fn=None, now=None):
    """One sync: send the box block file + grad_arm's heartbeat, apply each pending request ONCE (claimed in
    BLOCK_DONE_FILE first), post the result. Returns the applied / refused request ids."""
    post_fn = post_fn or post
    gb = _gblk(d)
    path = os.path.join(d, gb.BLOCK_FILE)
    try:
        entries, err = gb.load(path), None
    except (OSError, ValueError) as e:
        entries, err = {}, "block file unreadable: %r" % (e,)
    body = {"file": entries, "arm": gb.read_active(d), "box_t": time.time() if now is None else now, "err": err}
    pend = post_fn(base + "/api/boxgrad/block/sync", tok, body).get("pending") or []
    done_path = os.path.join(d, BLOCK_DONE_FILE)
    done = load_done(done_path)
    out = []
    for req in pend:
        rid = req.get("id")
        if not rid or rid in done:
            continue
        t = time.time() if now is None else now
        with open(done_path, "a") as fh:                  # claim before applying: never applied twice
            fh.write(json.dumps({"id": rid, "action": req.get("action"), "curve": req.get("curve"), "t": t}) + "\n")
        why = None
        if t - (req.get("t") or t) > MAX_AGE_S:
            why = "request older than %.0f s" % MAX_AGE_S
        if why is None:
            try:
                changed, _ = gb.apply(path, req.get("action"), req.get("curve"), alt=req.get("mint"),
                                      sym=req.get("sym"), by="dashboard")
                msg = "%s %s on the box" % (req.get("action"), "done" if changed else "already in place")
                res = {"id": rid, "state": "done", "msg": msg}
            except (OSError, ValueError) as e:
                res = {"id": rid, "state": "failed", "msg": "apply failed: %r" % (e,)}
        else:
            res = {"id": rid, "state": "refused", "msg": why}
        log("BLOCK %s %s %s: %s" % (rid, req.get("action"), req.get("curve"), res["msg"]))
        for _ in range(3):
            try:
                post_fn(base + "/api/boxgrad/block/result", tok, res)
                break
            except Exception as e:  # noqa: BLE001
                log("block result post failed: %r" % (e,))
                time.sleep(1)
        out.append(rid)
    return out


def block_loop(base, tok, d):  # pragma: no cover - box I/O
    """Own thread so a Close sell (up to 120 s) never stalls a block."""
    errs = 0
    while True:
        try:
            block_step(base, tok, d)
            errs = 0
        except Exception as e:  # noqa: BLE001
            errs += 1
            if errs in (1, 10) or errs % 60 == 0:
                log("block sync failed (%d in a row): %r" % (errs, e))
        time.sleep(BLOCK_POLL_S if not errs else min(10, BLOCK_POLL_S * errs))


def main(argv=None):  # pragma: no cover - box I/O
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] not in ("run", "check"):
        print(__doc__)
        return 2
    opt = lambda k, dflt: a[a.index(k) + 1] if k in a and a.index(k) + 1 < len(a) else dflt  # noqa: E731
    d = os.path.abspath(opt("--dir", os.path.dirname(os.path.abspath(__file__))))
    base = opt("--url", URL).rstrip("/")
    wallet = opt("--wallet", None) or shipper_wallet()
    tok = token()
    rpc, envk = rpc_url()
    print("gradclose: dir %s | url %s | wallet %s | rpc key from %s | token %s | grad_arm.py %s | sniper running %s" % (
        d, base, wallet, envk, "set" if tok else "MISSING", "found" if os.path.exists(os.path.join(d, "grad_arm.py"))
        else "MISSING", bool(proc_cmd("grad_arm.py", "run")[0])), flush=True)
    if not (tok and wallet and rpc):
        print("FAIL: need the token (~/.dipship_token), a wallet (gradship running or --wallet) and HELIUS_API_KEY")
        return 1
    done_path = os.path.join(d, DONE_FILE)
    if a[0] == "check":
        print("pending:", post(base + "/api/boxgrad/close/pending", tok, {}))
        try:
            gb = _gblk(d)
            act = gb.read_active(d)
            print("block list: grad_blocks.py found | file %d coin(s) | sniper heartbeat %s" % (
                len(gb.load(os.path.join(d, gb.BLOCK_FILE))),
                "none" if not act else "%.0f s old, %d loaded" % (time.time() - act.get("t", 0),
                                                                 len(act.get("entries") or {}))))
        except Exception as e:  # noqa: BLE001
            print("block list: FAIL %r (copy grad_blocks.py next to grad_arm.py)" % (e,))
        return 0
    lk = open("/tmp/gradclose.lock", "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("gradclose already running")
        return 1
    try:
        _gblk(d)
        import threading
        threading.Thread(target=block_loop, args=(base, tok, d), daemon=True, name="blocks").start()
        log("block sync on: %s every %.0f s" % (os.path.join(d, "grad-blocks.json"), BLOCK_POLL_S))
    except ImportError as e:
        log("block sync OFF: %r (copy grad_blocks.py next to grad_arm.py)" % (e,))
    errs = 0
    while True:
        try:
            pend = post(base + "/api/boxgrad/close/pending", tok, {}).get("pending") or []
            errs = 0
        except Exception as e:  # noqa: BLE001
            errs += 1
            if errs in (1, 10) or errs % 60 == 0:
                log("poll failed (%d in a row): %r" % (errs, e))
            time.sleep(min(10, POLL_S * errs))
            continue
        done = load_done(done_path)
        for req in pend:
            now = time.time()
            why = check_request(req, now, done, lambda m: held_amount(rpc, wallet, m))
            if why == "already handled":
                continue
            with open(done_path, "a") as fh:            # claim BEFORE selling: a crash never sells twice
                fh.write(json.dumps({"id": req.get("id"), "mint": req.get("mint"), "t": now, "why": why}) + "\n")
            if why:
                log("REFUSED %s %s: %s" % (req.get("id"), req.get("mint"), why))
                post(base + "/api/boxgrad/close/result", tok, {"id": req["id"], "state": "refused", "msg": why})
                continue
            log("CLOSE %s %s: selling" % (req["id"], req["mint"]))
            post(base + "/api/boxgrad/close/result", tok, {"id": req["id"], "state": "running",
                                                           "msg": "box is selling"})
            rc, out, src = run_sell(req["mint"], d)
            res = dict(result_from(rc, out), id=req["id"])
            res.setdefault("msg", "sellbag rc %s (%s)" % (rc, src))
            log("CLOSE %s %s: %s rc %s sig %s sol_out %s" % (req["id"], req["mint"], res["state"], rc,
                                                              res.get("sig"), res.get("sol_out")))
            for _ in range(3):
                try:
                    post(base + "/api/boxgrad/close/result", tok, res)
                    break
                except Exception as e:  # noqa: BLE001
                    log("result post failed: %r" % (e,))
                    time.sleep(2)
        time.sleep(POLL_S)


if __name__ == "__main__":
    sys.exit(main())
