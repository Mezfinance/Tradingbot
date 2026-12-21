#!/usr/bin/env python3
"""shredwatch.py (12-21, Jerome: 'the shred feed should auto restart if it goes down').

Box watchdog for the prev2 shred runner (run_localshred.py --grad 1), the only feed of shred migrations / curve buys
into grad_arm (bundle tester, shred ride fires). The feed was down ~07:06-09:45 UTC 12-21 unnoticed: the ride falls
back to pool polling, the tester has no fallback.

Every CHECK_S (30 s):
  * runner process gone                                  -> restart (reason 'runner gone')
  * grad_arm running and its 'shred msgs N' minute line has not risen for STALL_S (150 s; the line is written once a
    minute, so ~2 missed lines)                          -> pkill runner, restart (reason 'shred msgs stuck at N')
Restart = pkill -f run_localshred.py (if any), sleep 25 s (LocalShred proxy releases the subscriber), then
`bash start_dip10.sh --grad 1 --dip-trade-age 240` = MEASURE ONLY, never --fire. A runner started with --fire (dip
book armed by Jerome) is never killed: the watchdog only logs 'ARMED runner stalled, not touched'.
Backoff: after a restart wait at least 60 s, doubling per restart up to 1800 s; reset after 30 min healthy. More than
6 restarts in an hour -> pause restarts 1 h (logged). Log: /root/ls/prev2/shredwatch.log (one line per event, plus a
heartbeat every 10 min). Read-only otherwise; no keys touched (start_dip10.sh loads ~/.shredenv itself).

Run under systemd (survives reboots, restarts the watchdog if it dies; KillMode=process keeps the runner alive when
the watchdog restarts):  python3 shredwatch.py --install   (writes /etc/systemd/system/shredwatch.service)
Test without acting:      python3 shredwatch.py --once --dry
"""
import os
import re
import subprocess
import sys
import time

DIR = "/root/ls/prev2"
LOG = os.path.join(DIR, "shredwatch.log")
GRAD_LOG = os.path.join(DIR, "grad-ride.log")
START = ["bash", os.path.join(DIR, "start_dip10.sh"), "--grad", "1", "--dip-trade-age", "240"]
CHECK_S, STALL_S, PROXY_WAIT_S = 30, 150, 25
BACKOFF_MIN, BACKOFF_MAX, HEALTHY_RESET_S = 60, 1800, 1800
MAX_PER_HOUR, PAUSE_S, HEARTBEAT_S = 6, 3600, 600
MSGS_RE = re.compile(rb"shred msgs (\d+)")

UNIT = """[Unit]
Description=shred feed watchdog (restarts run_localshred.py --grad 1, measure only)
After=network-online.target

[Service]
Type=simple
Environment=HOME=/root
WorkingDirectory=%s
ExecStart=/usr/bin/python3 -u %s
Restart=always
RestartSec=10
KillMode=process

[Install]
WantedBy=multi-user.target
""" % (DIR, os.path.join(DIR, "shredwatch.py"))


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def procs(pattern):
    """[(pid, cmdline)] of processes whose cmdline contains pattern (never this watchdog)."""
    out = []
    me = os.getpid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        if pattern in cmd and "shredwatch" not in cmd:
            out.append((int(pid), cmd))
    return out


