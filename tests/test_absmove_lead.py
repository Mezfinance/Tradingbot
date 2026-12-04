"""12-03: abs-move lead check (breadth, direction, entry lag) on a merged flows file."""
import json
from tradingbot import flurry_study as fl
from tradingbot import absmove_lead as al
from tests.test_flurry_study import _cre_front


def test_breadth_flags_one_pool_carrying_the_band():
    rows = [("A", "a", 3.0)] + [("B%d" % i, "b%d" % i, -0.01) for i in range(9)]
    b = al.breadth(rows)
    assert b["pools"] == 10 and b["top1_share"] == 100.0
    assert b["mean"] > 0 and b["ex_top1"] < 0 and b["median"] < 0


def test_main_reports_bands_directions_and_offsets(tmp_path):
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i),
                                     "rec": _cre_front(i)}) + "\n" for i in range(4)))
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    text = al.main(["--flows", str(p), "--holds", "1-2", "--min-sol-res", "20"])
    assert (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES) == saved       # globals restored
    assert "band 20-30%  UP" in text and "band 30-inf%  DOWN" in text
    assert "pull_guard ON" in text and "N+3   h2" in text
    up30 = text.split("band 30-inf%  UP")[1].split("==")[1]
    assert "in 4 pools" in "band 30-inf%  UP" + text.split("band 30-inf%  UP")[1].split("\n")[0]


def test_stress_impact_and_slippage():
    rows = [("A", "a", 0.09, (1.10, 20.0, 20.0)), ("B", "b", -1.0, None)]
    s = al.stressed(rows, 0.01, slip=0.02)
    assert abs(s[0] - 0.07) < 1e-12 and s[1] == -1.0
    imp = al.stressed(rows, 0.01, size=0.5)
    assert imp[1] == -1.0 and 0.0 < imp[0] < 0.09          # 1.10 / (1.025 * 1.0275) - 1.01 ~ +3.4%
    assert abs(imp[0] - (1.10 / (1.025 * (1 + 0.55 / 20)) - 1.01)) < 1e-12


def test_combined_first_file_wins_and_trims_capture_tails(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    cap = {"create_ts": 1.0, "txs": [[0, s, "w", 1e-9, 0, 1, 1] for s in range(10)]
           + [[0, s, None, 0.0, 0, 1, 1] for s in range(6)]}          # Helius anchors stop at slot 5
    a.write_text(json.dumps({"pool": "P0", "token_mint": "M0", "create_ts": 1.0, "rec": cap}) + "\n")
    b.write_text("".join(json.dumps({"pool": p, "token_mint": "M", "create_ts": 2.0, "rec": _cre_front(2)}) + "\n"
                         for p in ("P0", "P1")))
    c = al.Combined([str(a), str(b)])
    assert [m["pool"] for m in c.metas] == ["P0", "P1"] and c.per_file[1][2] == 1
    assert max(t[1] for t in c.get("P0")["txs"]) == 5                  # cut at the last anchor
    assert c.get("P1")["txs"] == _cre_front(2)["txs"]                   # Helius-only rec untouched


def test_export_cache(tmp_path):
    import sqlite3
    db = tmp_path / "watch.db"
    con = sqlite3.connect(db)
    con.execute(fl.SCHEMA)
    con.execute("INSERT INTO watch_flurry VALUES(?,?,?)", ("PX", json.dumps(_cre_front(3)), 0))
    con.execute("INSERT INTO watch_flurry VALUES(?,?,?)", ("PY", json.dumps({"txs": []}), 0))
    con.commit()
    out = tmp_path / "cache.jsonl"
    assert al.main(["--export-cache", str(db), "--out", str(out)]) == 1
    text = al.main(["--flows", str(out), "--holds", "1"])
    assert "1 pools, 1 new" in text


def test_band_sweep_runs_and_ranks(tmp_path):
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i),
                                     "rec": _cre_front(i)}) + "\n" for i in range(4)))
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    text = al.main(["--flows", str(p), "--band-sweep", "--sweep-side", "up", "--min-n", "1", "--min-pools", "1"])
    assert (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES) == saved
    assert "BAND SWEEP" in text and "== hold 2:" in text and "== hold 3:" in text
    assert "30-inf%" in text and "per file, top" in text
    down = al.main(["--flows", str(p), "--band-sweep"])
    assert "side DOWN" in down


