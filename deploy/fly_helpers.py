"""Back up the unused study helpers on Fly, prove the copies, then remove the machines (2027-01-02, Jerome's $685 bill).

On the Mac (stdlib, needs the `fly` CLI; run from the repo root, one step at a time):
  python3 deploy/fly_helpers.py scan    [names]         read only: how much data, where, what still runs, bucket reachable
  python3 deploy/fly_helpers.py net                     read only: GB sent / received since boot and right now, per
                                                        machine incl. the live ones, plus each live app's IPs
  python3 deploy/fly_helpers.py backup  [names] --go    stop the helper's own scripts, copy every file to the bucket, then
                                                        download each part again and compare every file (background)
  python3 deploy/fly_helpers.py status  [names]         progress; VERIFIED only when every file matched
  python3 deploy/fly_helpers.py pull    names --to DIR  copy verified parts to the Mac too (resumes, sha256 checked)
  python3 deploy/fly_helpers.py destroy [names] [--go]  only VERIFIED helpers whose files have not changed since;
                                                        without --go it only prints what it would remove
Restore on any machine of the app: python fly_helpers.py r-restore NAME DEST  (the same file, already on the helpers).

On the helper the same file runs as /tmp/.flybk/b.py (r-* commands). What is copied: every file on a mounted volume, in
/tmp /data /root /home /opt /srv /mnt /var/tmp /dev/shm, and anywhere else if written after the machine booted (so
image files are left out). Parts of ~400 MB raw, gzip tar, streamed to BUCKET_NAME under PREFIX/<name>/; finished parts
are recorded in the bucket, so a rerun continues where it stopped. Nothing here can touch a machine outside HELPERS."""
import base64
import gzip
import hashlib
import json
import os
import stat
import subprocess
import sys
import tarfile
import threading
import time

APP = "supermeme"
HELPERS = {  # most expensive first
    "washscan": "48ed5d06a73138", "hx3": "8576567a797008", "hx2": "185d092c7d05e8", "hx": "287e0e0c705358",
    "basisrev": "8e259ec736d608", "hmsurv": "84ed23ea03d938", "washhist": "83d325db77e968",
    "peekcopy": "819e52b9200d98", "cexarb": "2870320f731138", "s1y": "d8d10e7a6d7d58",
    "fundrift": "8432edc27d06d8", "s1x": "8432d5f2201ee8", "flush": "0807d7df747358",
    "cexwash": "e820901c5e63d8", "cexdex": "815616f992e458", "unlocks": "8ed972ead65d58"}
VOLUMES = {"peekcopy": "vol_4ql8n209nmjdojdr"}
KEEP = {"863746ae7e73e8", "2867654bd97568", "e82de00b19e7e8", "2870e94c112de8"}  # supermeme, shortbook, drift, ipo
LIVE = {"mzfq-drift": "e82de00b19e7e8", "shortbook-paper": "2867654bd97568", "supermeme": "863746ae7e73e8",
        "mzfq-ipo": "2870e94c112de8"}  # app -> machine; `net` only reads two /proc files there
PREFIX = "helper-backups/2027-01"
WORK = "/tmp/.flybk"
ROOTS = ["/tmp", "/data", "/root", "/home", "/opt", "/srv", "/mnt", "/var/tmp", "/dev/shm"]
SKIP = ("/proc", "/sys", "/dev", "/run", "/.fly", WORK)
PART_RAW = 400 << 20


# ---------------------------------------------------------------- on the helper

def boot_time():
    for line in open("/proc/stat"):
        if line.startswith("btime"):
            return float(line.split()[1])
    return 0.0


def volumes():
    """Mounted disks other than / (a Fly volume)."""
    root, out = os.stat("/").st_dev, []
    for line in open("/proc/mounts"):
        dev, mp, fs = line.split()[:3]
        mp = mp.replace("\\040", " ")
        if (fs in ("ext4", "xfs", "btrfs") and mp != "/" and os.path.isdir(mp) and not mp.startswith("/.fly")
                and os.stat(mp).st_dev != root):
            out.append(mp)
    return out


def under(p, d):
    return p == d or p.startswith(d.rstrip("/") + "/")


