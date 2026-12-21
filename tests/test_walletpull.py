import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "gradfilter"))
import gradfilter as gf  # noqa: E402
import walletpull as wp  # noqa: E402

W = wp.WALLET
MINT = "Mint1111111111111111111111111111111111pump"


def _tx(sig, slot, sol_delta, tok_delta, tip=0.001, src_in=None):
    pre_tok = [{"owner": W, "mint": MINT, "uiTokenAmount": {"uiAmount": None, "amount": "0", "decimals": 6}}]
    post_tok = [{"owner": W, "mint": MINT, "uiTokenAmount": {"uiAmount": None,
                                                              "amount": str(int(max(tok_delta, 0) * 1e6)),
                                                              "decimals": 6}}]
    if tok_delta < 0:
        pre_tok, post_tok = ([{"owner": W, "mint": MINT, "uiTokenAmount": {"uiAmount": -tok_delta, "decimals": 6}}],
                             [{"owner": W, "mint": MINT, "uiTokenAmount": {"uiAmount": 0.0, "decimals": 6}}])
    ixs = [{"programId": wp.CB, "data": gf.b58encode(bytes([3]) + (250000).to_bytes(8, "little"))},
           {"programId": wp.PUMP, "data": ""},
           {"program": "system", "programId": "11111111111111111111111111111111",
            "parsed": {"type": "transfer", "info": {"source": W, "destination": next(iter(wp.JITO)),
                                                     "lamports": int(tip * 1e9)}}}]
    if src_in:
        ixs.append({"program": "system", "programId": "11111111111111111111111111111111",
                    "parsed": {"type": "transfer", "info": {"source": src_in, "destination": W, "lamports": 2 * 10 ** 9}}})
    return {"slot": slot, "blockTime": 1797800000 + slot,
            "transaction": {"signatures": [sig], "message": {"accountKeys": [{"pubkey": W}, {"pubkey": MINT}],
                                                             "instructions": ixs}},
            "meta": {"fee": 5000, "preBalances": [10 * 10 ** 9, 0], "postBalances": [int((10 + sol_delta) * 1e9), 0],
                     "preTokenBalances": pre_tok, "postTokenBalances": post_tok, "innerInstructions": []}}


def test_slim():
    r = wp.slim(_tx("s1", 5, -1.0, 1000.0, src_in="Funder"), W)
    assert r["venue"] == "curve" and r["cu_price"] == 250000 and abs(r["tips"]["jito"] - 0.001) < 1e-9
    assert abs(r["tok"][MINT] - 1000.0) < 1e-6 and r["sol"] == -1.0 and r["in"] == [["Funder", 2.0]]
    assert wp.slim(_tx("s1", 5, -1.0, 1000.0), "Other") is None


class FakeRPC:
    def __init__(self, *a, **k):
        self.credits = 0

    def call(self, method, params, credits=10):
        self.credits += credits
        opts = params[1]
        if opts.get("before"):
            return [{"signature": "old", "slot": 1, "blockTime": 1797700000, "err": {"x": 1}}]
        return [{"signature": "s%d" % i, "slot": 10 - i, "blockTime": 1797800000 + 10 - i, "err": None}
                for i in range(1000)]

    def gtfa(self, addr, opts):
        self.credits += 10
        if opts.get("paginationToken"):
            return {"data": [_tx("b", 20, 1.5, -1000.0)], "paginationToken": None}
        return {"data": [_tx("a", 5, -1.0, 1000.0, src_in="Funder")], "paginationToken": "t"}


def test_count_fetch_report(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gf, "RPC", FakeRPC)
    out = str(tmp_path / "w")
    wp.main(["count", "--out", out])
    o = capsys.readouterr().out
    assert "1001 txs (1000 succeeded, 1 failed)" in o and "FETCH ESTIMATE" in o and "~100 credits" in o
    wp.main(["fetch", "--out", out])
    wp.main(["fetch", "--out", out])                     # done: no refetch
    assert "already complete" in capsys.readouterr().out
    wp.main(["report", "--out", out, "--dir", str(tmp_path / "none")])
    o = capsys.readouterr().out
    assert "mints 1, net +0.500 SOL" in o and "Funder" in o and "jito tips: 2 txs" in o
    assert "hold, first buy -> first sell: median 15 s" in o
