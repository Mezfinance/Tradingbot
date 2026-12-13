"""Offline tests for carrybook/borrow_scan.py (multi-venue borrow scanner)."""
import json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "carrybook"))
import borrow_scan as bs  # noqa: E402


def test_norm_and_split():
    assert bs.norm("1000PEPE") == ("PEPE", 1000.0)
    assert bs.norm("XBT") == ("BTC", 1.0)
    assert bs.split_sym("MEMEUSDT") == ("MEME", "USDT")
    assert bs.split_sym("USDT") == (None, None)


def test_quotes_divides_1000x_and_prefers_plain(monkeypatch):
    t = {"a": lambda: {"1000PEPE": (10.0, 10.1), "MEME": (1.0, 1.01), "USDC": (1, 1)},
         "b": lambda: {"1000BONK": (5.0, 5.1), "BONK": (0.006, 0.0061)}}
    q = bs.quotes(t)
    assert abs(q["a"]["PEPE"][0] - 0.01) < 1e-12 and "USDC" not in q["a"]
    assert q["b"]["BONK"] == (0.006, 0.0061)


def test_premiums_needs_two_agreeing_perps_and_caps_level():
    spot = {"binance": {"EUL": (10.6, 10.61), "QNT": (200.0, 201.0), "SOLO": (2.0, 2.01)}}
    perp = {"bybit": {"EUL": (10.0, 10.01), "QNT": (100.0, 100.1), "SOLO": (1.0, 1.01)},
            "okx": {"EUL": (10.0, 10.02), "QNT": (100.0, 100.2)}}
    p = bs.premiums(spot, perp)
    assert [r["coin"] for r in p] == ["EUL"]               # QNT = 100% gap (level), SOLO has one perp
    assert 5.8 < p[0]["prem_pct"] < 6.0 and p[0]["perp_venue"] == "bybit"


class V:
    def __init__(self, d, keys=True): self.d, self.keys = d, keys
    def supply(self, coins): return {c: self.d.get(c, (0.0, None)) for c in coins}


def fake_env(monkeypatch):
    monkeypatch.setattr(bs, "SPOT", {"binance": lambda: {"EUL": (10.6, 10.61), "MEME": (0.0003, 0.000301)}})
    monkeypatch.setattr(bs, "PERP", {"bybit": lambda: {"EUL": (10.0, 10.01), "MEME": (0.0003, 0.000301)},
                                     "okx": lambda: {"EUL": (10.0, 10.02)}})
    monkeypatch.setattr(bs, "funding_coins", lambda pd_min=1.0: {"MEME"})
    monkeypatch.setattr(bs, "book_coins", lambda now: set())
    monkeypatch.setattr(bs, "HISTORY", ["ZETA"])


def test_cycle_and_summary(monkeypatch, tmp_path):
    fake_env(monkeypatch)
    venues = {"binance": V({"EUL": (1000.0, 0.2), "MEME": (0.0, 0.18)}), "bybit": V({"MEME": (470000.0, 0.79)}),
              "okx": V({}), "bitfinex": V({}), "gate": V({"EUL": ("flag", None)})}
    rows, info = bs.cycle({}, venues=venues)
    b = {r["coin"]: r for r in rows if r["t"] == "borrow"}
    assert set(b) == {"EUL", "MEME", "ZETA"} and info["prem"] == 1
    assert b["EUL"]["lend"]["binance"]["usd"] == round(1000 * 10.605)
    assert b["MEME"]["lend"]["bybit"]["usd"] == round(470000 * 0.0003005)
    assert b["EUL"]["lend"]["gate"]["qty"] == "flag" and b["EUL"]["lend"]["gate"]["usd"] is None
    pr = [r for r in rows if r["t"] == "prem"][0]
    assert pr["coin"] == "EUL" and pr["lend"]["binance"]["usd"] > 10000
    f = tmp_path / "scan.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    lines = []
    bs.summary(str(f), out=lines.append)
    txt = "\n".join(lines)
    assert "SPOT-RICH episodes" in txt and "EUL" in txt and ">= $1,000: 1/1" in txt


def test_unknown_supply_is_left_out(monkeypatch):
    fake_env(monkeypatch)
    venues = {"binance": V({"EUL": (None, None)})}
    rows, _ = bs.cycle({}, venues=venues)
    eul = [r for r in rows if r["t"] == "borrow" and r["coin"] == "EUL"][0]
    assert eul["lend"]["binance"] is None