def walk(roots=None, boot=None, base="/"):
    """[(path, size, mtime_ns, 'f'|'l')] of everything to keep, plus unreadable directories."""
    roots = ROOTS + volumes() if roots is None else roots
    boot = boot_time() if boot is None else boot
    out, bad, seen = [], [], set()
    for start in [base] + [r for r in roots if os.path.isdir(r)]:
        for d, dirs, files in os.walk(start, onerror=lambda e: bad.append(str(e))):
            in_root = any(under(d, r) for r in roots)
            dirs[:] = sorted(x for x in dirs if not any(
                under(os.path.join(d, x), s) for s in SKIP) or under(os.path.join(d, x), "/dev/shm"))
            links = [x for x in dirs if os.path.islink(os.path.join(d, x))]
            for f in files + links:
                p = os.path.join(d, f)
                if p in seen:
                    continue
                try:
                    st = os.lstat(p)
                except OSError as e:
                    if os.path.lexists(p):
                        bad.append(str(e))
                    continue
                kind = "l" if stat.S_ISLNK(st.st_mode) else "f" if stat.S_ISREG(st.st_mode) else None
                if kind and (in_root or st.st_ctime > boot):
                    seen.add(p)
                    out.append((p, st.st_size, st.st_mtime_ns, kind))
    return sorted(out), bad


def procs():
    """The helper's own running programs (not init, sleep, Fly's agent or this script)."""
    me, out = {os.getpid(), os.getppid(), 1}, []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode("utf8", "replace").strip()
        except OSError:
            continue
        if int(pid) in me or not cmd or WORK in cmd or cmd.startswith(("/fly/", "/.fly", "sleep", "/bin/sleep",
                                                                      "/usr/bin/sleep")):
            continue
        out.append((int(pid), cmd))
    return out


def fix_env():
    """`fly machine exec` may not pass the app secrets: take them from the machine's first process if missing."""
    if os.environ.get("BUCKET_NAME"):
        return
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            env = dict(x.split("=", 1) for x in open(f"/proc/{pid}/environ").read().split("\0") if "=" in x)
        except (OSError, UnicodeDecodeError):
            continue
        if env.get("BUCKET_NAME"):
            os.environ.update({k: v for k, v in env.items() if k.startswith("AWS_") or k == "BUCKET_NAME"})
            return


def s3():
    fix_env()
    import boto3
    return boto3.client("s3", endpoint_url=os.environ.get("AWS_ENDPOINT_URL_S3"),
                        region_name=os.environ.get("AWS_REGION", "auto")), os.environ["BUCKET_NAME"]


def put(c, b, key, obj):
    c.put_object(Bucket=b, Key=key, Body=json.dumps(obj).encode())


def get(c, b, key):
    """None only when the object is really absent; any other error is raised, never read as 'absent'."""
    if not c.list_objects_v2(Bucket=b, Prefix=key, MaxKeys=1).get("Contents"):
        return None
    return json.loads(c.get_object(Bucket=b, Key=key)["Body"].read())


def r_scan(name):
    files, bad = walk()
    now, tops = time.time(), {}
    for p, n, _, _ in files:
        k = "/".join(p.split("/")[:3]) if p.count("/") > 2 else os.path.dirname(p) or "/"
        t = tops.setdefault(k, [0, 0])
        t[0] += n
        t[1] += 1
    print(f"== {name}: {len(files)} files, {sum(f[1] for f in files) / 1e9:.2f} GB, up "
          f"{(now - boot_time()) / 86400:.1f} days, volumes {volumes() or 'none'}")
    for k, (n, c) in sorted(tops.items(), key=lambda x: -x[1][0])[:6]:
        print(f"   {n / 1e6:10.1f} MB {c:6d} files  {k}")
    for p, n, _, _ in sorted(files, key=lambda f: -f[1])[:3]:
        print(f"     big: {n / 1e6:.1f} MB {p}")
    fresh = [f[0] for f in files if now - f[2] / 1e9 < 900]
    print(f"   written in the last 15 min: {len(fresh)} {fresh[:3]}")
    ps = procs()
    print(f"   running: {len(ps) or 'nothing'}")
    for pid, cmd in ps[:5]:
        print(f"     {pid} {cmd[:110]}")
    if bad:
        print(f"   UNREADABLE {len(bad)}: {bad[:2]}")
    try:
        c, b = s3()
        c.list_objects_v2(Bucket=b, Prefix=PREFIX, MaxKeys=1)
        print("   bucket: reachable")
    except Exception as e:  # noqa: BLE001
        print(f"   bucket: NOT reachable ({type(e).__name__})")


