"""crewtp.py (01-01): TP x backstop on longer pool paths; live rule = crewreplay.replay, fetch resumes, report runs."""
import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "gradfilter"))
sys.path.insert(0, os.path.dirname(__file__))
import crewreplay as cr  # noqa: E402
import crewtp as ct  # noqa: E402
import test_crewbest as tb  # noqa: E402


def _full(rng, n=1500):
    st = tb._path(rng, n)
    return [[s[0], s[1], s[2], s[3]] for s in st]


def _setup(tmp, n=10):
    rng = random.Random(11)
    rows, paths, full = [], [], {}
    for k in range(n):
        st = _full(rng)
        t = 1.8e9 - 86400 + k * 3600
        st = [[t + (s[0] - st[0][0]) if s[0] else None] + s[1:] for s in st]
        base = [s for s in st if (s[0] or t) <= t + 930]
        pool = "P%02d" % k
        full[pool] = st
        rows.append({"kind": "garm_crew", "t": t, "match": True, "skip": "dry", "pool": pool, "mint": "M%02d" % k,
                     "slot": 1000, "rts": 0.1,
                     # one candidate refused by the min_out guard (no bag), priced guard-off in its own section
                     "min_out": 10 ** 15 if k == 3 else None})
        paths.append({"pool": pool, "states": base, "credits": 300})
    # a live bundle trade since --live-since with no saved path, and a live no-bag (6040)
    t = 1.8e9
    st = _full(rng)
    st = [[t + (s[0] - st[0][0]) if s[0] else None] + s[1:] for s in st]
    full["LIVE1"] = st
    rows.append({"kind": "garm_trade", "crew": True, "t": t, "pool": "LIVE1", "mint": "ML1", "slot": 1000,
                 "tokens": 0, "landed_slot": 1001, "true_net_sol": -0.0005})
    rp, pp = os.path.join(tmp, "rows.jsonl"), os.path.join(tmp, "paths.jsonl")
    open(rp, "w").write("".join(json.dumps(r) + "\n" for r in rows))
    open(pp, "w").write("".join(json.dumps(r) + "\n" for r in paths))
    return rp, pp, full


class FakeRPC:
    full = {}
    calls = []

    def __init__(self, rps, cap):
        self.credits = 0

    def gtfa(self, pool, opts):
        FakeRPC.calls.append(pool)
        flt = opts["filters"]
        st = FakeRPC.full[pool]
        if "slot" in flt:
            rows = [s for s in st if s[1] >= flt["slot"]["gte"]]
        else:
            rows = [s for s in st if (s[0] or 0) >= flt["blockTime"]["gte"]]
        off = int(opts.get("paginationToken") or 0)
        page = rows[off:off + 100]
        self.credits += 10
        return {"data": [{"blockTime": s[0], "slot": s[1], "st": (s[2], s[3])} for s in page],
                "paginationToken": str(off + 100) if off + 100 < len(rows) else None}


def test_live_rule_equals_replay():
    rng = random.Random(4)
    a = ct.base_args(type("o", (), {"rows": "x", "since": "2000-01-01T00:00", "check": ""}))
    n = 0
    for k in range(30):
        rec = {"states": _full(rng, 400)}
        j = {"pool": "p", "mint": "m", "mig_slot": 1000, "t": 0.0, "min_out": None, "live": False}
        t, why = ct.value_path(j, rec, a)
        assert t is not None, why
        res, _ = cr.replay(j, rec, a)
        got = ct.sim(t, ct.LIVE, a)
        assert got is not None and abs(got[0] - res["net"]) < 1e-9
        n += 1
    assert n == 30


def test_fetch_resume_and_report(tmp_path, monkeypatch, capsys):
    tmp = str(tmp_path)
    rp, pp, full = _setup(tmp)
    FakeRPC.full, FakeRPC.calls = full, []
    monkeypatch.setattr(ct.gf, "RPC", FakeRPC)
    monkeypatch.setattr(ct.gf, "pool_state", lambda tx, pool, mint: tx["st"])
    base = ["--rows", rp, "--since", "2000-01-01T00:00", "--check", "", "--live-since", "2027-01-01T00:00",
            "--paths", pp, "--dir", os.path.join(tmp, "tp"), "--marks-dir", os.path.join(tmp, "none")]
    ct.main(["fetch"] + base)
    out = capsys.readouterr().out
    assert FakeRPC.calls == [] and "nothing spent" in out
    ct.main(["fetch", "--go"] + base)
    n1 = len(FakeRPC.calls)
    assert n1 > 0
    ct.main(["fetch", "--go"] + base)               # rerun: nothing left to fetch
    assert len(FakeRPC.calls) == n1
    capsys.readouterr()
    ct.main(["report"] + base)
    out = capsys.readouterr().out
    assert "MISMATCH" not in out
    for s in ("CHECK live settings", "LIVE NOW", "trail OFF, SL after 900 s OFF", "TOP 8 BY TOTAL", "LUCK CHECK",
              "PER COIN", "LIVE-TRADED", "MIN_OUT GUARD"):
        assert s in out, s
    assert "n/a" not in out.split("== TOP 8")[0], out   # every rule priced once the paths are fetched
    assert "M03" in out.split("MIN_OUT GUARD")[1]        # the guard-refused candidate is priced guard-off
    assert "NO-BAG CAUSES" in out and "REPLAY CORRECTION: 1 candidate" in out   # M03: min_out 1e15 is no real guard
