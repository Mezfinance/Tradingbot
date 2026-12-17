import json

import pytest

solders = pytest.importorskip("solders")
from solders.keypair import Keypair  # noqa: E402

from tradingbot import creation_probe as cp  # noqa: E402
from tradingbot import grad_probe as gp  # noqa: E402
from tests.test_creation_probe import _glob_raw  # noqa: E402


def _ev(prog=cp.TOKEN_2022):
    mint, pool = str(Keypair().pubkey()), str(Keypair().pubkey())
    return {"kind": "migration", "v": 1, "pool": pool, "mint": mint, "quote_mint": cp.WSOL,
            "base_vault": cp.ata(pool, prog, mint), "quote_vault": cp.ata(pool, cp.TOKEN, cp.WSOL),
            "slot": 500, "seen_ts": 1000.0, "ms_into_slot": 12.0, "pos_in_slot": 40, "payer": "Mig", "follow": []}


class Http:
    def __init__(self, creator):
        self.creator, self.calls = creator, []

    def post(self, url, payload, headers=None):
        m = payload["method"]
        self.calls.append(m)
        if m == "getAccountInfo":
            raw = bytearray(150)
            raw[49:81] = bytes(Keypair.from_seed(bytes(32)).pubkey()) if self.creator == "seed0" else bytes(32)
            import base64
            return {"result": {"value": {"data": [base64.b64encode(bytes(raw)).decode(), "base64"]}}}
        return {"result": None}


def _probe(tmp_path, monkeypatch, creator="seed0"):
    monkeypatch.setenv("CONFIRM", "0")
    http = Http(creator)
    r = cp.Route.__new__(cp.Route)
    r.name, r.tips, r.tip_sol, r.sent = "jito", gp.JITO_TIPS, 0.002, []
    r.send = lambda raw, done: r.sent.append(raw)
    s = cp.Route.__new__(cp.Route)
    s.name, s.tips, s.tip_sol, s.sent = "staked", [], 0.0, []
    s.send = lambda raw, done: s.sent.append(raw)
    p = gp.GradProbe(Keypair(), "https://rpc", [r, s], str(tmp_path / "g.jsonl"), fire=True, http=http,
                     log=lambda x: None, clock=lambda: 1000.05)
    p.glob = cp.parse_global(_glob_raw())
    p.recent_bh = str(Keypair().pubkey())
    return p, http, [r, s]


def test_curve_creator_and_pool_parse():
    raw = bytearray(81)
    raw[49:81] = bytes(Keypair.from_seed(bytes(32)).pubkey())
    assert gp.curve_creator(bytes(raw)) == str(Keypair.from_seed(bytes(32)).pubkey())
    assert gp.curve_creator(bytes(81)) is None and gp.curve_creator(b"") is None
    assert len(gp.curve_address(str(Keypair().pubkey()))) >= 32


def test_dry_signs_every_route_and_sends_nothing(tmp_path, monkeypatch):
    p, http, routes = _probe(tmp_path, monkeypatch)
    assert not p.fire                       # fire=True without CONFIRM=1 stays dry
    ev = _ev()
    p.handle(ev, 1000.0)
    rec = json.loads(open(tmp_path / "g.jsonl").read().splitlines()[-1])
    assert rec["skip"] == "not armed" and rec["would_trade"] and rec["token_prog"] == "2022"
    assert [v["route"] for v in rec["variants"]] == ["jito", "staked"]
    assert rec["variants"][0]["tip_sol"] == 0.002 and rec["ms_seen_to_signed"] == 50.0
    assert not routes[0].sent and not routes[1].sent
    assert "sendTransaction" not in http.calls and "sendBundle" not in http.calls
    st = gp.state_for(ev, p.glob, "C", cp.TOKEN_2022, 67 * 10**9, 2 * 10**14)
    assert st["pump_coin"] and st["base_prog"] == cp.TOKEN_2022 and st["quote_prog"] == cp.TOKEN


def test_unreadable_creator_skips(tmp_path, monkeypatch):
    p, http, routes = _probe(tmp_path, monkeypatch, creator="none")
    p.handle(_ev(cp.TOKEN), 1000.0)
    rec = json.loads(open(tmp_path / "g.jsonl").read().splitlines()[-1])
    assert rec["skip"] == "curve creator unreadable"


def test_summary_position(tmp_path, monkeypatch, capsys):
    p, http, routes = _probe(tmp_path, monkeypatch)
    ev = _ev()
    p.handle(ev, 1000.0)
    ev["follow"] = [[0, 41, "buy", "quote_in", 10**9, 1, "Snipe", 80.0, 0, None, 0]]
    (tmp_path / "e.jsonl").write_text(json.dumps(ev) + "\n")
    out = gp.summarize(str(tmp_path / "g.jsonl"), str(tmp_path / "e.jsonl"))
    assert any("signed before the first outside slot-C swap reached the stream in 1 of 1" in x for x in out)


def test_nonce_create_reuses_saved_key_and_confirmed_commitment(tmp_path):
    import json as _j
    from solders.keypair import Keypair
    from tradingbot import grad_probe as gp
    nk = Keypair()
    npath = str(tmp_path / "n.json")
    _j.dump(list(bytes(nk)), open(npath, "w"))
    calls = []

    class B:
        kp = Keypair()

    class P:
        b = B()

        def rpc(self, m, params):
            calls.append((m, params))
            if m == "getAccountInfo":
                return {"value": None}
            if m == "getMinimumBalanceForRentExemption":
                return 1447680
            if m == "getBalance":
                return {"value": 10**8}
            if m == "getLatestBlockhash":
                return {"value": {"blockhash": "11111111111111111111111111111111"}}
            if m == "sendTransaction":
                return "SIG"
            if m == "getSignatureStatuses":
                return {"value": [{"confirmationStatus": "confirmed", "err": None}]}
    assert gp.nonce_create(P(), npath, sleep=lambda s: None) == 0
    names = [c[0] for c in calls]
    assert calls[names.index("getLatestBlockhash")][1] == [{"commitment": "confirmed"}]
    assert calls[names.index("sendTransaction")][1][1]["preflightCommitment"] == "confirmed"
    assert calls[0][1][0] == str(nk.pubkey())          # reused the saved key

    class P2(P):
        def rpc(self, m, params):
            calls.append((m, params))
            return {"value": {"data": ["", "base64"]}} if m == "getAccountInfo" else None
    calls.clear()
    assert gp.nonce_create(P2(), npath) == 0 and [c[0] for c in calls] == ["getAccountInfo"]
