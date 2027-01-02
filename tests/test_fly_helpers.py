"""deploy/fly_helpers.py: the backup must read back whole, resume, notice changes and never touch a kept machine."""
import importlib.util
import io
import os
import pathlib

import pytest

spec = importlib.util.spec_from_file_location("fly_helpers", pathlib.Path(__file__).parents[1] / "deploy/fly_helpers.py")
fh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fh)


class S3:
    def __init__(self):
        self.o, self.fail_after = {}, None

    def put_object(self, Bucket, Key, Body):
        self.o[Key] = Body

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.o[Key])}

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.o[Key])}

    def delete_object(self, Bucket, Key):
        self.o.pop(Key, None)

    def list_objects_v2(self, Bucket, Prefix, MaxKeys=1000):
        return {"Contents": [{"Key": k} for k in self.o if k.startswith(Prefix)]}

    def upload_fileobj(self, f, b, key, Config=None):
        if self.fail_after is not None:
            if self.fail_after == 0:
                raise ConnectionError("cut")
            self.fail_after -= 1
        self.o[key] = f.read()


@pytest.fixture
def env(tmp_path, monkeypatch):
    import sys
    import types
    t = types.ModuleType("boto3.s3.transfer")
    t.TransferConfig = lambda **k: None
    for n, m in (("boto3", types.ModuleType("boto3")), ("boto3.s3", types.ModuleType("boto3.s3")), ("boto3.s3.transfer", t)):
        monkeypatch.setitem(sys.modules, n, m)
    d = tmp_path / "disk"
    (d / "a").mkdir(parents=True)
    for i in range(6):
        (d / "a" / f"{i}.bin").write_bytes(os.urandom(3000 + i))
    (d / "empty").write_bytes(b"")
    (d / "sp ace é").write_text("x")
    (d / "link").symlink_to("a/0.bin")
    (d / "dirlink").symlink_to("a")
    c = S3()
    monkeypatch.setattr(fh, "s3", lambda: (c, "b"))
    monkeypatch.setattr(fh, "procs", lambda: [])
    monkeypatch.setattr(fh.time, "sleep", lambda s: None)
    monkeypatch.setattr(fh, "PART_RAW", 7000)
    real = fh.walk
    monkeypatch.setattr(fh, "walk", lambda: real([str(d)], 0, str(d)))
    return d, c


def test_backup_restores_every_file(env, tmp_path, capsys):
    d, c = env
    fh.r_backup("x")
    fh.r_ready("x")
    assert "READY 10 files" in capsys.readouterr().out.splitlines()[-1]
    fh.r_restore("x", str(tmp_path / "back"))
    b = tmp_path / "back" / str(d).lstrip("/")
    for i in range(6):
        assert (b / "a" / f"{i}.bin").read_bytes() == (d / "a" / f"{i}.bin").read_bytes()
    assert os.readlink(b / "dirlink") == "a" and (b / "empty").exists() and (b / "sp ace é").read_text() == "x"


def test_cut_upload_is_not_verified_then_resumes(env, capsys):
    d, c = env
    c.fail_after = 1
    with pytest.raises(ConnectionError):
        fh.r_backup("x")
    fh.r_ready("x")
    assert "NOT READY" in capsys.readouterr().out
    first = c.o[f"{fh.PREFIX}/x/part-0000.tar.gz"]
    c.fail_after = None
    fh.r_backup("x")
    assert c.o[f"{fh.PREFIX}/x/part-0000.tar.gz"] is first
    fh.r_ready("x")
    assert capsys.readouterr().out.splitlines()[-1].startswith("READY")


def test_new_or_changed_or_damaged_blocks_delete(env, capsys):
    d, c = env
    fh.r_backup("x")
    (d / "late.txt").write_text("new")
    fh.r_ready("x")
    assert "NOT READY: 1 files changed" in capsys.readouterr().out
    fh.r_backup("x")
    k = f"{fh.PREFIX}/x/part-0000.tar.gz"
    c.o[k] = c.o[k][:-1]
    fh.r_ready("x")
    assert "NOT READY: stored part" in capsys.readouterr().out


def test_damaged_part_fails_check(env):
    d, c = env
    fh.r_backup("x")
    rec = fh.load_parts(c, "b", f"{fh.PREFIX}/x")[0]
    rec["files"][1][3] = "0" * 64
    with pytest.raises(ValueError):
        fh.check_part(c, "b", rec)


def test_only_unused_helpers(monkeypatch):
    assert len(fh.HELPERS) == 16 and not fh.KEEP & set(fh.HELPERS.values())
    with pytest.raises(SystemExit):
        fh.mac("destroy", ["red-thunder-9592"], True, "x")
    ran = []
    monkeypatch.setattr(fh, "ex", lambda mid, cmd, timeout=0: (0, "NOT READY: no verified backup"))
    monkeypatch.setattr(fh.subprocess, "run", lambda *a, **k: ran.append(a))
    assert fh.destroy("hx", fh.HELPERS["hx"], True)[0] == 1 and not ran


def test_net_reads_counters_and_only_reads(capsys):
    calls, t = [], [0]

    class R:
        returncode, stderr = 0, ""

        def __init__(self, out):
            self.stdout = out

    def run(cmd, **k):
        calls.append(cmd)
        if cmd[1] == "ips":
            return R("v4 209.0.0.1 egress")
        t[0] += 10
        return R("Inter-|   Receive  |  Transmit\n face |bytes packets\n"
                 "    lo: 999 0 0 0 0 0 0 0 999 0 0 0 0 0 0 0\n"
                 f"  eth0: 5000000000 1 0 0 0 0 0 0 {t[0] * 10**9} 1 0 0 0 0 0 0\n{86400 + t[0]}.50 99.1\n")

    fh.net(run)
    out = capsys.readouterr().out
    assert "DONE" in out and "209.0.0.1" in out and "mzfq-drift (live)" in out
    assert "86400.00" in out  # 1 GB per second between the two reads
    for c in calls:
        assert c[1:3] == ["ips", "list"] or (c[1:3] == ["machine", "exec"] and c[4] == "cat /proc/net/dev /proc/uptime")
    assert fh.parse_net("garbage") is None
