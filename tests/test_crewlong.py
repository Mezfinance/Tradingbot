"""crewlong.py (01-01): long-hold marks for the bundle candidates; fetch resumes, report runs, pricing = replay."""
import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "gradfilter"))
sys.path.insert(0, os.path.dirname(__file__))
import crewlong as cl  # noqa: E402
import test_crewbest as tb  # noqa: E402


class FakeRPC:
    def __init__(self, rps, cap):
        self.credits, self.cap = 0, cap


def _setup(tmp, n=12):
    rng = random.Random(5)
    rows, paths = [], []
    for k in range(n):
        st = tb._path(rng, 320)
        t = 1.8e9 - 86400 + k * 3600
        st = [[t + (s[0] - st[0][0]) if s[0] else None] + s[1:] for s in st]
        rows.append({"kind": "garm_crew", "t": t, "match": True, "skip": "dry", "pool": "P%02d" % k,
                     "mint": "M%02d" % k, "slot": 1000, "rts": [0.03, 0.08, 0.2, None][k % 4]})
        paths.append({"pool": "P%02d" % k, "states": st})
    rp, pp = os.path.join(tmp, "rows.jsonl"), os.path.join(tmp, "paths.jsonl")
    open(rp, "w").write("".join(json.dumps(r) + "\n" for r in rows))
    open(pp, "w").write("".join(json.dumps(r) + "\n" for r in paths))
    return rp, pp, {p["pool"]: p["states"] for p in paths}


def test_fetch_resume_and_report(tmp_path, monkeypatch, capsys):
    tmp = str(tmp_path)
    rp, pp, states = _setup(tmp)
    calls = []

    def point(rpc, pool, mint, ts):
        calls.append((pool, ts))
        last = states[pool][-1]
        rpc.credits += 10
        return [ts, last[1] + 100, last[2] * 1.5, last[3] / 1.6]

    monkeypatch.setattr(cl.gf, "pool_point", point)
    monkeypatch.setattr(cl.gf, "RPC", FakeRPC)
    monkeypatch.setattr(cl.time, "time", lambda: 1.8e9 + 86400)
    base = ["--rows", rp, "--since", "2000-01-01T00:00", "--paths", pp, "--dir", os.path.join(tmp, "cl"),
            "--groups", "check,held,trail,sl"]
    cl.main(["fetch"] + base)
    assert calls == []                              # estimate only without --go
    out = capsys.readouterr().out
    assert "nothing spent" in out
    cl.main(["fetch", "--go"] + base)
    n1 = len(calls)
    assert n1 > 0 and n1 % len(cl.MARKS) == 0
    cl.main(["fetch", "--go"] + base)               # rerun: everything saved, no new reads
    assert len(calls) == n1
    capsys.readouterr()
    cl.main(["report"] + base)
    out = capsys.readouterr().out
    for s in ("PER COIN", "PEAK PER COIN", "BY RTS", "2x / 3x", "DOWN 90%", "TOTAL SOL BY HOLD", "ONE BAG AT A TIME", "CAVEAT"):
        assert s in out, s


def test_path_value_equals_replay_at_the_hold():
    tmp = "/tmp"
    rng = random.Random(9)
    a = cl.base_args(type("o", (), {"rows": "x", "since": "2000-01-01T00:00"}))
    for k in range(20):
        st = tb._path(rng, 300)
        j = {"pool": "p", "mint": "m", "mig_slot": 1000, "t": 0.0, "min_out": None, "live": False}
        t = cl.entry_info(j, {"states": st}, a)
        if not t or t["group"] != "held":
            continue
        v = [x for s, x in t["path"] if s <= a.hold][-1]
        assert abs((v - a.size - a.fixed) - t["net"]) < 1e-9