def test_dip_filters_features_and_render(tmp_path):
    # pool: trades at slots 0..4, then a 25% down move at 10, another at 12; quiet after
    def tx(slot, sol, tok, dtok=-1.0, dsol=0.1):
        return [0, slot, "w", dtok, dsol, tok, sol]
    sol, tok = 100.0, 1000.0
    txs = [tx(s, sol, tok) for s in range(5)]
    # price = sol/tok; a 25% drop keeping k: sol*0.866, tok/0.866
    f = 0.75 ** 0.5
    txs.append(tx(10, sol * f, tok / f, dtok=1.0, dsol=-1.0))
    txs.append(tx(12, sol * f * f, tok / f / f, dtok=1.0, dsol=-1.0))
    txs.append(tx(20, sol * f * f, tok / f / f))
    rec = {"create_ts": 1.0, "txs": txs}
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, 20.0
        ev = al.collect_dips({"P": rec}, [{"pool": "P", "token_mint": "M", "create_ts": 1.0}], 0.2, 0.3, (2, 3), 0.01)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    assert [e["gap"] for e in ev] == [None, 2]
    assert ev[0]["act"] == {5: 0, 10: 5, 20: 5}         # slots 0-4 traded, nothing in 5..9
    assert ev[1]["act"][5] == 1                          # the first dip's slot 10
    assert ev[0]["flat"][2] is False and ev[1]["flat"][3] is True
    lines = al.dip_filters(ev, (3,), 0.01, file_of={"P": "f"}, files=("f",))
    text = "\n".join(lines)
    assert "(a) traded slots in the 10 slots before N" in text and "first dip" in text and "flat hold" in text


def test_sized_frac_and_dip_size_sweep():
    rows = [("A", "a", 0.09, (1.10, 50.0, 50.0)), ("B", "b", -1.0, None)]
    r = al.sized_frac(rows, 0.01, 0.02)
    assert r[1] == -1.0 and abs(r[0] - (1.10 / (1.02 * (1 + 0.02 * 1.10)) - 1.01)) < 1e-12
    ev = [{"pool": "P%d" % i, "mint": "M", "mv": 0.25, "res": {2: (0.05, (1.06, 40.0, 41.0))},
           "act": {10: 7 if i % 2 else 2}, "gap": None, "flat": {2: False}} for i in range(6)]
    text = "\n".join(al.dip_size_sweep(ev, (2,), 0.01, file_of={"P%d" % i: "f.jsonl" for i in range(6)},
                                       files=("f.jsonl",)))
    assert "busy pools (>= 6 active slots in the 10 before N): n 3" in text
    assert " 2.0%" in text and " 0.0%" in text and "f 6" in text


def test_dip_pool_size_buckets_by_sol_at_n():
    ev = [{"pool": "P%d" % i, "mint": "M", "mv": 0.25, "res": {2: (0.05, (1.06, sol, sol))},
           "act": {10: 7}, "gap": None, "flat": {2: False}, "sol": sol}
          for i, sol in enumerate((30.0, 40.0, 150.0, 600.0))]
    text = "\n".join(al.dip_pool_size(ev, (2,), 0.01))
    assert "-- 20-50 SOL: n 2, pools 2 --" in text and "-- 100-200 SOL: n 1" in text
    assert "-- 500-inf SOL: n 1" in text and "-- 50-100 SOL: n 0" in text
    assert " 0.5%" in text and " 1.0%" in text and "#### busy pools" in text


def test_dip_pool_size_crosses_move_bands():
    ev = [{"pool": "P%d" % i, "mint": "M", "mv": mv, "res": {2: (0.05, (1.06, sol, sol))},
           "act": {10: 0}, "gap": None, "flat": {2: False}, "sol": sol}
          for i, (mv, sol) in enumerate(((0.12, 300.0), (0.15, 600.0), (0.25, 30.0), (0.35, 30.0)))]
    text = "\n".join(al.dip_pool_size(ev, (2,), 0.01, bands=[(0.1, 0.2), (0.2, 0.3), (0.3, float("inf"))]))
    b10 = text.split("DOWN 10-20%")[1].split("== hold")[0]
    assert "-- 200-500 SOL: n 1" in b10 and "-- 500-inf SOL: n 1" in b10 and "-- 20-50 SOL: n 0" in b10
    assert "-- 20-50 SOL: n 1" in text.split("DOWN 20-30%")[1].split("== hold")[0]
    assert "DOWN 30-inf%" in text
