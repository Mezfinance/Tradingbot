"""12-04: research/gradflows/fetch_grad.py selects graduations from watch.db and writes flows-cache-shaped recs."""
import json
import sqlite3
import sys
import time
from pathlib import Path

from tradingbot.data import helius
from tests.test_failed_inclusive import _tx, _ix, BEQI, POOL, TOKEN, WSOL

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "gradflows"))
import fetch_grad as fg  # noqa: E402


def test_fetch_grad_selects_and_writes(tmp_path, monkeypatch):
    db = tmp_path / "w.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE watch_pools(pool TEXT, mint TEXT, dex TEXT, created_ts REAL)")
    now = time.time()
    con.executemany("INSERT INTO watch_pools VALUES(?,?,?,?)", [
        (POOL, TOKEN + "pump", "pumpswap", now), ("H", "Hand", "pumpswap", now), ("R", "Rpump", "raydium", now)])
    con.commit()
    assert [r[0] for r in fg.select(str(db), 14, "grad")] == [POOL]
    assert [r[0] for r in fg.select(str(db), 14, "handmade")] == ["H"]
    mint = TOKEN + "pump"
    txs = [_tx([_ix(BEQI, [POOL, "u", "g", mint, WSOL])], bt=1 + i, slot=10 + i,
               token_deltas=[(POOL, mint, 100.0 - i, 99.0 - i), (POOL, WSOL, 50.0 + i, 51.0 + i)]) for i in range(5)]

    class FakeH:
        def __init__(self, api_key=None):
            assert api_key == "MAIN"
            self.credits_used = 0

        def history_from_start(self, pool, span_s, max_pages):
            self.credits_used += 10
            return txs, True, True
    monkeypatch.setattr(helius, "Helius", FakeH)
    monkeypatch.setenv("HELIUS_API_KEY", "MAIN")
    out = tmp_path / "g.jsonl"
    fg.main(["--db", str(db), "--out", str(out)])
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["kind"] == "grad" and len(rows[0]["rec"]["txs"]) == 5
    fg.main(["--db", str(db), "--out", str(out), "--resume"])
    assert len(out.read_text().splitlines()) == 1                        # resume skips what is there


def test_per_week_deals_round_robin():
    w0 = fg.MONDAY0 + 100 * fg.WEEK
    rows = [("a%d" % i, "m", w0 + i) for i in range(5)] + [("b%d" % i, "m", w0 + fg.WEEK + i) for i in range(2)]
    out, counts = fg.per_week(rows, 3)
    assert [r[0] for r in out] == ["a0", "b0", "a1", "b1", "a2"]
    assert counts == {100: (5, 3), 101: (2, 2)}
    assert fg.week_label(100).count("-") == 2
