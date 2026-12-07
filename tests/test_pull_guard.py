"""Pull guard (2026-11-29): an LP pull / SOL-reserve collapse can never read as a big move."""
from tradingbot import flurry_study as fl


def _row(slot, dtok, dsol, tok, sol, vis=True):
    return [0.0, slot, "w", dtok, dsol, tok, sol, vis]


def _rec(rows):
    return {"txs": rows}


def _flow(rows, vis="full"):
    return fl.slot_flow(_rec(rows), vis)


def _buys(sol_path):
    """One visible buy per slot from 100, leaving the given end-of-slot SOL reserves (token side shrinks)."""
    rows, tok = [], 1e9
    for i, sol in enumerate(sol_path):
        rows.append(_row(100 + i, -1.0, 0.1, tok, sol))
        tok -= 1e6
    return rows


def _on(monkeypatch):
    monkeypatch.setattr(fl, "PULL_GUARD", True)
    monkeypatch.setattr(fl, "PULL_STATS", {"trap": 0, "skip": 0})


def test_slot_flow_keeps_sol_reserve():
    f = _flow(_buys([50.0, 51.0, 52.0]))
    assert [s["sol"] for s in f["slots"]] == [50.0, 51.0, 52.0]


def test_pull_detected_even_when_not_visible_in_direct_view():
    rows = _buys([50.0, 51.0, 52.0, 53.0])
    rows.insert(2, _row(102, -5e8, -40.0, 5e8, 11.0, vis=False))    # routed withdrawal, not a top-level swap
    assert _flow(rows, "direct")["pull_slot"] == 102


def test_guard_off_by_default_is_unchanged():
    f = _flow(_buys([50.0, 50.0, 0.2, 0.2]))
    assert fl.pull_guard(f["slots"], 100, 103) is None


def test_collapse_inside_hold_is_trapped(monkeypatch):
    _on(monkeypatch)
    rows = _buys([50.0, 50.0, 20.0, 20.0])          # SOL reserve 50 -> 20 (a dump-style rug, not a 'pull' row)
    f = _flow(rows)
    assert f["pull_slot"] is None
    assert fl.pull_guard(f["slots"], 100, 102) == "trap"
    assert fl._scalp(f["slots"], f["pull_slot"], 0, 2, 0.0) == -1.0
    assert fl.PULL_STATS["trap"] == 2


def test_small_drop_is_clean(monkeypatch):
    _on(monkeypatch)
    f = _flow(_buys([50.0, 45.0, 40.0, 40.0]))
    assert fl.pull_guard(f["slots"], 100, 103) is None


def test_near_empty_pool_is_skipped(monkeypatch):
    _on(monkeypatch)
    f = _flow(_buys([0.3, 0.3, 0.3, 0.3]))
    assert fl._scalp(f["slots"], None, 0, 2, 0.0) is None
    assert fl.PULL_STATS["skip"] == 1


def test_replay_gate_scores_fires_and_traps_a_collapse(monkeypatch):
    from tradingbot import frontrun_verify as fv
    from tests.test_frontrun_verify import GATE
    from tests.test_flurry_study import _cre_front
    rec = _cre_front(0)
    monkeypatch.setattr(fl, "PULL_GUARD", True)
    out = fv.replay_gate({"P": rec}, dict(GATE), tier="1", holds=(2,))
    assert out["fires"] > 0 and out["pools"] == 1
    t = out["table"][2]
    assert t["guard"]["n"] + t["skip"] == t["noguard"]["n"]
    # collapse the SOL reserve right after the first fire: guarded = -100%, unguarded = whatever the ratio says
    first = out["rows"][0]["slot"]
    rows = [list(r) for r in rec["txs"]]
    for r in rows:
        if r[1] is not None and r[1] > first:
            r[6] = (r[6] or 0) * 0.01
    out2 = fv.replay_gate({"P": {"create_ts": 0.0, "txs": rows}}, dict(GATE), tier="1", holds=(2,))
    r0 = out2["rows"][0]
    assert r0["g2"] == -1.0 and r0["guard2"] == "trap"
    assert "GATE REPLAY" in fv.render_replay(out2)


def test_two_slot_front_target_combines_slots(monkeypatch):
    slots = [{"slot": s, "price": p} for s, p in [(1, 1.0), (2, 1.1), (3, 1.21), (4, 1.21), (5, 1.0)]]
    assert fl._up_event_slots(slots, 0.15) == []                     # no single slot moves >= 15%
    monkeypatch.setattr(fl, "FRONT_SPAN", 2)
    assert fl._up_event_slots(slots, 0.15) == [2]                    # slots 2+3 combined: 1.21/1.0 = +21%
    monkeypatch.setattr(fl, "FRONT_ABS", True)
    assert fl._up_event_slots(slots, 0.15) == [2, 4, 5]              # 4..5 and 5..6: 1.0/1.21 = -17% counts as abs


def test_replay_open_drop_halves_and_sizing():
    from tradingbot import frontrun_verify as fv
    slots = [{"slot": 100 + i, "sol": v} for i, v in enumerate([50.0, 40.0, 30.0, 4.0, 4.0])]
    assert fv._open_sol(slots) == 50.0
    assert fv._open_trap(slots, 100, 103, 50.0, 0.1)          # 4 SOL <= 10% of the 50 SOL open
    assert not fv._open_trap(slots, 100, 102, 50.0, 0.1)
    assert fv._sized(-1.0, 50.0, 0.02, 0.0025) == -1.0
    assert abs(fv._sized(0.10, 50.0, 0.02, 0.0025) - (0.10 - 0.04 - 0.0025)) < 1e-12
    from tests.test_frontrun_verify import GATE
    from tests.test_flurry_study import _cre_front
    have = {"P%d" % k: _cre_front(k) for k in range(4)}
    out = fv.replay_gate(have, dict(GATE), tier="1", holds=(2,), open_drop=0.9, size_frac=0.01,
                         fixed_sol=0.0025, create_ts={"P%d" % k: 1000 + k for k in range(4)})
    h = out["halves"][2]
    assert h["g1"]["n"] + h["g2"]["n"] == out["table"][2]["guard"]["n"]
    assert "TIME HALVES" in fv.render_replay(out) and "SIZED" in fv.render_replay(out)
