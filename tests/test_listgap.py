"""Offline checks of research/listgap/gapscan.py (listing-day CEX perp vs Solana DEX gap): event building, gap
series alignment, the one-trade simulator and the report on a synthetic event. No network."""
import json
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "listgap"))
import gapscan as G  # noqa: E402

H, D, M5 = 3600, 86400, 300
L = 1_780_000_200 - 1_780_000_200 % M5


def test_base_of_and_first_flag():
    assert G.base_of("1000BONK") == ("BONK", 1000)
    assert G.base_of("kPEPE") == ("PEPE", 1000)
    assert G.base_of("WIF") == ("WIF", 1)
    perps = {"bybit": [{"symbol": "ABCUSDT", "raw": "ABC", "listed": L}],
             "binance": [{"symbol": "1000ABCUSDT", "raw": "1000ABC", "listed": L + D},
                         {"symbol": "OLDUSDT", "raw": "OLD", "listed": L - 400 * D}],
             "gate": [{"symbol": "OLD_USDT", "raw": "OLD", "listed": L + 2 * D}]}
    ev, bases = G.build_events(perps, L - D, L + 10 * D)
    assert bases == ["ABC", "OLD"]
    by = {(e["venue"], e["base"]): e for e in ev}
    assert by[("bybit", "ABC")]["first"] and not by[("binance", "ABC")]["first"]
    assert by[("binance", "ABC")]["mult"] == 1000
    assert not by[("gate", "OLD")]["first"]


def _rec(gaps, dex_px=1.0, mult=1, fund=None):
    """5m perp + DEX bars from listing; perp = dex * (1 + gap)."""
    perp, dex = {}, {}
    for i, g in enumerate(gaps):
        t = L + i * M5
        perp[str(t)] = [dex_px * (1 + g) * mult, 50_000.0]
        dex[str(t)] = [dex_px, 200_000.0]
    return {"base": "ABC", "venue": "bybit", "symbol": "ABCUSDT", "mult": mult, "listed": L, "first": True,
            "bar_s": M5, "perp": perp, "dex": dex, "funding": fund, "pool": {"pool": "P", "reserve": 2_000_000}}


def test_gap_series_and_collapse():
    r = _rec([0.10, 0.08, 0.05, 0.02, 0.005, 0.0], mult=1000)
    s = G.gap_series(r)
    assert [round(x[1], 6) for x in s] == [0.10, 0.08, 0.05, 0.02, 0.005, 0.0]
    assert s[0][0] == L + M5                      # close time of the first bar
    assert G.collapse_h(s) == (s[4][0] - s[0][0]) / H


def test_dex_carry_limit():
    r = _rec([0.1] * 20)
    for i in range(3, 20):                        # DEX stops after bar 2: carried 30 min, then dropped
        r["dex"].pop(str(L + i * M5))
    s = G.gap_series(r)
    assert len(s) == 3 + 6


def test_simulate_next_bar_fill_and_funding():
    gaps = [0.0, 0.06, 0.08, 0.04, 0.02, 0.005, 0.003, 0.0]
    fund = [(L + 6 * M5 + 10, 0.002)]
    s = G.gap_series(_rec(gaps, fund=fund))
    t = G.simulate(s, fund, 0.05, 0.01, 72)
    assert round(t["g_in"], 6) == 0.08            # signal at bar 1 close, fill at bar 2
    assert round(t["g_out"], 6) == 0.003          # exit signal at bar 5 (0.5%), fill at bar 6
    # DEX flat, perp from 1.08 to 1.003: short gains 1 - 1.003/1.08
    assert abs(t["gross"] - (1 - 1.003 / 1.08)) < 1e-9
    assert t["fund"] == 0.002
    assert G.simulate(s, fund, 0.2, 0.01, 72) is None


def test_impact_model():
    assert G.impact(1000, 1e6, 0) == 0.10 * (1000 / 1e6) ** 0.5
    assert G.impact(100_000, 1e9, 400_000) == 0.5   # reserve-bound
    assert G.impact(1000, 0, 0) == 1.0


def test_report_runs(tmp_path, capsys):
    p = tmp_path / "bars.jsonl"
    gaps = [0.0, 0.12, 0.10, 0.06, 0.03, 0.01, 0.004] + [0.0] * 30
    rows = [_rec(gaps, fund=[(L + 3 * M5, 0.001)]), {"venue": "gate", "symbol": "X", "skip": "no perp bars"}]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    a = types.SimpleNamespace(bars=str(p), entries="5,10", exits="0.5,1", caps="72", sizes="1000,5000",
                              dex_fee=0.3, perp_fee=0.055, ref_e=5, ref_x=1, ref_cap=72, span_days=10.0, quiet=False)
    G.stage_report(a)
    out = capsys.readouterr().out
    assert "1 events usable of 2" in out and "no perp bars 1" in out
    assert "REFERENCE RULE" in out and "top 20 trades" in out
