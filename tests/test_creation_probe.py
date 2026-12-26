import json
import math

import pytest

solders = pytest.importorskip("solders")
from solders.keypair import Keypair  # noqa: E402

from tradingbot import creation_probe as cp  # noqa: E402
from tradingbot import creation_watch as cw  # noqa: E402
from tradingbot.execution import pumpswap_direct as pd  # noqa: E402


def _glob_raw():
    raw = bytearray(1200)
    o = 8 + 32
    raw[o:o + 8] = (20).to_bytes(8, "little")
    raw[o + 8:o + 16] = (5).to_bytes(8, "little")
    o += 17
    for i in range(2):
        raw[o + 32 * i:o + 32 * i + 32] = bytes(Keypair().pubkey())
    o += 256
    raw[o:o + 8] = (5).to_bytes(8, "little")
    o += 8 + 32 + 32 + 32 + 1 + 224 + 1
    raw[o:o + 32] = bytes(Keypair().pubkey())
    return bytes(raw)


def _ev(token_is_base=True):
    tok = str(Keypair().pubkey())
    pool = str(Keypair().pubkey())
    vt = cp.ata(pool, cp.TOKEN, tok)
    vs = cp.ata(pool, cp.TOKEN, cp.WSOL)
    if token_is_base:
        return {"pool": pool, "base_mint": tok, "quote_mint": cp.WSOL, "base_vault": vt, "quote_vault": vs,
                "token_mint": tok, "coin_creator": cp.NO_KEY, "base_in": 10**15, "quote_in": 30 * 10**9,
                "sol_in": 30 * 10**9, "slot": 100, "seen_ts": 3600 * 5.0, "payer": "Creator1"}
    return {"pool": pool, "base_mint": cp.WSOL, "quote_mint": tok, "base_vault": vs, "quote_vault": vt,
            "token_mint": tok, "coin_creator": cp.NO_KEY, "base_in": 30 * 10**9, "quote_in": 10**15,
            "sol_in": 30 * 10**9, "slot": 100, "seen_ts": 3600 * 5.0, "payer": "Creator1"}


def test_helpers_match_pumpswap_direct():
    g = _glob_raw()
    assert cp.parse_global(g) == pd.parse_global(g)
    assert cp.amount_out(10**8, 3 * 10**10, 10**15, 125) == pd.amount_out(10**8, 3 * 10**10, 10**15, 125)
    for side in ("buy", "sell"):
        for tib in (True, False):
            assert cp.plan(side, tib) == pd.plan(side, tib)
    ev = _ev()
    pool = {k: ev[k] for k in ("base_mint", "quote_mint", "base_vault", "quote_vault", "coin_creator")}
    u, a, b = (str(Keypair().pubkey()) for _ in range(3))
    for name in ("buy_exact_quote_in", "sell"):
        assert cp.swap_accounts(name, ev["pool"], pool, u, cp.TOKEN, cp.TOKEN, a, b, False) == \
            pd.swap_accounts(name, ev["pool"], pool, u, pd.TOKEN, pd.TOKEN, a, b, False)
        assert cp.swap_data(name, 123, 45) == pd.swap_data(name, 123, 45)
    for c in ("GLOBAL_CONFIG", "FEE_PROGRAM", "ATA_PROGRAM", "TOKEN", "TOKEN_2022", "EVENT_AUTHORITY", "GLOBAL_VOLUME",
              "FEE_CONFIG", "SELL", "BUY_EXACT_QUOTE_IN", "CU_LIMIT"):
        assert getattr(cp, c) == getattr(pd, c), c
    assert cp.b58encode(bytes(32)) == cp.NO_KEY


def test_parse_nonce_and_token_program():
    auth, bh = Keypair().pubkey(), Keypair().pubkey()
    raw = (1).to_bytes(4, "little") + (1).to_bytes(4, "little") + bytes(auth) + bytes(bh) + (5000).to_bytes(8, "little")
    n = cp.parse_nonce(raw)
    assert n == {"authority": str(auth), "blockhash": str(bh)}
    assert cp.parse_nonce(raw[:4] + (0).to_bytes(4, "little") + raw[8:]) is None
    ev = _ev()
    assert cp.token_program_for(ev["pool"], ev["base_vault"], ev["token_mint"]) == cp.TOKEN
    assert cp.token_program_for(ev["pool"], ev["base_vault"], ev["token_mint"], cp.TOKEN_2022) == cp.TOKEN_2022
    assert cp.token_program_for(ev["pool"], str(Keypair().pubkey()), ev["token_mint"]) is None


