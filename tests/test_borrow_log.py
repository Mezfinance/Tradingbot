"""Offline tests for carrybook/borrow_log.py (read-only borrow + depth logger)."""
import json, os, sqlite3, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "carrybook"))
import borrow_log as bl  # noqa: E402
import carry_paper as cp  # noqa: E402


def book(mid, qty_per_level, n=50, step=0.001):
    asks = [(mid * (1 + step * (i + 1)), qty_per_level) for i in range(n)]
    bids = [(mid * (1 - step * (i + 1)), qty_per_level) for i in range(n)]
    return asks, bids


class Pub:
    def perps(self): return {"MEMEUSDT": "MEME", "1000ZETAUSDT": "ZETA"}
    def borrow_levels(self): return {"No VIP": {"MEME": (0.00001, 1000.0)}, "VIP-1": {"MEME": (0.00002, 5000.0)}}
    def orderbook(self, cat, sym):
        if sym == "ZETAUSDT" and cat == "spot": return None      # no Bybit spot for ZETA
        return book(1.0, 1000)


class By:
    keys = ("k", "s")
    def inv(self, c): return (200.0, "") if c == "MEME" else (None, "ret 1 no coin")
    def maxb(self, c): return (50.0, "")


class Bn:
    keys = ("k", "s")
    def inventory(self): return {"MEME": "90000", "ZETA": "4000"}, ""
    def rates(self, coins): return {"MEME": 0.05}, ""
    def maxb(self, c): return 10.0, ""
    def book(self, sym): return book(1.01, 20000), ""


def test_spot_cap_deeper_book_is_bigger():
    thin, deep = bl.spot_cap(book(1.0, 100)), bl.spot_cap(book(1.0, 10000))
    assert 0 < thin < deep
    assert bl.spot_cap(None) == 0.0


def test_snapshot_rows_and_usable():
    rows = bl.snapshot({"MEMEUSDT": "open", "1000ZETAUSDT": "pass: no spot"}, By(), Bn(), Pub())
    by = {r["coin"]: r for r in rows}
    m = by["MEME"]
    assert m["bybit"]["vip_cap"] == 5000.0               # VIP-1 level picked
    assert m["bybit"]["inv_usd"] == 200 and m["binance"]["inv_usd"] == 90000
    assert m["binance"]["rate_pd"] == 0.05 and abs(m["binance"]["gap_pct"] - 1.0) < 0.01
    assert m["binance"]["route_depth"] > m["bybit"]["route_depth"]
    assert bl.usable(m["bybit"]) == 200
    z = by["ZETA"]
    assert z["bybit"]["spot"] is False and bl.usable(z["bybit"]) == 0
    assert z["bybit"]["err"] == "ret 1 no coin"
    assert z["binance"]["inv"] == 4000.0 and bl.usable(z["binance"]) > 0
    json.dumps(rows)


def test_candidates_reads_open_and_recent_passes(tmp_path):
    p = tmp_path / "paper.db"
    db = sqlite3.connect(p); db.executescript(cp.SCHEMA) if hasattr(cp, "SCHEMA") else None
    db.execute("CREATE TABLE IF NOT EXISTS positions (perp TEXT, status TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, kind TEXT, data TEXT)")
    now = time.time()
    db.execute("INSERT INTO positions (perp, status) VALUES ('AUSDT','open'), ('BUSDT','closed')")
    db.execute("INSERT INTO events VALUES (?,?,?)", (now - 60, "pass", json.dumps({"perp": "CUSDT", "trail": 2.5, "why": "not borrowable"})))
    db.execute("INSERT INTO events VALUES (?,?,?)", (now - 5000, "pass", json.dumps({"perp": "DUSDT", "trail": 2.5})))
    db.execute("INSERT INTO events VALUES (?,?,?)", (now - 60, "tier", json.dumps({"perp": "EUSDT", "trail": 2.5})))
    db.commit(); db.close()
    c = bl.candidates(str(p), now)
    assert c == {"AUSDT": "open", "CUSDT": "pass: not borrowable"}


def test_summary_runs(tmp_path, capsys):
    rows = bl.snapshot({"MEMEUSDT": "open"}, By(), Bn(), Pub())
    f = tmp_path / "log.jsonl"; f.write_text("\n".join(json.dumps(r) for r in rows * 3) + "\n")
    bl.summary(str(f))
    out = capsys.readouterr().out
    assert "MEME" in out and "3 of 3 rows" in out