def last_msgs(path=GRAD_LOG, tail=65536):
    """Last 'shred msgs N' in grad_arm's log, or None."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            n = f.tell()
            f.seek(max(0, n - tail))
            hits = MSGS_RE.findall(f.read())
        return int(hits[-1]) if hits else None
    except OSError:
        return None


class Watch:
    def __init__(self, dry=False, clock=time.time, sleep=time.sleep, run=subprocess.run, procs_fn=procs,
                 msgs_fn=last_msgs):
        self.dry, self.clock, self.sleep, self.run, self.procs, self.msgs = dry, clock, sleep, run, procs_fn, msgs_fn
        self.last_n, self.last_n_t = None, None
        self.last_restart, self.backoff, self.restarts = 0.0, BACKOFF_MIN, []
        self.paused_until, self.last_beat, self.healthy_since = 0.0, 0.0, None

    def check(self):
        """One pass -> reason string if the feed needs a restart, else None (also tracks the msgs counter)."""
        now = self.clock()
        runners = self.procs("run_localshred.py")
        if not runners:
            return "runner gone", runners
        if not self.procs("grad_arm.py run"):
            self.last_n, self.last_n_t = None, None      # nothing reads the feed: can't judge a stall
            return None, runners
        n = self.msgs()
        if n is None:
            return None, runners
        if n != self.last_n:
            self.last_n, self.last_n_t = n, now
            return None, runners
        if now - self.last_n_t >= STALL_S:
            return "shred msgs stuck at %d for %.0f s" % (n, now - self.last_n_t), runners
        return None, runners

    def restart(self, why, runners):
        now = self.clock()
        armed = [p for p in runners if "--fire" in p[1]]
        if armed:
            if now - getattr(self, "_armed_logged", -1e18) < HEARTBEAT_S:
                return False
            self._armed_logged = now
            log("ARMED runner stalled (%s), not touched: pid %s; restart it by hand" % (why, armed[0][0]))
            return False
        if now < self.paused_until:
            return False
        if now - self.last_restart < self.backoff:
            return False
        self.restarts = [t for t in self.restarts if now - t < 3600]
        if len(self.restarts) >= MAX_PER_HOUR:
            self.paused_until = now + PAUSE_S
            log("PAUSE: %d restarts in the last hour, no restart for %d s (last reason: %s)" % (
                len(self.restarts), PAUSE_S, why))
            return False
        log("RESTART #%d (backoff %d s): %s" % (len(self.restarts) + 1, self.backoff, why))
        if not self.dry:
            if runners:
                self.run(["pkill", "-f", "[r]un_localshred.py"])
                log("pkill sent to pid(s) %s" % ",".join(str(p[0]) for p in runners))
            self.sleep(PROXY_WAIT_S)
            r = self.run(START, cwd=DIR, capture_output=True, text=True, timeout=120)
            tail = " | ".join(((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-4:])
            log("start_dip10.sh rc %s: %s" % (r.returncode, tail[:400]))
        self.restarts.append(now)
        self.last_restart = self.clock()
        self.backoff = min(self.backoff * 2, BACKOFF_MAX)
        self.last_n, self.last_n_t, self.healthy_since = None, None, None
        return True

    def step(self):
        why, runners = self.check()
        now = self.clock()
        if why:
            self.restart(why, runners)
        else:
            if self.healthy_since is None:
                self.healthy_since = now
            elif now - self.healthy_since >= HEALTHY_RESET_S and self.backoff != BACKOFF_MIN:
                self.backoff = BACKOFF_MIN
                log("healthy %d s: backoff reset to %d s" % (HEALTHY_RESET_S, BACKOFF_MIN))
        if now - self.last_beat >= HEARTBEAT_S:
            self.last_beat = now
            log("ok: runner pids %s, grad_arm %s, shred msgs %s" % (
                ",".join(str(p[0]) for p in runners) or "none", "up" if self.procs("grad_arm.py run") else "down",
                self.last_n))
        return why


def install():
    path = "/etc/systemd/system/shredwatch.service"
    with open(path, "w") as f:
        f.write(UNIT)
    for cmd in (["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "shredwatch"]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        print("%s -> rc %d %s" % (" ".join(cmd), r.returncode, (r.stderr or "").strip()[:200]))
    print("installed %s; log %s" % (path, LOG))


def main(argv):
    if "--install" in argv:
        return install()
    w = Watch(dry="--dry" in argv)
    if "--once" in argv:
        why, runners = w.check()
        print("runner pids: %s" % ([p[0] for p in runners] or "none"))
        print("grad_arm: %s | shred msgs now %s" % ("up" if procs("grad_arm.py run") else "down", last_msgs()))
        print("verdict: %s" % (why or "ok (a stall needs two reads %d s apart)" % STALL_S))
        return
    log("shredwatch start: check %d s, stall %d s, restart = pkill + %d s + %s (measure only)%s" % (
        CHECK_S, STALL_S, PROXY_WAIT_S, " ".join(START[1:]), " DRY" if w.dry else ""))
    while True:
        try:
            w.step()
        except Exception as e:      # noqa: BLE001
            log("error %r" % (e,))
        w.sleep(CHECK_S)


if __name__ == "__main__":
    main(sys.argv[1:])
