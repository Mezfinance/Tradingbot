import importlib.util
import io
import json
import pathlib

spec = importlib.util.spec_from_file_location(
    "gaplog", pathlib.Path(__file__).resolve().parents[1] / "research/cexdex/gaplog.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)


def test_walk_both_sides():
    asks = [(10.0, 50), (11.0, 100)]
    assert abs(g.walk(asks, usd=500) - 50) < 1e-9
    assert abs(g.walk(asks, usd=610) - 60) < 1e-9
    assert g.walk(asks, usd=10_000) is None
    bids = [(9.0, 10), (8.0, 10)]
    assert abs(g.walk(bids, qty=15) - (90 + 40)) < 1e-9


def test_gaps_direction_signs():
    # Solana cheap: 1000 USDC buys 110 tokens; Bybit bids at 10 -> sell 110 for 1100, minus 0.1% fee
    bids, asks = [(10.0, 1000)], [(10.1, 1000)]
    a, b = g.gaps_for(1000, 110.0, lambda tok: tok * 9.0, bids, asks, 0.001)
    assert abs(a - (1100 * 0.999 / 1000 - 1)) < 1e-9
    assert b < 0  # buying on Bybit at 10.1 and selling at 9 loses


def test_summarize_counts_persisting_episode(tmp_path):
    rows = []
    for i, gap in enumerate([0.001, 0.004, 0.005, -0.001, 0.003, 0.003]):
        rows.append({"t": 1000 + 60 * i, "sym": "XUSDT", "mid": 1, "spread_bps": 1, "dt": 1,
                     "g": {"1000": [gap, -0.01]}})
    p = tmp_path / "g.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    buf = io.StringIO()
    g.summarize(str(p), out=buf)
    out = buf.getvalue()
    assert "XUSDT" in out
    line = [l for l in out.splitlines() if l.strip().startswith("XUSDT")][0]
    assert " 2 " in line.split("|")[2]  # two persisting episodes (rounds 2-3 and 5-6)


def test_group_of():
    assert g.group_of("NVDAXUSDT") == "stock"
    assert g.group_of("ETHUSDT") == "bridged"
    assert g.group_of("JUPUSDT") == "native"
