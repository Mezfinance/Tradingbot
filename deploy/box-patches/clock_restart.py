"""clock_restart.py (12-04): restart the running prev2 dip runner with --clock added, keeping its exact command
line, working folder, environment and log file. Stdlib only, run on the box:

    ~/sv/bin/python /root/ls/prev2/clock_restart.py           # show what it would do
    ~/sv/bin/python /root/ls/prev2/clock_restart.py --go      # stop it and relaunch with --clock

Refuses when the runner has --fire (a live run could be mid-trade; stop that one yourself between trades and
pass --force), when no or several `run_localshred.py ... --dip` processes run, or when --clock is already on.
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
    if "--clock" in argv:
        sys.exit("--clock is already on, nothing to do")
    if "--fire" in argv and "--force" not in args:
        sys.exit("this runner has --fire (live): stop it yourself between trades, or rerun with --go --force")
    new = argv + ["--clock"]
    print("new:  %s" % " ".join(new))
    if "--go" not in args:
        print("dry run: add --go to restart")
        return
    if not log.startswith("/"):
        sys.exit("stdout is not a file (%s): restart it by hand with --clock" % log)
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not os.path.exists("/proc/%d" % pid):
            break
        time.sleep(0.2)
    else:
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
    fh = open(log, "a")
    fh.write("\n==== clock_restart %s UTC: relaunch with --clock ====\n" % time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))
    fh.flush()
    p = subprocess.Popen(new, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    time.sleep(3)
    print("relaunched pid %d (%s)" % (p.pid, "running" if p.poll() is None else "EXITED %s, check the log" % p.returncode))


if __name__ == "__main__":
    main(sys.argv[1:])
