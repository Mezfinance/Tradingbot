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
    ~/sv/bin/python /root/ls/prev2/longwatch_restart.py --same --add=--fire --env=CONFIRM=1 --env=MAX_LOSS_USD=50 --go
                                       # 12-05 arm: --add=FLAG appends a bare flag, --env=K=V sets an env var for
                                       # the relaunch (printed; the old process's env is kept otherwise)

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


def apply_adds(argv, args):
    """argv with every --add=FLAG appended (a bare switch such as --fire) when it is not there yet."""
    out = list(argv)
    for a in args:
        if a.startswith("--add="):
            flag = a[len("--add="):]
            if not flag.startswith("--"):
                sys.exit("bad %s: use --add=--flag" % a)
            if flag not in out:
                out.append(flag)
    return out


def apply_env(env, args):
    """env with every --env=K=V applied; returns (env, list of changes)."""
    env, changes = dict(env), []
    for a in args:
        if a.startswith("--env="):
            k, _, v = a[len("--env="):].partition("=")
            if not k or not v:
                sys.exit("bad %s: use --env=KEY=VALUE" % a)
            changes.append("%s=%s (was %s)" % (k, v, env.get(k, "unset")))
            env[k] = v
    return env, changes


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
    new = apply_adds(apply_sets(new, args), args)
    env, changes = apply_env(env, args)
    print("new:  %s" % " ".join(new))
    for c in changes:
        print("env:  %s" % c)
    if "--fire" in new:
        print("LIVE: --fire is on; CONFIRM=%s MAX_LOSS_USD=%s" % (env.get("CONFIRM", "unset"), env.get("MAX_LOSS_USD", "unset")))
        if env.get("CONFIRM") != "1":
            print("warning: CONFIRM is not 1, so the runner will not place real trades")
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
