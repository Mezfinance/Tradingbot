#!/usr/bin/env python3
"""gradship.py (12-17, Jerome: the graduation ride sniper on the Supermeme dashboard, "so I can watch it on my mobile"):
ship the sniper's files from the Hetzner box to the supermeme app's 'Grad sniper' tab (#/grad).

READ-ONLY on the box: it only reads files and /proc and never touches grad_arm.py (no signals, no restarts, no writes
in /root/ls). Stdlib only. One copy at a time (flock on /tmp/gradship.lock). Runs niced. Same protocol as dipship.py.

Files (in --dir, default /root/ls/prev2):
  rows = grad-ride.jsonl   (grad_arm.py --out: triggers, skips, garm_trade, garm_ride_after, garm_ride_hold rows)
  log  = grad-ride.log     (first ship of a new log sends its last 256 KB, then every new line)
  marks = grad-marks.jsonl (gradmarks.py)
  migs = grad-events.jsonl (12-31: the dip runner's grad_watch migration + verify rows; first ship = last 8 MB) for
         the tab's 'why we didn't buy' stats over every completed curve

Every POLL_S seconds it asks the server how far it holds each file (ident = inode + hash of the first line; a file
truncated in place gets a fresh ident) and POSTs new complete lines in chunks of <= 256 KB to $GRADSHIP_URL (default
https://supermeme.fly.dev/api/boxgrad/ingest) with header X-Box-Token = the Dip book token ($DIPSHIP_TOKEN or
~/.dipship_token, never printed). The heartbeat carries the grad_arm.py command line and its GRAD_* / CONFIRM settings
read from /proc/<pid>/environ (names with KEY / SECRET / TOKEN / URL / RPC / PASS are never read out), and with
--wallet the sniper wallet's SOL balance (public RPC getBalance every 60 s).

  nohup ~/sv/bin/python -u /root/ls/prev2/gradship.py --wallet ADDR > /root/ls/prev2/gradship.log 2>&1 &
  ~/sv/bin/python /root/ls/prev2/gradship.py --once --wallet ADDR      # one pass, prints what it sent, exits
"""
import argparse
import fcntl
import glob
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

CHUNK = 256 * 1024
POLL_S = 5.0
LOG_TAIL = 256 * 1024
WALLET_S = 60.0
FILES = {"rows": "grad-ride.jsonl", "log": "grad-ride.log", "marks": "grad-marks.jsonl",  # marks: gradmarks.py (12-18)
         "migs": "grad-events.jsonl"}   # 12-31 every migration the dip runner's grad_watch saw (+ its verify rows)
MIGS_TAIL = 8 * 1024 * 1024    # first ship of grad-events.jsonl: its last 8 MB (a few days), then every new line
BIG_LINE = 900 * 1024          # a grad-events line longer than CHUNK (long slot-C queue) is sent alone, up to this
SECRET_WORDS = ("KEY", "SECRET", "TOKEN", "URL", "RPC", "PASS", "AUTH")


def ident(path):
    st = os.stat(path)
    with open(path, "rb") as fh:
        head = fh.read(256)
    cut = head.find(b"\n")
    if cut < 0 and len(head) < 256:
        return None
    return "%d-%s" % (st.st_ino, hashlib.md5(head[:cut + 1] if cut >= 0 else head).hexdigest()[:12])


def token():
    t = os.environ.get("DIPSHIP_TOKEN", "").strip()
    if not t:
        try:
            with open(os.path.expanduser("~/.dipship_token")) as fh:
                t = fh.read().strip()
        except OSError:
            t = ""
    return t


def safe_env(pid):
    """GRAD_* and CONFIRM settings of a process; anything that could be a secret is skipped by name."""
    out = {}
    try:
        with open("/proc/%s/environ" % pid, "rb") as fh:
            raw = fh.read()
    except OSError:
        return out
    for kv in raw.split(b"\0"):
        k, _, v = kv.decode("utf-8", "replace").partition("=")
        if not (k.startswith("GRAD_") or k == "CONFIRM") or any(w in k for w in SECRET_WORDS):
            continue
        out[k] = v[:80]
    return out


def procs():
    out = []
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as fh:
                c = fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        if "grad_arm.py" in c and " run" in c and "gradship" not in c:
            pid = p.split("/")[2]
            out.append({"pid": int(pid), "cmd": c[:300], "env": safe_env(pid)})
    return out


def sol_balance(rpc, addr):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getBalance",
                       "params": [addr, {"commitment": "confirmed"}]}).encode()
    req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json", "User-Agent": "gradship/1"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)["result"]["value"] / 1e9
    except Exception:  # noqa: BLE001
        return None


