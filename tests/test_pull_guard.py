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
