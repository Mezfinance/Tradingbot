"""longwatch_restart.py (12-04): restart the running prev2 dip runner with the long-watch flags added
(--dip-ttl 7200 --dip-idle 600 --dip-max-live 400; trades stay limited to pool age <= 240 s by --dip-trade-age's
default), keeping its exact command line, working folder, environment and log file. Needs longwatch_patch.sh applied.
Waits 25 s between stop and relaunch (box rule: the LocalShred proxy needs time to release the connection).

    ~/sv/bin/python /root/ls/prev2/longwatch_restart.py           # show what it would do
    ~/sv/bin/python /root/ls/prev2/longwatch_restart.py --go      # stop it and relaunch
    ~/sv/bin/python /root/ls/prev2/longwatch_restart.py --same --go   # relaunch with the SAME argv (e.g. after
                                                                      # copying a fixed dip_feed.py)
    ~/sv/bin/python /root/ls/prev2/longwatch_restart.py --same --set=--dip-hi=0.5 --go
                                       # same argv with one flag set or replaced (12-05: widen to 20-50% dumps)

Refuses when the runner has --fire (stop that one yourself between trades and pass --force), when no or several
`run_localshred.py ... --dip` processes run, or when --dip-ttl is already on.
"""
import os
import signal
import subprocess
import sys
import time


def find():
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            argv = open("/proc/%s/cmdline" % pid, "rb").read().split(b"\0")
        except OSError:
            continue
        argv = [a.decode() for a in argv if a]
        if any(a.endswith("run_localshred.py") for a in argv) and "--dip" in argv:
            out.append((int(pid), argv))
    return out


def apply_sets(argv, args):
    """argv with every --set=FLAG=VALUE applied: FLAG's value replaced if present, else FLAG VALUE appended."""
    out = list(argv)
    for a in args:
        if not a.startswith("--set="):
            continue
        flag, _, val = a[len("--set="):].partition("=")
        if not flag.startswith("--") or not val:
            sys.exit("bad %s: use --set=--flag=value" % a)
        if flag in out:
            i = out.index(flag)
            if i + 1 >= len(out) or out[i + 1].startswith("--"):
                sys.exit("%s in the running argv has no value" % flag)
            out[i + 1] = val
        else:
            out += [flag, val]
    return out


def main(args):
    procs = find()
    if len(procs) != 1:
        sys.exit("found %d dip runners, need exactly 1: %s" % (len(procs), [p for p, _ in procs]))
    pid, argv = procs[0]
    cwd = os.readlink("/proc/%d/cwd" % pid)
    log = os.readlink("/proc/%d/fd/1" % pid)
    env = dict(e.split("=", 1) for e in open("/proc/%d/environ" % pid, "rb").read().decode().split("\0") if "=" in e)
    print("pid %d  cwd %s  log %s" % (pid, cwd, log))
    print("argv: %s" % " ".join(argv))
    same = "--same" in args
    if "--dip-ttl" in argv and not same:
        sys.exit("--dip-ttl is already on, nothing to do (use --same to relaunch as is)")
    runner = next(a for a in argv if a.endswith("run_localshred.py"))
    rpath = runner if runner.startswith("/") else os.path.join(cwd, runner)
    if "--dip-trade-age" not in open(rpath).read():
        sys.exit("%s has no --dip-trade-age: run longwatch_patch.sh first" % rpath)
    feedpy = os.path.join(os.path.dirname(rpath), "dip_feed.py")
    if not os.path.exists(feedpy) or "max_live" not in open(feedpy).read():
        sys.exit("%s is the old copy (no max_live): copy the 12-04 dip_feed.py beside the runner first" % feedpy)
    if "--fire" in argv and "--force" not in args:
        sys.exit("this runner has --fire (live): stop it yourself between trades, or rerun with --go --force")
    new = list(argv) if same else argv + ["--dip-ttl", "7200", "--dip-idle", "600", "--dip-max-live", "400"]
    new = apply_sets(new, args)
    print("new:  %s" % " ".join(new))
    if "--go" not in args:
        print("dry run: add --go to restart")
        return
    if not log.startswith("/"):
        sys.exit("stdout is not a file (%s): restart it by hand with the long-watch flags" % log)
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not os.path.exists("/proc/%d" % pid):
            break
        time.sleep(0.2)
    else:
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
    print("stopped, waiting 25 s for the proxy to release the connection", flush=True)
    time.sleep(25)
    fh = open(log, "a")
    fh.write("\n==== longwatch_restart %s UTC: relaunch with long watch ====\n" % time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))
    fh.flush()
    p = subprocess.Popen(new, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    time.sleep(3)
    print("relaunched pid %d (%s)" % (p.pid, "running" if p.poll() is None else "EXITED %s, check the log" % p.returncode))


if __name__ == "__main__":
    main(sys.argv[1:])