class Shipper:
    def __init__(self, url, tok, d, wallet=None, rpc=None):
        self.url, self.tok, self.d = url, tok, d
        self.wallet, self.rpc, self.bal, self._bal_t = wallet, rpc or "https://api.mainnet-beta.solana.com", None, 0.0
        self.known = {}
        self.alias = {}          # (name, base ident) -> ident used after an in-place truncation

    def post(self, name, ident_, start, data, status=None):
        body = {"name": name, "ident": ident_, "start": start, "data": data}
        if status is not None:
            body["status"] = status
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Box-Token": self.tok,
                                              "User-Agent": "gradship/1"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                rep = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                rep = json.load(e)
            except ValueError:
                rep = {}
            if e.code != 409:
                raise RuntimeError("HTTP %d %s" % (e.code, rep.get("error", "")))
        self.known[name] = rep.get("known") or {}
        return rep

    def resolve(self, name, base, size):
        """The ident to ship under: base, or, if the server already holds base past the file's size (truncated in
        place, same inode + same first line), the newest base-tN alias that still fits, else a new one."""
        known = self.known.get(name, {})
        if (name, base) in self.alias:
            return self.alias[(name, base)]
        if known.get(base) is None or known[base] <= size:
            return base
        fits = sorted((k for k in known if k.startswith(base + "-t") and known[k] <= size),
                      key=lambda k: int(k.rsplit("-t", 1)[1]))
        idn = fits[-1] if fits else "%s-t%d" % (base, int(time.time()))
        self.alias[(name, base)] = idn
        return idn

    def ship_file(self, name, path):
        try:
            size = os.path.getsize(path)
            if size == 0:
                return 0
            base = ident(path)
        except OSError:
            return 0
        if base is None:
            return 0
        if self.known.get(name) is None:
            self.post(name, base, 0, "")
        a = self.alias.get((name, base))
        if a and self.known.get(name, {}).get(a, 0) > size:
            self.alias.pop((name, base))          # truncated again
        idn = self.resolve(name, base, size)
        off = self.known.get(name, {}).get(idn)
        fresh = off is None
        off = off or 0
        n = 0
        with open(path, "rb") as fh:
            tail = {"log": LOG_TAIL, "migs": MIGS_TAIL}.get(name)
            if fresh and tail and size > tail:
                fh.seek(size - tail)
                fh.readline()
                off = fh.tell()
            while off < size:
                fh.seek(off)
                raw = fh.read(min(CHUNK, size - off))
                cut = raw.rfind(b"\n")
                if cut < 0 and name == "migs" and len(raw) == CHUNK:
                    fh.seek(off)
                    raw = fh.read(min(BIG_LINE, size - off))
                    cut = raw.find(b"\n")
                if cut < 0:
                    break
                raw = raw[:cut + 1]
                rep = self.post(name, idn, off, raw.decode("utf-8", "replace"))
                new = rep.get("offset")
                if new is None or new <= off:
                    break
                n += new - off
                off = new
        return n

    def pass_once(self):
        sent = {}
        for name, fn in FILES.items():
            p = os.path.join(self.d, fn)
            b = self.ship_file(name, p)
            if b:
                sent[fn] = b
        st = {"box_ts": time.time(), "procs": procs(),
              "sizes": {fn: (os.path.getsize(os.path.join(self.d, fn)) if os.path.exists(os.path.join(self.d, fn))
                             else None) for fn in FILES.values()}}
        if self.wallet:
            if time.time() - self._bal_t >= WALLET_S:
                b = sol_balance(self.rpc, self.wallet)
                self._bal_t = time.time()
                if b is not None:
                    self.bal = (b, self._bal_t)
            st["wallet"] = {"addr": self.wallet, "sol": self.bal[0] if self.bal else None,
                            "ts": self.bal[1] if self.bal else None}
        self.post("log", "heartbeat", 0, "", status=st)
        return sent


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default=os.environ.get("GRADSHIP_URL", "https://supermeme.fly.dev/api/boxgrad/ingest"))
    ap.add_argument("--dir", default="/root/ls/prev2")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--wallet", default=os.environ.get("GRADSHIP_WALLET"),
                    help="the sniper wallet's PUBLIC address: its SOL balance goes on the page (read every 60 s)")
    ap.add_argument("--rpc", default=os.environ.get("GRADSHIP_RPC", "https://api.mainnet-beta.solana.com"),
                    help="RPC for the balance read (public by default; never put a keyed URL on the command line)")
    a = ap.parse_args()
    tok = token()
    if not tok:
        sys.exit("FAIL: no token (set DIPSHIP_TOKEN or write it to ~/.dipship_token)")
    lock = open("/tmp/gradship.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("FAIL: another gradship.py is running")
    try:
        os.nice(10)
    except OSError:
        pass
    sh = Shipper(a.url, tok, a.dir, wallet=a.wallet, rpc=a.rpc)
    print("gradship: %s -> %s (token %d chars)%s" % (a.dir, a.url, len(tok),
                                                    " wallet %s" % a.wallet if a.wallet else ""), flush=True)
    wait, last_err = POLL_S, 0.0
    while True:
        try:
            sent = sh.pass_once()
            if a.once:
                ps = procs()
                print("sniper processes: %d%s" % (len(ps), "".join(
                    " | pid %d %s %s" % (p["pid"], "--fire" if "--fire" in p["cmd"] else "dry",
                                         " ".join("%s=%s" % kv for kv in sorted(p["env"].items()))) for p in ps)),
                      flush=True)
                if sh.wallet:
                    print("wallet %s balance %s SOL" % (sh.wallet, "%.6f" % sh.bal[0] if sh.bal else "unread"),
                          flush=True)
            if sent or a.once:
                print("%s sent %s" % (time.strftime("%H:%M:%S", time.gmtime()),
                                      ", ".join("%s %d B" % kv for kv in sent.items()) or "nothing new (ok)"),
                      flush=True)
            wait = POLL_S
        except Exception as e:  # noqa: BLE001
            if a.once:
                sys.exit("FAIL: %s" % (e,))
            if time.time() - last_err > 60:
                print("%s error: %s (retrying)" % (time.strftime("%H:%M:%S", time.gmtime()), e), flush=True)
                last_err = time.time()
            wait = min(60.0, wait * 2)
        if a.once:
            return
        time.sleep(wait)


if __name__ == "__main__":
    main()
