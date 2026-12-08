"""Helper process check (12-08): every python *.py process with nice, CPU % over 3 s, total CPU, RSS and how far it has
read (or written) each .jsonl.gz.  python procdiag.py [NAME]  -> also renices processes whose command contains NAME to 0."""
import os, sys, time
def st(p):
    f = open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()
    return int(f[11]) + int(f[12]), int(f[16])
tk = os.sysconf("SC_CLK_TCK"); ps = {}
for p in os.listdir("/proc"):
    if not p.isdigit(): continue
    try: c = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode()
    except Exception: continue
    if "python" in c and ".py" in c and "procdiag" not in c: ps[p] = c.strip()
a = {p: st(p)[0] for p in ps}; time.sleep(3)
print("cpus", os.cpu_count(), "load", open("/proc/loadavg").read().split()[:3])
for p, c in ps.items():
    try:
        t, nice = st(p); rss = [l for l in open(f"/proc/{p}/status") if l.startswith("VmRSS")][0].split()[1]
    except Exception: continue
    pos = ""
    for fd in os.listdir(f"/proc/{p}/fd"):
        try: tgt = os.readlink(f"/proc/{p}/fd/{fd}")
        except Exception: continue
        if not tgt.endswith(".jsonl.gz"): continue
        fi = dict(l.split(":", 1) for l in open(f"/proc/{p}/fdinfo/{fd}").read().splitlines() if ":" in l)
        mode = "write" if int(fi["flags"].strip(), 8) & 3 else "read"
        pos += f" {mode} {tgt} at {int(fi['pos'])/1e6:.1f} of {os.path.getsize(tgt)/1e6:.1f} MB"
    print(f"pid {p} nice {nice} cpu {(t - a[p]) / tk / 3:.0%} total cpu {t / tk:.0f}s rss {int(rss)//1024} MB{pos} | {c[:80]}")
for p, c in ps.items():
    if len(sys.argv) > 1 and sys.argv[1] in c:
        os.setpriority(os.PRIO_PROCESS, int(p), 0); print("reniced to 0:", p, c[:60])
