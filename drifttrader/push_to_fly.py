"""Copy the drift trader to its Fly machine from the Mac (run from the repo root):
    python3 drifttrader/push_to_fly.py <machine id> [--app mzfq-drift] [--dest /data/drift] [--files a.py,b.py]
(e.g. the fundlive recorder on helper fundrift: `--app supermeme --dest /tmp/fl --files research/flushfade/fundlive.py`)
Files go to /data/drift as gzip+base64 in 6,000-char chunks over `fly machine exec` (bigger payloads are rejected),
then are decoded and md5-checked on the machine. Prints 'OK <file> <md5>' per file."""
import argparse
import base64
import gzip
import hashlib
import subprocess
import sys

FILES = ["drifttrader/trader.py", "research/flushfade/fundlive.py", "research/flushfade/fundxv.py"]


def ex(mid, app, cmd):
    r = subprocess.run(["fly", "machine", "exec", mid, cmd, "-a", app], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"fly machine exec failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mid")
    ap.add_argument("--app", default="mzfq-drift")
    ap.add_argument("--dest", default="/data/drift")
    ap.add_argument("--files", default=",".join(FILES), help="comma-separated repo paths")
    a = ap.parse_args()
    dest = a.dest.rstrip("/")
    ex(a.mid, a.app, f"mkdir -p {dest}")
    for f in [x for x in a.files.split(",") if x]:
        raw = open(f, "rb").read()
        want = hashlib.md5(raw).hexdigest()
        b = base64.b64encode(gzip.compress(raw)).decode()
        name = f.rsplit("/", 1)[1]
        tmp = f"{dest}/{name}.b64"
        ex(a.mid, a.app, f"rm -f {tmp}")
        for i in range(0, len(b), 6000):
            ex(a.mid, a.app, f"sh -c 'printf %s {b[i:i + 6000]} >> {tmp}'")
        got = ex(a.mid, a.app, f"sh -c 'base64 -d {tmp} | gunzip > {dest}/{name} && rm {tmp} && md5sum {dest}/{name}'")
        ok = got.split()[0] == want if got else False
        print(("OK " if ok else "MISMATCH ") + name, want[:8], flush=True)
        if not ok:
            sys.exit(f"md5 mismatch on {name}: machine says {got}")


if __name__ == "__main__":
    main()
