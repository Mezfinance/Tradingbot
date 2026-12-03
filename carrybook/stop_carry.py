"""Stop every running `carry_paper.py run` loop without pkill/ps (the shortbook image has neither). Reads /proc,
skips itself, sends SIGTERM, waits, then reports how many remain. Usage: python stop_carry.py"""
import os, signal, time
def loops():
    out = []
    for p in os.listdir("/proc"):
        if p.isdigit() and int(p) != os.getpid():
            try:
                c = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ")
            except OSError:
                continue
            if b"carry_paper.py run" in c:
                out.append((int(p), c.decode(errors="replace")[:80]))
    return out
for pid, cmd in loops():
    os.kill(pid, signal.SIGTERM); print("stopped", pid, cmd)
time.sleep(2)
print("still running:", len(loops()))
