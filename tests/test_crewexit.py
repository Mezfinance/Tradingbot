import importlib.util
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GFD = os.path.join(HERE, "..", "research", "gradfilter")
sys.path.insert(0, HERE)
sys.path.insert(0, GFD)
from test_gradfilter import synth_pool  # noqa: E402

_spec = importlib.util.spec_from_file_location("crewexit", os.path.join(GFD, "crewexit.py"))
ce = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ce)

F = 0.0125
B0, Q0, VQ = 2.0e8, 68.4, 16.6


def _tok():
    sn = 0.5 * (1 - F)
    return B0 * sn / (Q0 + VQ + sn)


def _val(q, b, tok):
    return (q + VQ) * tok * (1 - F) / (b + tok * (1 - F))


def _states(kind, es, t0):
    """kind 'dump': falls to ~-75% by 100 s and stays; 'pump': +20% by 100 s, back to +5% at 300 s."""
    st = [[t0 - 1, es - 1, Q0, B0]]
    for i in range(1, 70):
        t = t0 + 5 * i
        if kind == "dump":
            q = Q0 * max(0.25, 1 - 0.0075 * 5 * i) if 5 * i <= 100 else Q0 * 0.25
        else:
            q = Q0 * (1 + 0.2 * min(5 * i, 100) / 100) if 5 * i <= 100 else Q0 * (1.2 - 0.15 * (5 * i - 100) / 200)
        k = Q0 * B0
        st.append([t, es + 5 * i, q, k / q])
    return st


def _setup(tmp_path):
    rows, paths = tmp_path / "rows.jsonl", tmp_path / "paths.jsonl"
    tok = _tok()
    t_start = 1797000000
    with open(rows, "w") as fr, open(paths, "w") as fp:
        for i in range(10):
            kind = "dump" if i % 3 == 0 else "pump"
            es, t0 = 1000 + 1000 * i, t_start + 600 * i
            st = _states(kind, es, t0)
            last = [s for s in st if s[0] - t0 <= 300][-1]
            pct = (_val(last[2], last[3], tok) - 0.5) / 0.5 * 100
            cur, pool, mint = "C%d" % i, "P%d" % i, "M%d" % i
            fr.write(json.dumps({"kind": "garm_crew", "curve": cur, "pool": pool, "mint": mint, "slot": es - 1,
                                 "t": t0, "match": True, "rts": 0.2, "top10": 0.25 if i % 2 else 0.33,
                                 "crew_top10_cut": 0.35, "skip": "dry"}) + "\n")
            fr.write(json.dumps({"kind": "garm_crew_paper", "paper_v": 2, "curve": cur, "entry_slot": es,
                                 "tokens": int(tok * 1e6), "entry_quote_sol": Q0, "entry_boost_sol": VQ,
                                 "paper_pct": round(pct, 2)}) + "\n")
            fp.write(json.dumps({"pool": pool, "mint": mint, "entry_slot": es, "t0": t0, "states": st}) + "\n")
        # refused + old cut + old paper version: all left out
        fr.write(json.dumps({"kind": "garm_crew", "curve": "R", "pool": "PR", "t": t_start, "match": True,
                             "crew_top10_cut": 0.35}) + "\n")
        fr.write(json.dumps({"kind": "garm_crew_paper", "paper_v": 2, "curve": "R", "paper_refused": "late: x",
                             "would_pct": -50}) + "\n")
        fr.write(json.dumps({"kind": "garm_crew", "curve": "O", "pool": "PO", "t": t_start, "match": True,
                             "crew_top10_cut": 0.5}) + "\n")
        fr.write(json.dumps({"kind": "garm_crew_paper", "paper_v": 2, "curve": "O", "paper_pct": 99}) + "\n")
    return rows, paths


def test_report_and_fetch_dry(tmp_path, capsys):
    rows, paths = _setup(tmp_path)
    ce.main(["fetch", "--rows", str(rows), "--paths", str(tmp_path / "none.jsonl"), "--since", "2026-12-01T00:00"])
    out = capsys.readouterr().out
    assert "filled paper trades 10" in out and "to fetch 10" in out and "nothing spent" in out
    ce.main(["report", "--rows", str(rows), "--paths", str(paths), "--since", "2026-12-01T00:00"])
    out = capsys.readouterr().out
    print(out)
    assert "path saved 10" in out
    assert "over 3 pts: 0" in out                       # replayed A matches the booked paper
    for k in ("ALL FILLED (n 10)", "TOP10 < 0.30 (n 5)", "A hold 300 s, no SL", "D hold 120 s, SL 30% from +2s",
              "EVERY TRADE", "worse than -60%"):
        assert k in out, k
    # dumps stop near -30% under D (next-state fill), not -75%
    line = [l for l in out.splitlines() if l.strip().startswith("12-") and " M0 " in l][0]
    d = float(line.split("|")[4].split()[0])
    assert -45 < d < -25, line


def test_walk_next_fill():
    path = [(0, 0.5), (1, 0.30), (3, 0.30), (4, 0.20), (10, 0.25)]
    nx, at, kind, t = ce.walk(path, 0.5, 300, 30, 2.0)
    assert kind == "sl" and t == 3 and round(at) == -40 and round(nx) == -60    # SL off before +2 s
    assert ce.walk(path, 0.5, 300, 0, 2.0)[2] == "hold"


class _RPC:
    def __init__(self, pages):
        self.pages, self.n = pages, 0

    def gtfa(self, addr, opts):
        self.n += 1
        return self.pages[self.n - 1]


def test_fetch_path_pages():
    def tx(bt, slot, q):
        return {"blockTime": bt, "slot": slot, "meta": {"postTokenBalances": [
            {"owner": "P", "mint": "M", "uiTokenAmount": {"amount": "200000000000000", "decimals": 6}},
            {"owner": "P", "mint": ce.gf.WSOL, "uiTokenAmount": {"amount": str(int(q * 1e9)), "decimals": 9}}]}}
    p1 = {"data": [tx(100, 9, 68), tx(101, 10, 69)], "paginationToken": "x"}
    p2 = {"data": [tx(200, 300, 70), tx(500, 900, 71)], "paginationToken": "y"}
    rpc = _RPC([p1, p2])
    st, pages, t0 = ce.fetch_path(rpc, "P", "M", 10, 330)
    assert pages == 2 and t0 == 101 and len(st) == 4 and st[-1][0] == 500


def test_backtest_block(tmp_path, capsys):
    from test_crewpm import _setup as cp_setup
    d, _rows, _live = cp_setup(tmp_path)
    rows, paths = _setup(tmp_path)
    ce.main(["report", "--rows", str(rows), "--paths", str(paths), "--since", "2026-12-01T00:00", "--dir", str(d)])
    out = capsys.readouterr().out
    assert "BACKTEST bundled set" in out and "top10 < 0.3 (n" in out and "D hold 120 s, SL 30% from +2s" in out
    assert "on a mark]" in out
