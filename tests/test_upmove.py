import json
import os
import random
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "upmove"))
import build_table as bt  # noqa: E402
import models as md  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402


def _pool(rnd, n_slots=90, pull_at=None):
    # [sec, slot, payer, tokD, solD, tok_after, sol_after]
    tok, sol = 1_000_000.0, 40.0
    rows = [[0, 100, "cr", tok, sol, tok, sol]]
    for s in range(101, 101 + n_slots):
        if pull_at and s == pull_at:
            dt_, ds = -tok * 0.9, -sol * 0.9
            tok, sol = tok + dt_, sol + ds
            rows.append([(s - 100) * 0.4, s, "cr", dt_, ds, tok, sol])
            continue
        for _ in range(rnd.randint(1, 3)):
            d = rnd.uniform(-0.6, 0.65)
            dt_ = -tok * d / (sol + d) if d > 0 else tok * (-d) / (sol + d)
            sol, tok = sol + d, tok + dt_
            rows.append([(s - 100) * 0.4, s, "w%d" % rnd.randint(0, 40), dt_, d, tok, sol])
    return rows


def _write(tmp_path, n=80, seed=1):
    rnd = random.Random(seed)
    f = tmp_path / "f.jsonl"
    with open(f, "w") as fh:
        for i in range(n):
            ct = 1_760_000_000 + i * 3600
            rec = {"txs": _pool(rnd, pull_at=150 if i % 10 == 0 else None), "create_ts": ct}
            fh.write(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": ct, "rec": rec}) + "\n")
    return f


def test_table_labels_and_causality(tmp_path, capsys):
    f = _write(tmp_path)
    out = tmp_path / "t.npz"
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    bt.main(["--flows", str(f), "--out", str(out)])
    assert (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES) == saved
    text = capsys.readouterr().out
    assert "TABLE:" in text and "UNIVARIATE SCAN" in text and "size 2%" in text
    z = np.load(out)
    X, feats = z["X"], list(z["feats"])
    assert X.shape[1] == len(bt.FEATS) == len(feats) and len(X) > 1000
    assert np.isfinite(X).all()
    assert z["trap2"].sum() > 0                          # the pulled pools give traps
    # label = end-of-N+h price over end-of-N price: re-derive one row from the raw path
    t = {k: z[k] for k in z.files}
    r = bt.returns(t, 3, 0.02, t["sol0"])
    ok = ~np.isnan(r)
    assert ok.sum() > 0 and (r[ok] >= -1).all()
    # sized at a bigger size is never better than at a smaller one (impact)
    r5 = bt.returns(t, 3, 0.005, t["sol0"])
    both = ok & ~np.isnan(r5) & (t["trap3"] == 0)
    assert (r[both] <= r5[both] + 1e-12).all()
    # causality: features of a row must not change when the pool's future is cut off
    rnd = random.Random(1)
    rows = _pool(rnd)
    full = bt.pool_table({"txs": rows}, 1_760_000_000, {}, None, 450)
    cut_slot = 140
    part = bt.pool_table({"txs": [x for x in rows if x[1] <= cut_slot + 4]}, 1_760_000_000, {}, None, 450)
    fa = {m[0]: r_ for r_, m in zip(full[0], full[1])}
    pa = {m[0]: r_ for r_, m in zip(part[0], part[1])}
    common = [s for s in pa if s <= cut_slot]
    assert common
    for s in common:
        assert fa[s] == pa[s]


def test_models_walk_forward(tmp_path, capsys):
    f = _write(tmp_path, n=120, seed=2)
    out = tmp_path / "t.npz"
    bt.main(["--flows", str(f), "--out", str(out)])
    capsys.readouterr()
    md.main(["--table", str(out), "--specs", "3:0.02,2:0.005", "--blocks", "3", "--max-iter", "20",
             "--tree-depth", "2", "--top-rules", "2"])
    text = capsys.readouterr().out
    assert "SPEC hold 3  size 2% of pool SOL" in text and "SHUF" in text and "VERDICT hold 3 size 2%" in text
    assert "RULES" in text and "permutation importance" in text and "SUMMARY:" in text
    md.main(["--table", str(out), "--specs", "3:0.005", "--blocks", "3", "--max-iter", "20", "--tree-depth", "2",
             "--target", "cls"])
    text = capsys.readouterr().out
    assert "classifier P(net SOL > 0)" in text and "VERDICT hold 3 size 0.5%" in text


def test_take_one_position_per_pool():
    pool = np.array([0, 0, 0, 1, 1])
    slot = np.array([10, 12, 15, 10, 11])
    keep = md.take(np.arange(5), pool, slot, 3)
    # pool 0: buy 11..14 -> slot 12 (buy 13) blocked, slot 15 (buy 16) ok; pool 1: 10 ok, 11 blocked
    assert sorted(slot[keep].tolist()) == [10, 10, 15]
