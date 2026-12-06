import json

from tradingbot import creation_watch as cw
from tradingbot import localshred_consumer as lc
from tradingbot.data import pumpswap as ps

WSOL = lc.WSOL
TOK = "Tok1111111111111111111111111111111111111111"
KEYS = ["Creator1", "Pool1", "Cfg", TOK, WSOL, "Lp1", "x6", "x7", "x8", "BVault", "QVault", "Other1"]


def _create_ix(sol=30_000_000_000):
    data = (cw.CREATE_POOL + (0).to_bytes(2, "little") + (10**15).to_bytes(8, "little") + sol.to_bytes(8, "little")
            + b"\0" * 32)                                     # coin_creator = none (hand-made)
    #       pool cfg creator base quote lp  6  7  8 bvault qvault
    return (lc.PROGRAM, [1, 2, 0, 3, 4, 5, 6, 7, 8, 9, 10], data)


def _swap_ix(buy=True, v2=False):
    if v2:
        disc = bytes.fromhex("b817ee6167c5d33d") if buy else bytes.fromhex("5df6823ce7e940b2")
    else:
        disc = next(iter(lc.BUY_DISCS)) if buy else next(iter(lc.SELL_DISCS))   # token is base: no flip
    return (lc.PROGRAM, [1, 0, 2, 3, 4], disc + b"\0" * 16)


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def test_decode_create():
    c = cw.decode_create(*_create_ix(), KEYS)
    assert c["pool"] == "Pool1" and c["creator_acct"] == "Creator1" and c["token_mint"] == TOK
    assert c["base_vault"] == "BVault" and c["quote_vault"] == "QVault" and c["lp_mint"] == "Lp1"
    assert c["sol_in"] == 30_000_000_000 and c["handmade"] and c["sol_pair"]
    assert cw.decode_create(*_swap_ix(), KEYS) is None


def test_event_latency_and_queue():
    out, clk = [], Clock()
    w = cw.CreationWatch(out.append, clock=clk, log=lambda s: None)
    w.on_tx(50, ["a"], [])                                    # first tx of slot 50 at t=1000.000
    clk.t += 0.120
    w.on_tx(50, KEYS, [_create_ix()], "Creator1")             # creation 120 ms into the slot
    clk.t += 0.010
    w.on_tx(50, KEYS, [_swap_ix()], "Creator1")               # creator buy in C
    clk.t += 0.020
    w.on_tx(50, ["Other1"] + KEYS[1:], [_swap_ix(v2=True)], "Other1")  # other buy in C (buy_v2)
    clk.t += 0.250
    w.on_tx(51, ["Other1"] + KEYS[1:], [_swap_ix(False)], "Other1")  # C+1 starts 400 ms after the creation
    w.on_tx(53, ["a"], [])                                    # past C+2: closes the event
    assert len(out) == 1
    ev = out[0]
    assert ev["ms_into_slot"] == 120.0 and ev["pos_in_slot"] == 2 and ev["ms_left_in_slot"] == 280.0
    assert ev["creator_buys_C"] == 1 and ev["other_buys_C"] == 1 and ev["other_buys_C1_2"] == 0
    assert [x[:4] for x in ev["follow"]] == [[0, 3, "creator", "buy"], [0, 4, "other", "buy"], [1, 1, "other", "sell"]]


def _pool_bytes(base, quote, lp, bv, qv, creator):
    raw = bytearray(300)
    for off, k in ((11, creator), (43, base), (75, quote), (107, lp), (139, bv), (171, qv)):
        raw[off:off + 32] = k
    return bytes(raw)


def test_verify(monkeypatch):
    names = {}

    def fake_b58(b):
        return names.get(bytes(b), "11111111111111111111111111111111")
    keys = {n: bytes([i + 1]) * 32 for i, n in enumerate(["Creator1", TOK, WSOL, "Lp1", "BVault", "QVault", "Bad"])}
    names.update({v: k for k, v in keys.items()})
    monkeypatch.setattr(ps, "b58encode", fake_b58)
    good = _pool_bytes(keys[TOK], keys[WSOL], keys["Lp1"], keys["BVault"], keys["QVault"], keys["Creator1"])
    bad = _pool_bytes(keys[TOK], keys[WSOL], keys["Lp1"], keys["Bad"], keys["QVault"], keys["Creator1"])
    for raw, ok in ((good, True), (bad, False)):
        out = []
        w = cw.CreationWatch(out.append, fetch=lambda p, raw=raw: raw, clock=Clock(), log=lambda s: None)
        w.on_tx(50, KEYS, [_create_ix()], "Creator1")
        w.on_tx(53, ["a"], [])                                # event closes before the check, as on the box
        rec = w.verify_one("Pool1")
        assert rec["ok"] is ok, rec
        if not ok:
            assert "base_vault" in rec["why"]


def test_on_tx_never_raises_and_summarize(tmp_path, capsys):
    out = []
    w = cw.CreationWatch(out.append, log=lambda s: None)
    w.on_tx(1, None, [(lc.PROGRAM, None, None)])
    assert w.n["errors"] == 1
    f = tmp_path / "e.jsonl"
    clk = Clock()
    w = cw.CreationWatch(lambda r: f.open("a").write(json.dumps(r) + "\n"), clock=clk, log=lambda s: None)
    w.on_tx(50, KEYS, [_create_ix()], "Creator1")
    w.on_tx(53, ["a"], [])
    cw.summarize(str(f))
    assert "creations 1" in capsys.readouterr().out


def test_unreadable_swap_counted():
    w = cw.CreationWatch(lambda r: None, log=lambda s: None)
    w.on_tx(50, ["a"], [(lc.PROGRAM, [1, 0, 2, 30, 40], bytes.fromhex("5df6823ce7e940b2") + b"\0" * 16)])
    assert w.n["swap_unreadable"] == 1 and not w.unknown
