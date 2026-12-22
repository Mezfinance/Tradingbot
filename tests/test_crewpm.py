import importlib.util
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GFD = os.path.join(HERE, "..", "research", "gradfilter")
sys.path.insert(0, HERE)
from test_gradfilter import gf, synth_pool  # noqa: E402

_spec = importlib.util.spec_from_file_location("crewpm", os.path.join(GFD, "crewpm.py"))
cp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cp)


def _setup(tmp_path):
    rng = random.Random(5)
    d = tmp_path / "d"
    d.mkdir()
    pools = []
    for i in range(160):
        p = synth_pool(i, rng, i % 2 == 0)
        p["trades"][-1][1] = p["mig_slot"]               # bundled
        p["early"].append([p["mig_bt"] + 1, p["mig_slot"] + 1, "y", 0.2, p["seed_sol"] + 0.7,
                           p["seed_tok"] * p["seed_sol"] / (p["seed_sol"] + 0.7)])
        pools.append(p)
    with open(d / "pools.jsonl", "w") as fh:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
    rows = tmp_path / "rows.jsonl"
    live = tmp_path / "live.jsonl"
    with open(rows, "w") as fr, open(live, "w") as fl:
        for i, p in enumerate(pools[:40]):
            cur = "C%d" % i
            fr.write(json.dumps({"kind": "garm_crew", "curve": cur, "pool": p["pool"], "mint": p["mint"],
                                 "slot": p["mig_slot"], "t": 1.79e9 + i, "match": True, "rts": 0.2, "top10": 0.3,
                                 "buys_in_slot": 1 + i % 3, "buy_sol_in_slot": 2.5, "big_buyers": i % 2,
                                 "crew_hits": [], "pool_in_sol": 0.4, "pool_read_lag": 1,
                                 "skip": "dry (GRAD_CREW_FIRE 0 or no --fire)"}) + "\n")
            pct = 30.0 if i % 2 == 0 else -40.0
            fr.write(json.dumps({"kind": "garm_crew_paper", "curve": cur, "mint": p["mint"], "slot": p["mig_slot"],
                                 "paper_pct": pct, "entry_slots_after_mig": 1, "entry_quote_sol": 68.4,
                                 "entry_boost_sol": 16.6}) + "\n")
            fl.write(json.dumps(dict(p, curve=cur)) + "\n")
        fr.write(json.dumps({"kind": "garm_crew", "curve": "X", "slot": 9, "match": False,
                             "skip": "not bundled (no curve buy in the migration slot)"}) + "\n")
    return d, rows, live


def test_paper_fetch_report(tmp_path, capsys):
    d, rows, live = _setup(tmp_path)
    cp.main(["paper", "--rows", str(rows), "--dir", str(d)])
    out = capsys.readouterr().out
    for k in ("FUNNEL", "PAPER TRADES (40", "PAPER SUMMARY", "BACKTEST tester cell", "splits"):
        assert k in out, k
    cp.main(["fetch", "--rows", str(rows), "--live", str(tmp_path / "none.jsonl")])
    out = capsys.readouterr().out
    assert "to fetch 40" in out and "nothing spent" in out
    cp.main(["report", "--rows", str(rows), "--dir", str(d), "--live", str(live), "--shuffles", "5"])
    out = capsys.readouterr().out
    for k in ("A. SAME TRADE", "model vs paper on 40", "B. ENTRY FEATURES", "C1. RULES PICKED ON THE PAPER",
              "SHUFFLE", "C2. RULES PICKED ON BACKTEST", "D. EXIT GRID", "tester now"):
        assert k in out, k


def test_feats_and_keep():
    rng = random.Random(1)
    p = synth_pool(0, rng, True)
    p["trades"][-1][1] = p["mig_slot"]
    b = gf.bund_info(p, [], [])
    f = cp.feats(p, b)
    assert f["slot_buyers"] == 1 and f["slot_buy_sol"] > 0 and f["pool_mig_txs"] == 1
    assert cp._keep({"x": 2}, ("x", ">=", 1)) and not cp._keep({"x": None}, ("x", "<=", 1))



def test_payer_cmd(tmp_path, capsys):
    d, rows, live = _setup(tmp_path)
    cp.main(["payer", "--dir", str(d), "--shuffles", "5"])
    out = capsys.readouterr().out
    for k in ("gradfilter loaded from", "set A tester cell", "set B no big-buy skip", "payer bought  YES  half 1",
              "shuffled labels", "did the payer SELL"):
        assert k in out, k