class HashReader:
    def __init__(self, f):
        self.f, self.h, self.n = f, hashlib.sha256(), 0

    def read(self, n=-1):
        d = self.f.read(n)
        self.h.update(d)
        self.n += len(d)
        return d


class HashWriter:
    """Pipe end for tarfile/gzip that also hashes the compressed bytes."""

    def __init__(self, f):
        self.f, self.h, self.n = f, hashlib.sha256(), 0

    def write(self, d):
        self.f.write(d)
        self.h.update(d)
        self.n += len(d)
        return len(d)

    def flush(self):
        self.f.flush()


def plan(files):
    """Group files into parts of ~PART_RAW; a bigger file gets a part of its own."""
    parts, cur, size = [], [], 0
    for f in files:
        if cur and size + f[1] > PART_RAW:
            parts.append(cur)
            cur, size = [], 0
        cur.append(f)
        size += f[1]
    return parts + ([cur] if cur else [])


def send_part(c, b, key, files):
    """Stream one tar.gz to the bucket. Returns its record with the sha256 of every file as it was read."""
    rfd, wfd = os.pipe()
    rf, wf = os.fdopen(rfd, "rb", buffering=1 << 20), os.fdopen(wfd, "wb", buffering=1 << 20)
    err = []

    def up():
        try:
            from boto3.s3.transfer import TransferConfig
            conf = TransferConfig(multipart_chunksize=16 << 20, max_concurrency=2, max_io_queue=4)
            c.upload_fileobj(rf, b, key, Config=conf)
        except Exception as e:  # noqa: BLE001
            err.append(e)
        finally:
            rf.close()
    t = threading.Thread(target=up)
    t.start()
    w, recs = HashWriter(wf), []
    try:
        with gzip.GzipFile(fileobj=w, mode="wb", compresslevel=1, mtime=0) as gz, \
                tarfile.open(fileobj=gz, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for p, _, _, kind in files:
                ti = tarfile.TarInfo(p.lstrip("/"))
                st = os.lstat(p)
                ti.mode, ti.mtime, ti.uid, ti.gid = st.st_mode & 0o7777, int(st.st_mtime), st.st_uid, st.st_gid
                if kind == "l":
                    ti.type, ti.linkname = tarfile.SYMTYPE, os.readlink(p)
                    tar.addfile(ti)
                    recs.append([p, 0, st.st_mtime_ns, "l:" + ti.linkname])
                    continue
                with open(p, "rb") as f:
                    ti.size = os.fstat(f.fileno()).st_size
                    hr = HashReader(f)
                    tar.addfile(ti, hr)
                recs.append([p, ti.size, st.st_mtime_ns, hr.h.hexdigest()])
        wf.close()
    except BaseException:
        # never finish an upload with a cut-off archive that looks whole: no part record is written for it
        try:
            wf.close()
        except OSError:
            pass
        t.join()
        if err:
            raise err[0]
        raise
    t.join()
    if err:
        raise err[0]
    return {"key": key, "bytes": w.n, "sha256": w.h.hexdigest(), "files": recs}


def check_part(c, b, rec):
    """Download the part again and compare the archive and every file in it with what was read from the disk."""
    hr = HashReader(c.get_object(Bucket=b, Key=rec["key"])["Body"])
    want, seen = {r[0].lstrip("/"): r for r in rec["files"]}, 0
    with tarfile.open(fileobj=hr, mode="r|gz") as tar:
        for ti in tar:
            r = want[ti.name]
            if ti.issym():
                ok = r[3] == "l:" + ti.linkname
            else:
                f, h = tar.extractfile(ti), hashlib.sha256()
                while True:
                    d = f.read(1 << 20)
                    if not d:
                        break
                    h.update(d)
                ok = ti.size == r[1] and h.hexdigest() == r[3]
            if not ok:
                raise ValueError(f"{ti.name} differs in {rec['key']}")
            seen += 1
    while hr.read(1 << 20):
        pass
    if seen != len(want) or hr.h.hexdigest() != rec["sha256"]:
        raise ValueError(f"{rec['key']}: {seen} of {len(want)} files, sha256 match {hr.h.hexdigest() == rec['sha256']}")


def changes(saved, files):
    """Files now on the disk that are missing from the backup or differ in size / time."""
    return [f[0] for f in files if f[0] not in saved
            or (f[3] == "f" and (saved[f[0]][1] != f[1] or saved[f[0]][2] != f[2]))]


def load_parts(c, b, base):
    st = get(c, b, f"{base}/index.json") or {"n": 0}
    return [get(c, b, f"{base}/rec-{i:04d}.json") for i in range(st["n"])]


def r_backup(name):
    import signal
    c, b = s3()
    base = f"{PREFIX}/{name}"
    c.delete_object(Bucket=b, Key=f"{base}/VERIFIED.json")
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid, cmd in procs():
            if "python" in cmd:
                print("stopping", pid, cmd[:100], flush=True)
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        time.sleep(10 if sig == signal.SIGTERM else 1)
    for rnd in range(3):
        recs = load_parts(c, b, base)
        saved = {f[0]: f for r in recs for f in r["files"]}  # a later part wins
        files, bad = walk()
        if bad:
            sys.exit(f"FAILED: unreadable {bad[:3]}")
        new = set(changes(saved, files))
        if not new:
            break
        parts = plan([f for f in files if f[0] in new])
        print(f"{len(files)} files {sum(f[1] for f in files) / 1e9:.2f} GB; {len(new)} to copy in {len(parts)} parts", flush=True)
        for p in parts:
            i, t0 = len(recs), time.time()
            rec = send_part(c, b, f"{base}/part-{i:04d}.tar.gz", p)
            check_part(c, b, rec)
            put(c, b, f"{base}/rec-{i:04d}.json", rec)
            recs.append(rec)
            put(c, b, f"{base}/index.json", {"n": len(recs)})
            print(f"part {i + 1}: {len(p)} files, {rec['bytes'] / 1e6:.0f} MB stored, checked, {time.time() - t0:.0f} s", flush=True)
    else:
        sys.exit("FAILED: files keep changing, something is still writing")
    put(c, b, f"{base}/VERIFIED.json", {"name": name, "t": time.time(), "files": len(files), "parts": len(recs),
                                         "raw": sum(f[1] for f in files), "stored": sum(r["bytes"] for r in recs)})
    print(f"VERIFIED {name}: {len(files)} files, {sum(f[1] for f in files) / 1e9:.2f} GB, every file read back and matched", flush=True)


def r_ready(name):
    """READY only if VERIFIED, every stored part is still there at its size, and nothing on the disk changed since."""
    c, b = s3()
    base = f"{PREFIX}/{name}"
    v = get(c, b, f"{base}/VERIFIED.json")
    if not v:
        return print("NOT READY: no verified backup")
    recs = load_parts(c, b, base)
    for r in recs:
        if c.head_object(Bucket=b, Key=r["key"])["ContentLength"] != r["bytes"]:
            return print("NOT READY: stored part has the wrong size", r["key"])
    files, bad = walk()
    ch = changes({f[0]: f for r in recs for f in r["files"]}, files)
    if ch or bad:
        return print(f"NOT READY: {len(ch)} files changed since the backup {ch[:3]} {bad[:2]}")
    print(f"READY {v['files']} files {v['raw'] / 1e9:.2f} GB in {len(recs)} parts")


def r_restore(name, dest):
    c, b = s3()
    for r in load_parts(c, b, f"{PREFIX}/{name}"):
        with tarfile.open(fileobj=c.get_object(Bucket=b, Key=r["key"])["Body"], mode="r|gz") as tar:
            for ti in tar:
                tar.extract(ti, dest, filter="tar")
        print("restored", r["key"], flush=True)


def r_link(name, i):
    c, b = s3()
    recs = load_parts(c, b, f"{PREFIX}/{name}")
    r = recs[int(i)]
    url = c.generate_presigned_url("get_object", Params={"Bucket": b, "Key": r["key"]}, ExpiresIn=6 * 3600)
    print("LINK " + json.dumps({"n": len(recs), "sha256": r["sha256"], "bytes": r["bytes"], "url": url}))


# ---------------------------------------------------------------- on the Mac

def ex(mid, cmd, timeout=180):
    r = subprocess.run(["fly", "machine", "exec", mid, cmd, "-a", APP, "--timeout", str(timeout)],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + ("\n" + r.stderr if r.returncode else "")).strip()


def parse_net(txt):
    """(bytes sent, bytes received, seconds up) from `cat /proc/net/dev /proc/uptime`; lo and dummy left out."""
    tx = rx = 0
    up, seen = None, False
    for line in txt.splitlines():
        name, sep, rest = line.partition(":")
        f = rest.split()
        if sep and len(f) >= 16 and f[0].isdigit():
            if not name.strip().startswith(("lo", "dummy")):
                seen, rx, tx = True, rx + int(f[0]), tx + int(f[8])
        elif len(line.split()) == 2 and line.replace(" ", "").replace(".", "").isdigit():
            up = float(line.split()[0])
    return (tx, rx, up) if seen and up else None


def net(run=subprocess.run):
    """Who sends the traffic: counters since boot, and a second read for the rate now. Changes nothing anywhere."""
    todo = [(a + " (live)", a, m) for a, m in LIVE.items()] + [(n, APP, m) for n, m in HELPERS.items()]

    def read(app, mid):
        r = run(["fly", "machine", "exec", mid, "cat /proc/net/dev /proc/uptime", "-a", app, "--timeout", "30"],
                capture_output=True, text=True)
        return parse_net(r.stdout), (r.stderr or r.stdout).strip()[-120:]

    first = {}
    print("first read...", flush=True)
    for n, app, mid in todo:
        first[n] = read(app, mid)
    rows = []
    print("second read...", flush=True)
    for n, app, mid in todo:
        a, (b, err) = first[n][0], read(app, mid)
        if not b:
            print(f"{n}: no reading: {err}", flush=True)
            continue
        dt = b[2] - a[2] if a else 0
        rows.append((b[0], n, b[1], b[2] / 86400, (b[0] - a[0]) / dt * 86400 if dt > 0 else None))
    print(f"\n{'machine':24s} {'sent GB':>9s} {'received GB':>12s} {'days up':>8s} {'sent GB/day avg':>16s} {'GB/day now':>11s}")
    for tx, n, rx, days, now in sorted(rows, reverse=True):
        print(f"{n:24s} {tx / 1e9:9.1f} {rx / 1e9:12.1f} {days:8.1f} {tx / 1e9 / days:16.2f} "
              f"{'?' if now is None else format(now / 1e9, '11.2f'):>11s}")
    for app in LIVE:
        r = run(["fly", "ips", "list", "-a", app], capture_output=True, text=True)
        print(f"\nIPs of {app}:\n{(r.stdout or r.stderr).strip()}", flush=True)
    print("\nDONE" if len(rows) == len(todo) else f"\n{len(todo) - len(rows)} machine(s) not read")


def install(mid):
    raw = open(os.path.abspath(__file__), "rb").read()
    z, want = base64.b64encode(gzip.compress(raw)).decode(), hashlib.md5(raw).hexdigest()
    cmds = [f"sh -c 'mkdir -p {WORK} && rm -f {WORK}/z'"]
    cmds += [f"sh -c 'printf %s {z[i:i + 6000]} >> {WORK}/z'" for i in range(0, len(z), 6000)]
    cmds += [f"sh -c 'base64 -d {WORK}/z | gunzip > {WORK}/b.py && md5sum {WORK}/b.py'"]
    for c in cmds:
        rc, out = ex(mid, c)
        if rc:
            return f"copy failed: {out[-300:]}"
    return "" if want in out else f"copy check failed: {out[-200:]}"


def mac(cmd, names, go, to):
    bad = [n for n in names if n not in HELPERS]
    if bad:
        sys.exit(f"not an unused helper: {bad}")
    assert not KEEP & set(HELPERS.values())
    fails = []
    for n in names or list(HELPERS):
        mid = HELPERS[n]
        if cmd in ("scan", "backup"):
            if cmd == "backup" and not go:
                print(f"{n}: would stop its scripts and back it up (add --go)")
                continue
            e = install(mid)
            if e:
                print(f"== {n}: {e}", flush=True)
                fails.append(n)
                continue
        if cmd == "scan":
            rc, out = ex(mid, f"python -u {WORK}/b.py r-scan {n}")
        elif cmd == "backup":
            rc, out = ex(mid, f"sh -c 'if [ -n \"$(python {WORK}/b.py r-busy)\" ]; then echo already running; else "
                              f"nohup python -u {WORK}/b.py r-backup {n} > {WORK}/log 2>&1 & echo started; fi'")
            out = f"{n}: {out}"
        elif cmd == "status":
            rc, out = ex(mid, f"tail -n 2 {WORK}/log")
            out = f"{n}: {out}"
        elif cmd == "pull":
            rc, out = pull(n, mid, to)
        elif cmd == "destroy":
            rc, out = destroy(n, mid, go)
        print(out, flush=True)
        if rc:
            fails.append(n)
    print("\nPROBLEM WITH: " + ", ".join(fails) if fails else "\nDONE")


def pull(n, mid, to):
    d, i, total = os.path.join(os.path.expanduser(to), n), 0, 1
    os.makedirs(d, exist_ok=True)
    while i < total:
        rc, out = ex(mid, f"python {WORK}/b.py r-link {n} {i}")
        line = next((x for x in out.splitlines() if x.startswith("LINK ")), None)
        if not line:
            return 1, f"{n}: no link for part {i}: {out[-200:]}"
        r = json.loads(line[5:])
        total, f = r["n"], os.path.join(d, f"part-{i:04d}.tar.gz")
        if not (os.path.exists(f) and sha(f) == r["sha256"]):
            subprocess.run(["curl", "-sS", "--fail", "--retry", "5", "-C", "-", "-o", f + ".tmp", r["url"]])
            if not os.path.exists(f + ".tmp") or sha(f + ".tmp") != r["sha256"]:
                if os.path.exists(f + ".tmp") and os.path.getsize(f + ".tmp") >= r["bytes"]:
                    os.remove(f + ".tmp")
                return 1, f"{n}: part {i} incomplete, run the same command again"
            os.replace(f + ".tmp", f)
        print(f"{n}: part {i + 1} of {total} on the Mac, checked", flush=True)
        i += 1
    return 0, f"{n}: all {total} parts on the Mac in {d}"


def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for d in iter(lambda: f.read(1 << 20), b""):
            h.update(d)
    return h.hexdigest()


def destroy(n, mid, go):
    rc, out = ex(mid, f"python {WORK}/b.py r-ready {n}")
    line = out.splitlines()[-1] if out else ""
    if rc or not line.startswith("READY "):
        return 1, f"{n}: KEPT. {out[-250:]}"
    if not go:
        return 0, f"{n} {mid}: {line}; would be deleted" + (f" with volume {VOLUMES[n]}" if n in VOLUMES else "")
    r = subprocess.run(["fly", "machine", "destroy", mid, "-a", APP, "--force"], capture_output=True, text=True)
    if r.returncode:
        return 1, f"{n}: delete failed: {(r.stdout + r.stderr)[-250:]}"
    msg = f"{n} {mid}: deleted"
    if n in VOLUMES:
        time.sleep(10)
        r = subprocess.run(["fly", "volumes", "destroy", VOLUMES[n], "-a", APP, "--yes"], capture_output=True, text=True)
        msg += f", volume {VOLUMES[n]} " + ("deleted" if not r.returncode else "NOT deleted: " + r.stderr[-200:])
    return r.returncode, msg


def r_busy():
    me = {os.getpid(), os.getppid()}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            a = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        except OSError:
            continue
        if int(pid) not in me and b"r-backup" in a:
            print("busy")
            return


def main(a):
    if not a:
        sys.exit(__doc__)
    if a[0].startswith("r-"):
        return {"r-scan": r_scan, "r-backup": r_backup, "r-ready": r_ready, "r-restore": r_restore,
                "r-link": r_link, "r-busy": r_busy}[a[0]](*a[1:])
    if a[0] == "net":
        return net()
    if a[0] not in ("scan", "backup", "status", "pull", "destroy"):
        sys.exit(__doc__)
    to = a[a.index("--to") + 1] if "--to" in a else "~/fly-helper-backups"
    mac(a[0], [x for x in a[1:] if not x.startswith("--") and x != to], "--go" in a, to)


if __name__ == "__main__":
    main(sys.argv[1:])
