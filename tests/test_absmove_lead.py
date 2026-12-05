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


def _sell_to(sol, tok, drop):
    k = sol * tok
    f = (1 - drop) ** 0.5
    return sol * f, k / (sol * f)


def test_backrun_entries_use_intra_slot_order():
    sol, tok = 100.0, 1000.0
    p0 = sol / tok
    txs = [[0, s, "w%d" % s, -1.0, 0.01, tok, sol] for s in range(10)]
    s1, t1 = _sell_to(sol, tok, 0.25)                   # trigger tx: -25%
    s2, t2 = _sell_to(sol, tok, 0.28)                   # slot keeps falling
    txs += [[0, 10, "a", 1.0, -1.0, t1, s1], [0, 10, "b", 1.0, -1.0, t2, s2], [0, 10, "c", 1.0, -0.5, t2, s2]]
    s3, t3 = _sell_to(sol, tok, 0.20)                   # recovers in N+1..
    txs += [[0, 11, "d", -1.0, 1.0, t3, s3], [0, 12, "e", -1.0, 0.1, t3, s3], [0, 13, "f", -1.0, 0.1, t3, s3]]
    rec = {"create_ts": 1.0, "txs": txs}
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, 20.0
        ev, st = al.collect_backrun({"P": rec}, [{"pool": "P", "token_mint": "M"}], 0.2, 0.3, (2,), 0.0)
        merge = {"txs": txs + [[0, 5, None, 0.0, 0.0, tok, sol]]}
        _, st2 = al.collect_backrun({"P": merge}, [{"pool": "P", "token_mint": "M"}], 0.2, 0.3, (2,), 0.0)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    assert st["events"] == 1 and st2["pools_merge"] == 1 and st2["events"] == 0
    e = ev[0]
    px = s3 / t3
    right = e["res"][("right after the sell (same slot)", 2)][0]
    nplus1 = e["res"][("N+1 (front, = end of N)", 2)][0]
    later = e["res"][("3 txs later (same slot)", 2)][0]        # only 2 more txs in N -> end of N
    assert abs(right - (px / (s1 / t1) - 1)) < 1e-9 and abs(nplus1 - (px / (s2 / t2) - 1)) < 1e-9
    assert later == nplus1 and nplus1 > right                    # the slot kept falling: N+1 was the better entry
    assert e["rest"] < 0 and e["act"][10] == 10
    text = "\n".join(al.dip_backrun(ev, st, (2,), 0.0))
    assert "fell further 100%" in text and "entry right after the sell (same slot): n 1" in text


def test_multi_dips_two_slot_slide_fires_once_and_one_slot_dip_is_tagged_single():
    """12-04: a 12% + 12% two-slot slide (~23%) is a 'new' span-2 event once; a one-slot 25% dip is 'single'."""
    def tx(slot, sol, tok, dtok=-1.0, dsol=0.1):
        return [0, slot, "w", dtok, dsol, tok, sol]
    sol, tok = 100.0, 1000.0
    txs = [tx(s, sol, tok) for s in range(5)]
    g = 0.88 ** 0.5                                     # price x0.88 per step, k kept
    txs.append(tx(10, sol * g, tok / g, dtok=1.0, dsol=-1.0))
    txs.append(tx(11, sol * g * g, tok / g / g, dtok=1.0, dsol=-1.0))
    txs.append(tx(12, sol * g * g * 0.99, tok / g / g / 0.99, dtok=1.0, dsol=-1.0))   # keeps sliding a little
    s2, t2 = sol * g * g * 0.99, tok / g / g / 0.99
    for s in range(13, 40):
        txs.append(tx(s, s2, t2))
    f = 0.75 ** 0.5                                     # one-slot 25% dip at 40
    txs.append(tx(40, s2 * f, t2 / f, dtok=1.0, dsol=-1.0))
    txs.append(tx(41, s2 * f, t2 / f))
    txs.append(tx(45, s2 * f, t2 / f))
    rec = {"create_ts": 1.0, "txs": txs}
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, 20.0
        ev = al.collect_multidips({"P": rec}, [{"pool": "P", "token_mint": "M", "create_ts": 1.0}], 0.2, 0.3,
                                  (2,), (2, 3), 0.01)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    new = [e for e in ev if e["kind"] == "new"]
    single = [e for e in ev if e["kind"] == "single"]
    assert len(new) == 1 and abs(new[0]["mv"] - 0.2256) < 0.001      # fires at slot 11, not again at 12
    assert len(single) == 1 and abs(single[0]["mv"] - 0.25) < 0.001
    text = "\n".join(al.multi_dips(ev, (2,), (2, 3), 0.01, file_of={"P": "f"}, files=("f",)))
    assert "span 2 active slots: new 1 events in 1 pools, single 1" in text and "new, sized" in text


def test_tp_exit_takes_profit_early_and_dodges_a_later_trap():
    """12-05: TP sells at the first of N+1/N+2 up >= target at that size, else holds to N+3."""
    leg = lambda g: (g, 100.0, 100.0)
    up_then_rug = {1: (0.04, leg(1.05)), 2: (0.0, leg(1.01)), 3: (-1.0, None)}
    assert al.tp_exit(up_then_rug, 0.01, 0.0, 0.02) == (0.04, 1)
    x, h = al.tp_exit(up_then_rug, 0.01, 0.005, 0.02)                 # at 0.5% of pool the impact still leaves > 2%
    assert h == 1 and 0.02 < x < 0.04
    assert al.tp_exit(up_then_rug, 0.01, 0.0, 0.05) == (-1.0, 3)       # target never hit -> held into the trap
    flat = {1: (-0.01, leg(1.0)), 2: (-0.01, leg(1.0)), 3: (0.015, leg(1.025))}
    assert al.tp_exit(flat, 0.01, 0.0, 0.01) == (0.015, 3)
    ev = [{"pool": "P%d" % i, "mint": "M", "res": up_then_rug, "act": {10: 7}} for i in range(4)]
    text = "\n".join(al.dip_tp(ev, 0.01, (0.02,), (0.0, 0.002)))
    assert "TP +2%" in text and "hold 3" in text and "busy" in text
    line = [l for l in text.splitlines() if l.startswith("TP +2%")][0]
    assert "100/  0/  0" in line and "+4.00" in line