def test_okx_is_rate_only_and_absent_is_unknown(monkeypatch, tmp_path):
    reply = {"data": [{"ccy": "BTC", "avgAmt": "", "avgAmtUsd": "", "estRate": "0.005", "avgRate": "0.005"},
                      {"ccy": "EUL", "avgAmt": "", "estRate": "0.0365"}]}
    monkeypatch.setattr(bs, "get", lambda *a, **k: reply)
    s = bs.Okx().supply(["BTC", "EUL", "MEME"])
    assert s["EUL"][0] == "rate" and abs(s["EUL"][1] - 0.01) < 1e-9
    assert "MEME" not in s                       # absent coin = unknown, not 0
    fake_env(monkeypatch)
    class Exact:
        keys = True
        def supply(self, coins): return dict(s)
    venues = {"okx": Exact(), "binance": V({"EUL": (1000.0, 0.2)})}
    rows, _ = bs.cycle({}, venues=venues)
    eul = [r for r in rows if r["t"] == "borrow" and r["coin"] == "EUL"][0]
    assert eul["lend"]["okx"] == {"qty": "rate", "usd": None, "rate_pd": 0.01}
    f = tmp_path / "scan.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    lines = []
    bs.summary(str(f), out=lines.append)
    assert any("rate only, OKX publishes no amount" in x for x in lines), lines


def _gate_fake(monkeypatch, tmp_path, unified=True):
    (tmp_path / ".gatekey").write_text("K\nS\n")
    monkeypatch.setattr(bs, "KEYDIR", str(tmp_path))
    seen = []

    def fake_get(url, params=None, headers=None, tag="?"):
        seen.append((url, headers))
        if url.endswith("/unified/currencies"): return [{"name": "EUL", "total_max_borrow_amount": "5000"}]
        if url.endswith("/margin/uni/currency_pairs"): return [{"currency_pair": "EUL_USDT"}, {"currency_pair": "QNT_USDT"}]
        if "/unified/batch_borrowable" in url:
            return [{"currency": "EUL", "amount": "120"}] if unified else None
        if "/unified/estimate_rate" in url: return {"EUL": "0.0001", "QNT": ""} if unified else None
        if "/margin/uni/borrowable" in url: return {"currency": "EUL", "currency_pair": "EUL_USDT", "borrowable": "33"}
        return None
    monkeypatch.setattr(bs, "get", fake_get)
    return seen


def test_gate_key_unified_and_get_only(monkeypatch, tmp_path):
    seen = _gate_fake(monkeypatch, tmp_path)
    g = bs.GateKey()
    s = g.supply(["EUL", "QNT", "ZZZ"])
    assert g.mode == "unified" and s["EUL"][0] == 120.0 and abs(s["EUL"][1] - 0.24) < 1e-9
    assert s["EUL"][2] == {"total_max_borrow_amount": "5000"}
    assert s["QNT"][0] == "flag" and s["ZZZ"][0] == 0.0
    signed = [h for u, h in seen if h]
    assert signed and all(set(h) == {"KEY", "Timestamp", "SIGN"} and len(h["SIGN"]) == 128 for h in signed)
    try:
        g.signed("/spot/orders", {}, "x"); assert False
    except AssertionError as e:
        assert "/spot/orders" in str(e)


def test_gate_key_classic_fallback(monkeypatch, tmp_path):
    _gate_fake(monkeypatch, tmp_path, unified=False)
    g = bs.GateKey()
    s = g.supply(["EUL", "QNT"])
    assert g.mode == "classic" and s["EUL"][0] == 33.0


def test_gate_key_signs_raw_commas(monkeypatch, tmp_path):
    seen = _gate_fake(monkeypatch, tmp_path)
    g = bs.GateKey()
    g.signed("/unified/estimate_rate", {"currencies": "EUL,QNT"}, "x")
    url, h = seen[-1]
    assert url.endswith("?currencies=EUL,QNT") and "%2C" not in url
    import hashlib, hmac
    k, s = g.keys
    msg = "\n".join(["GET", "/api/v4/unified/estimate_rate", "currencies=EUL,QNT",
                     hashlib.sha512(b"").hexdigest(), h["Timestamp"]])
    assert h["SIGN"] == hmac.new(s.encode(), msg.encode(), hashlib.sha512).hexdigest()