def test_features_match_filter_definition():
    ev = _ev()
    f = cp.features(ev, 6)
    assert f["log_seed_sol"] == pytest.approx(math.log1p(30.0))
    assert f["log_seed_tok"] == pytest.approx(math.log1p(10**15 / 10**6))
    assert f["hour_sin"] == pytest.approx(math.sin(2 * math.pi * 5 / 24))
    model = {"features": ["log_seed_sol", "log_seed_tok", "hour_sin", "hour_cos"], "beta": [0.5, 1, 0, 0, 0],
             "mu": [f["log_seed_sol"], 0, 0, 0], "sd": [2.0, 1, 1, 1]}
    assert cp.score(model, f) == pytest.approx(0.5)
    ev2 = _ev(False)
    assert cp.features(ev2, 6)["log_seed_tok"] == pytest.approx(f["log_seed_tok"])


def _builder():
    kp = Keypair()
    return cp.Builder(kp, str(Keypair().pubkey())), kp


@pytest.mark.parametrize("tib", [True, False])
def test_buy_variants_share_nonce_and_differ_by_tip(tib):
    b, kp = _builder()
    st = cp.state_from_event(_ev(tib), cp.parse_global(_glob_raw()), cp.TOKEN)
    assert st["token_is_base"] is tib
    nonce = str(Keypair().pubkey())
    lam = 5 * 10**7
    exp = cp.expected_tokens(st, lam)
    assert exp > 0
    from solders.transaction import VersionedTransaction
    seen = {}
    for tip in (None, (cp.SENDER_TIPS[0], 10**6)):
        ixs = b.buy_ixs(st, lam, exp // 2, 100_000, tip)
        assert str(ixs[0].program_id) == cp.SYSTEM and ixs[0].data[:4] == (4).to_bytes(4, "little")  # AdvanceNonce
        raw, sig = b.compile(ixs, nonce)
        tx = VersionedTransaction.from_bytes(__import__("base64").b64decode(raw))
        assert str(tx.message.recent_blockhash) == nonce
        swap = [ix for ix in ixs if str(ix.program_id) == cp.PROGRAM][0]
        assert swap.data[:8] == (cp.BUY_EXACT_QUOTE_IN if tib else cp.SELL)
        seen[tip is None] = (sig, len(ixs))
    assert seen[True][0] != seen[False][0] and seen[False][1] == seen[True][1] + 1


class FakeHttp:
    """Answers the probe's RPC calls; the 'sender' buy lands at slot C, the sell 2 slots later."""

    def __init__(self, landed_route="sender", d_slot=0):
        self.calls, self.landed_route, self.d_slot = [], landed_route, d_slot
        self.sigs = {}
        self.balance = 10**9
        self.tokens = 0

    def post(self, url, payload, headers=None):
        m = payload.get("method")
        self.calls.append((url, m))
        p = payload.get("params")
        if m in ("sendTransaction", "sendBundle"):
            return {"result": "ok"}
        if m == "getBalance":
            return {"result": {"value": self.balance}}
        if m == "getLatestBlockhash":
            return {"result": {"value": {"blockhash": str(Keypair().pubkey())}}}
        if m == "getTokenAccountBalance":
            return {"result": {"value": {"amount": str(self.tokens)}}}
        if m == "getSignatureStatuses":
            out = []
            for s in p[0]:
                r = self.sigs.get(s)
                out.append(r)
            return {"result": {"value": out}}
        if m == "getBlock":
            return {"result": {"transactions": []}}
        if m == "getAccountInfo":
            return {"result": {"value": None}}
        return {"result": None}


class Clk:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _probe(tmp_path, fire, monkeypatch, http=None):
    monkeypatch.setenv("CONFIRM", "1" if fire else "0")
    http = http or FakeHttp()
    clk = Clk()
    routes = []
    for name, tips, tip in (("sender", cp.SENDER_TIPS, 0.001), ("staked", [], 0.0)):
        r = cp.Route.__new__(cp.Route)
        r.name, r.url, r.mode, r.tips, r.tip_sol, r.http, r.headers = name, "https://x/" + name, "rpc", tips, tip, http, {}
        r.sent = []
        r.send = (lambda rr: (lambda raw, done: (rr.sent.append(raw), done({"route": rr.name, "ms": 1.0, "error": None}))))(r)
        routes.append(r)
    model = {"features": ["log_seed_sol", "log_seed_tok", "hour_sin", "hour_cos"], "beta": [0.0, 1, 0, 0, 0],
             "mu": [math.log1p(25.0), 0, 0, 0], "sd": [1, 1, 1, 1], "cuts": {"10.0": 0.0}}
    b, kp = _builder()
    p = cp.CreationProbe(kp, "https://rpc", routes, model, str(tmp_path / "p.jsonl"), fire=fire, nonce_pub=b.nonce_pub,
                         log=lambda s: None, http=http, clock=clk, sleep=clk.sleep, halt_path=str(tmp_path / "halt"))
    p.glob = cp.parse_global(_glob_raw())
    p.nonce_bh = str(Keypair().pubkey())
    p.start_bal = p._last_bal = http.balance
    return p, http, clk, routes


def _recs(tmp_path):
    return [json.loads(x) for x in open(tmp_path / "p.jsonl")]


def test_not_armed_logs_decision_only(tmp_path, monkeypatch):
    p, http, clk, routes = _probe(tmp_path, False, monkeypatch)
    p.on_mint(_ev()["token_mint"], 6, cp.TOKEN)
    ev = _ev()
    p.mints[ev["token_mint"]] = (6, cp.TOKEN)
    p.on_create(ev)
    r = _recs(tmp_path)[0]
    assert r["pass"] and r["would_trade"] and r["skip"] == "not armed" and r["decimals_src"] == "stream"
    assert not any(m in ("sendTransaction", "sendBundle") for _u, m in http.calls)
    assert not routes[0].sent


def test_below_cut_and_small_seed_skip(tmp_path, monkeypatch):
    p, http, clk, routes = _probe(tmp_path, True, monkeypatch)
    ev = _ev()
    ev["sol_in"] = ev["quote_in"] = 10 * 10**9
    p.on_create(ev)
    ev2 = _ev()
    ev2["sol_in"] = ev2["quote_in"] = 22 * 10**9        # >= 20 SOL but below the cut (log1p 22 < log1p 25)
    p.mints[ev2["token_mint"]] = (6, cp.TOKEN)
    p.on_create(ev2)
    r = _recs(tmp_path)
    assert r[0]["skip"].startswith("seed SOL") and r[1]["skip"].startswith("below top")


def test_armed_trade_lands_sells_and_logs(tmp_path, monkeypatch):
    p, http, clk, routes = _probe(tmp_path, True, monkeypatch)
    ev = _ev()
    st = cp.state_from_event(ev, p.glob, cp.TOKEN)

    orig = p._statuses

    def statuses(sigs):
        # first poll: the sender version landed at C; the sell lands 2 slots later
        out = []
        for s in sigs:
            if s in sell_sigs:
                out.append({"slot": ev["slot"] + 2, "err": None})
            elif s == sigs[0] and len(sigs) > 1:
                http.tokens = 777
                out.append({"slot": ev["slot"], "err": None})
            else:
                out.append(None)
        return out
    sell_sigs = set()
    real_compile = p.b.compile

    def compile_spy(ixs, bh):
        raw, sig = real_compile(ixs, bh)
        if not any(str(ix.program_id) == cp.SYSTEM and ix.data[:4] == (4).to_bytes(4, "little") for ix in ixs):
            if any(str(ix.program_id) == cp.PROGRAM for ix in ixs):
                sell_sigs.add(sig)
                http.tokens = 0       # the sell empties the account
        return raw, sig
    p._statuses = statuses
    p.b.compile = compile_spy
    rec = {"kind": "probe", "pool": ev["pool"], "mint": ev["token_mint"], "slot_c": ev["slot"]}
    assert p.busy.acquire(blocking=False)
    p._trade_guarded(ev, rec, clk(), cp.TOKEN)
    r = [x for x in _recs(tmp_path) if x.get("kind") == "probe"][0]
    assert [v["route"] for v in r["variants"]] == ["sender", "staked"]
    assert r["variants"][0]["tip_sol"] == 0.001 and r["variants"][1]["tip_sol"] == 0.0
    assert r["landed_route"] == "sender" and r["d_slot"] == 0
    assert r["sell"]["hold_slots"] == 2 and r["size_sol"] == 0.05
    assert routes[0].sent and routes[1].sent
    assert p.trades == 1 and not p.busy.locked()
    _ = (orig, st)


def test_no_land_kills_nonce(tmp_path, monkeypatch):
    p, http, clk, routes = _probe(tmp_path, True, monkeypatch)
    p.land_wait_s = 0.5
    calls = {"n": 0}

    def statuses(sigs):
        calls["n"] += 1
        if len(sigs) == 1:                 # the nonce-advance tx
            return [{"slot": 105, "err": None}]
        return [None] * len(sigs)
    p._statuses = statuses
    ev = _ev()
    rec = {"kind": "probe", "pool": ev["pool"]}
    p.busy.acquire()
    p._trade_guarded(ev, rec, clk(), cp.TOKEN)
    r = _recs(tmp_path)[-1]
    assert r["landed"] is None and r["nonce_kill"]["slot"] == 105 and "sell" not in r


def test_limits(tmp_path, monkeypatch):
    p, http, clk, routes = _probe(tmp_path, True, monkeypatch)
    p._last_bal = p.start_bal - int(0.25 * 1e9)
    ev = _ev()
    p.busy.acquire()
    p._trade_guarded(ev, {"pool": ev["pool"]}, clk(), cp.TOKEN)
    assert _recs(tmp_path)[-1]["skip"] == "max loss reached"
    (tmp_path / "halt").write_text("x")
    ev2 = _ev()
    p.mints[ev2["token_mint"]] = (6, cp.TOKEN)
    p.on_create(ev2)
    assert _recs(tmp_path)[-1]["skip"] == "halt file"


def test_watch_mint_hook():
    got = []
    w = cw.CreationWatch(lambda r: None, log=lambda s: None)
    w.on_mint = lambda m, d, prog: got.append((m, d, prog))
    keys = ["Mint1", "Payer"]
    w.on_tx(5, keys, [(cw.TOKEN_PROGRAMS[0], [0], bytes([20, 6]) + bytes(33)),
                      (cw.TOKEN_PROGRAMS[1], [0], bytes([0, 9]) + bytes(34)),
                      (cw.TOKEN_PROGRAMS[0], [0], bytes([3, 1]))])
    assert got == [("Mint1", 6, cw.TOKEN_PROGRAMS[0]), ("Mint1", 9, cw.TOKEN_PROGRAMS[1])]


def test_summary_runs(tmp_path, monkeypatch, capsys):
    p, http, clk, routes = _probe(tmp_path, True, monkeypatch)
    p.write({"kind": "probe", "pool": "P" * 44, "pass": True, "variants": [{"route": "sender"}], "landed_route": "sender",
             "d_slot": 0, "sell": {"hold_slots": 2}, "true_net_sol": -0.002, "true_net_pct": -4.0,
             "ms_seen_to_sent": 3.1, "send_results": [{"ms": 20.0}], "slot_c": 1})
    p.write({"kind": "probe", "pool": "Q" * 44, "skip": "below top 10.0% cut"})
    out = "\n".join(cp.summarize(str(tmp_path / "p.jsonl")))
    assert "buys sent 1 | landed 1" in out and "{0: 1}" in out and "total -0.0020" in out


def test_http_status_counted_and_non_json_names_status(monkeypatch):
    """12-26: a 429 text body used to raise a bare JSONDecodeError; now HttpStatusError with status, key scrubbed."""
    import http.client

    class R:
        def __init__(self, st, body):
            self.status, self.body = st, body

        def read(self):
            return self.body

    replies = []

    class C:
        def __init__(self, *a, **k):
            pass

        def request(self, *a):
            pass

        def getresponse(self):
            return replies.pop(0)

        def close(self):
            pass
    monkeypatch.setattr(http.client, "HTTPSConnection", C)
    cp.Http.stats.clear()
    replies[:] = [R(429, b"rate limited api-key=abc123-def"), R(429, b"rate limited")]
    h = cp.Http()
    try:
        h.post("https://x/?api-key=abc", {})
        raise AssertionError
    except ValueError as e:
        assert isinstance(e, cp.HttpStatusError) and e.status == 429 and "abc123" not in str(e)
    assert cp.Http.stats[429] == 2
    replies[:] = [R(503, b"")]
    try:
        cp.Http(strict=True).post("https://x/", {})
        raise AssertionError
    except cp.HttpStatusError as e:
        assert e.status == 503
    replies[:] = [R(200, b'{"result": 5}')]
    assert cp.Http().post("https://x/", {}) == {"result": 5}


def test_http_strict_retries_once_on_a_stale_kept_alive_socket(monkeypatch):
    """12-26 (grad_rts: 148 RemoteDisconnected in 76 min): a reused connection the server closed while idle gets one
    immediate retry on a fresh one; a fresh connection that fails still raises at once in strict mode."""
    import http.client
    made, plan = [], []

    class R:
        status = 200

        def read(self):
            return b'{"result": 1}'

    class C:
        def __init__(self, *a, **k):
            made.append(self)

        def request(self, *a):
            if plan.pop(0):
                raise http.client.RemoteDisconnected("Remote end closed connection without response")

        def getresponse(self):
            return R()

        def close(self):
            pass
    monkeypatch.setattr(http.client, "HTTPSConnection", C)
    cp.Http.stats.clear()
    h = cp.Http(strict=True)
    plan[:] = [False]
    assert h.post("https://x/", {}) == {"result": 1} and len(made) == 1
    plan[:] = [True, False]                 # kept-alive socket dropped, fresh one works
    assert h.post("https://x/", {}) == {"result": 1} and len(made) == 2
    assert cp.Http.stats["conn_stale"] == 1 and cp.Http.stats["conn_err"] == 0
    plan[:] = [True, True]                  # stale, then the fresh one fails too -> raises
    try:
        h.post("https://x/", {})
        raise AssertionError
    except http.client.RemoteDisconnected:
        pass
    assert cp.Http.stats["conn_err"] == 1
    h2 = cp.Http(strict=True)
    plan[:] = [True]                        # brand-new connection failing: no retry in strict
    try:
        h2.post("https://x/", {})
        raise AssertionError
    except http.client.RemoteDisconnected:
        pass
