"""12-18 Grad sniper live card: box gradlive.py (watched curves, open trade, completions) + supermeme live ingest."""
import base64
import importlib.util
import json
import os

import pytest

from tradingbot import boxgrad
from tradingbot import creation_probe as cp
from tradingbot import grad_crank as gc

HERE = os.path.dirname(os.path.abspath(__file__))
MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
WALLET = "9LEnwHy1111111111111111111111111111111111111"[:44]
CREATOR = cp.b58encode(bytes([7]) * 32)


def _load():
    pytest.importorskip("solders")
    spec = importlib.util.spec_from_file_location(
        "gradlive", os.path.join(HERE, "..", "deploy", "box-patches", "gradlive.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def curve_raw(vt, vq, rt, rq, complete=False):
    u = lambda x: int(x).to_bytes(8, "little")  # noqa: E731
    return (bytes(8) + u(vt) + u(vq) + u(rt) + u(rq) + u(10 ** 15) + bytes([1 if complete else 0])
            + cp.key(CREATOR) + bytes([0, 0]) + bytes(32))


def spl(amount):
    return bytes(64) + int(amount).to_bytes(8, "little") + bytes(93)


def pool_raw(boost):
    return bytes(245) + int(boost).to_bytes(16, "little", signed=True) + bytes(40)


class FakeRpc:
    def __init__(self, gl, curve):
        self.gl, self.curve = gl, curve
        self.acc = {}
        self.bag = 0
        self.calls = {}
        self.total = {}
        self.acc_curve = "CurveAta1111111111111111111111111111111111"
        self.bag_acct = cp.ata(WALLET, gc.TOKEN, MINT)

    def __call__(self, method, params):
        self.total[method] = self.total.get(method, 0) + 1
        if method == "getMultipleAccounts":
            if self.bag:                                  # the bag's token account, as on chain (12-26 gMA read)
                self.acc[self.bag_acct] = (bytes(64) + int(self.bag).to_bytes(8, "little") + bytes(93))
            else:
                self.acc.pop(self.bag_acct, None)         # sold + closed
            return {"value": [{"data": [base64.b64encode(self.acc[k]).decode(), "base64"]} if self.acc.get(k) is not None
                              else None for k in params[0]]}
        if method == "getTokenAccountsByOwner":
            owner, prog = params[0], params[1]["programId"]
            if prog != gc.TOKEN:
                return {"value": []}
            if owner == self.curve:
                return {"value": [{"pubkey": self.acc_curve, "account": {"data": {"parsed": {"info": {
                    "mint": MINT, "tokenAmount": {"amount": "5"}}}}}}]}
            if owner == WALLET and self.bag:
                return {"value": [{"pubkey": self.bag_acct, "account": {"data": {"parsed": {"info": {
                    "mint": MINT, "tokenAmount": {"amount": str(self.bag)}}}}}}]}
            return {"value": []}
        if method == "getAsset":
            return {"content": {"metadata": {"name": "Test Coin", "symbol": "TST"}}}
        if method == "getTokenLargestAccounts":
            return {"value": [{"address": self.acc_curve, "amount": str(200 * 10 ** 12)},
                              {"address": cp.ata(CREATOR, gc.TOKEN, MINT), "amount": str(30 * 10 ** 12)},
                              {"address": "Other1111111111111111111111111111111111111", "amount": str(50 * 10 ** 12)}]}
        if method == "getProgramAccounts":
            return [{"pubkey": p, "account": {"data": [base64.b64encode(int(a).to_bytes(8, "little")).decode(),
                                                        "base64"]}}
                    for p, a in (("a", 5), ("b", 0), ("c", 9), (self.acc_curve, 7))]
        if method == "getSignaturesForAddress":
            return [{"signature": "S2", "blockTime": 1002}, {"signature": "BUY", "blockTime": 1001}]
        if method == "getTransaction":
            assert params[0] == "BUY"
            return {"blockTime": 1001, "transaction": {"message": {"accountKeys": [WALLET, self.bag_acct]}},
                    "meta": {"preBalances": [5_000_000_000, 0],
                             "postBalances": [5_000_000_000 - 1_000_000_000 - 2_039_280, 2_039_280]}}
        raise AssertionError(method)


def test_gradlive_curves_open_trade_completion(tmp_path, monkeypatch):
    gl = _load()
    curve = cp.pda([b"bonding-curve", cp.key(MINT)], gc.PUMP)
    acc = gc.derive(MINT, curve, None, base_prog=gc.TOKEN)
    (tmp_path / "grad-watched.txt").write_text(curve + "\n")
    (tmp_path / "grad-ride.log").write_text("[garm] RIDE ARMED %s bag 1 tokens\nother line\n" % MINT[:8])
    (tmp_path / "grad-marks.jsonl").write_text(json.dumps({"pool_fee_pct": 0.9}) + "\n")
    monkeypatch.setattr(gl, "sniper_proc", lambda: {"pid": 1, "fire": True,
                                                    "env": {"GRAD_COMPLETE_MAX_SOL": "1", "GRAD_MODES": "ride"}})
    clock = [1000.0]
    rpc = FakeRpc(gl, curve)
    live = gl.Live(rpc, str(tmp_path), wallet=WALLET, now=lambda: clock[0])
    monkeypatch.setattr(live, "_usd", lambda t: setattr(live, "sol_usd", 100.0))
    vt, vq = 300_000_000_000_000, 100_000_000_000
    rt = 2 * 10 ** 12                                  # ~0.7 SOL from completion: in fire range (GRAD_COMPLETE_MAX_SOL 1)
    rpc.acc[curve] = curve_raw(vt, vq, rt, 80_000_000_000)
    s = live.tick()
    assert len(s["curves"]) == 1 and s["open"] == []
    r = s["curves"][0]
    assert r["mint"] == MINT and r["symbol"] == "TST" and r["status"] == "in fire range" and 0.5 < r["sol_left"] < 1
    assert r["top1_pct"] == 5.0 and r["dev_pct"] == 3.0 and r["holders"] == 2   # curve account and 0 balances left out
    assert r["mcap_usd"] == round(vq / 1e9 / (vt / 1e6) * 1e9 * 100)
    # a buy between reads
    clock[0] = 1001.0
    rpc.acc[curve] = curve_raw(vt - 10 ** 12, vq + 2 * 10 ** 9, rt - 10 ** 12, 82_000_000_000)
    s = live.tick()
    m1 = s["curves"][0]["m1"]
    assert m1["buys"] == 1 and m1["buy_sol"] == 2.0 and m1["chg_pct"] is None   # no read a minute back yet
    # our bag + the curve completes (frozen)
    clock[0] = 1002.0
    rpc.bag = 3 * 10 ** 12
    rpc.acc[curve] = curve_raw(vt - 2 * 10 ** 12, vq + 4 * 10 ** 9, 0, 85_000_000_000, complete=True)
    s = live.tick()
    assert s["curves"] == []                       # complete curves leave the table
    assert s["completions"][0]["curve"] == curve and s["completions"][0]["mint"] == MINT
    o = s["open"][0]
    assert o["phase"] == "frozen" and o["cost_sol"] == 1.0 and o["since_buy_s"] == 1
    assert any("RIDE ARMED" in x for x in o["log"])
    # the pool appears: migrated, valued in the pool at the marks fee
    clock[0] = 1004.0
    rpc.acc[acc["pool"]] = pool_raw(20 * 10 ** 9)
    rpc.acc[acc["pool_base_token_account"]] = spl(200 * 10 ** 12)
    rpc.acc[acc["pool_quote_token_account"]] = spl(60 * 10 ** 9)
    s = live.tick()
    c = s["completions"][0]
    assert c["t_pool"] == 1004.0 and c["lag_s"] == 2.0
    o = s["open"][0]
    want = cp.amount_out(3 * 10 ** 12, 200 * 10 ** 12, 80 * 10 ** 9, 90)
    assert o["phase"] == "pool" and o["value_sol"] == round(want / 1e9, 6) and o["pool_fee_bps"] == 90
    assert abs(o["pnl_sol"] - (want - 10 ** 9) / 1e9) < 1e-6 and o["boost_sol"] == 20.0
    # a pool trade shows, then the bag is sold
    clock[0] = 1005.0
    rpc.acc[acc["pool_quote_token_account"]] = spl(61 * 10 ** 9)
    s = live.tick()
    assert s["open"][0]["trades"][0]["side"] == "buy" and s["open"][0]["trades"][0]["sol"] == 1.0
    rpc.bag = 0
    clock[0] = 1006.0
    assert live.tick()["open"] == []
    # a restart keeps the completion (checkpoint file)
    live2 = gl.Live(rpc, str(tmp_path), wallet=WALLET, now=lambda: clock[0])
    assert live2.comps[curve]["t_pool"] == 1004.0


def test_live_ingest_and_by_curve(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "tok")
    assert boxgrad.live_ingest("bad", b"{}")[0] == 401
    assert boxgrad.live_ingest("tok", b"not json")[0] == 400
    v0, _ = boxgrad.live()
    code, _ = boxgrad.live_ingest("tok", json.dumps({"curves": [{"curve": "C"}], "open": []}).encode(), now=50.0)
    v1, snap = boxgrad.live()
    assert code == 200 and v1 == v0 + 1 and snap["curves"][0]["curve"] == "C" and snap["rx"] == 50.0
    d = str(tmp_path)
    rows = [{"kind": "garm", "mode": "ride", "curve": "C1", "t": 1000.0},
            {"kind": "garm", "mode": "ride", "curve": "C2", "t": 1000.0, "skip": "curve too small (40 SOL)"}]
    body = json.dumps({"name": "rows", "ident": "1-abc", "start": 0,
                       "data": "\n".join(json.dumps(r) for r in rows) + "\n"}).encode()
    assert boxgrad.ingest(d, "tok", body, now=1000.0)[0] == 200
    f = boxgrad.feed(d, now=1100.0)
    assert f["by_curve"]["C1"]["fired"] == ["ride"] and f["by_curve"]["C2"]["skip"].startswith("curve too small")


def test_gradlive_hides_junk_curves_and_caps_top_holder(tmp_path, monkeypatch):
    """12-18 Jerome's first box run: 0 SOL curves with top 1 > 100% and a 727k 'SOL' curve showed in the table."""
    gl = _load()
    cfg = gl.sniper_cfg({})
    ok = gl.parse_curve(curve_raw(300 * 10 ** 12, 100 * 10 ** 9, 2 * 10 ** 12, 80 * 10 ** 9))
    assert gl.curve_junk(ok, cfg) is None
    empty = gl.parse_curve(curve_raw(1073 * 10 ** 12, 30 * 10 ** 9, 500 * 10 ** 12, 0))
    assert gl.curve_junk(empty, cfg).startswith("< 60")
    huge = gl.parse_curve(curve_raw(300 * 10 ** 12, 800_000 * 10 ** 9, 2 * 10 ** 12, 727_242 * 10 ** 9))
    assert gl.curve_junk(huge, cfg) == "non-standard reserves"
    # top 1 never over 100%, even when the supply passed in is too small
    th = gl.top_holders([{"address": "a", "amount": "130"}, {"address": "b", "amount": "10"}], 100, set(), None)
    assert th["top1_pct"] <= 100 and th["top10_pct"] <= 100
    assert gl.mint_supply(bytes(36) + (777).to_bytes(8, "little") + bytes(38)) == 777
    # in a tick: the junk curve is counted under hidden and gets no mint / holder reads
    curve = cp.pda([b"bonding-curve", cp.key(MINT)], gc.PUMP)
    junk = "Junk111111111111111111111111111111111111111"
    (tmp_path / "grad-watched.txt").write_text(curve + "\n" + junk + "\n")
    monkeypatch.setattr(gl, "sniper_proc", lambda: None)
    rpc = FakeRpc(gl, curve)
    rpc.acc[curve] = curve_raw(300 * 10 ** 12, 100 * 10 ** 9, 2 * 10 ** 12, 80 * 10 ** 9)
    rpc.acc[junk] = curve_raw(1073 * 10 ** 12, 30 * 10 ** 9, 500 * 10 ** 12, 0)
    rpc.acc[MINT] = bytes(36) + (10 ** 15 // 2).to_bytes(8, "little") + bytes(38)   # real mint supply 500M
    live = gl.Live(rpc, str(tmp_path), wallet=WALLET, now=lambda: 1000.0)
    monkeypatch.setattr(live, "_usd", lambda t: None)
    s = live.tick()
    assert [r["curve"] for r in s["curves"]] == [curve]
    assert s["hidden"] == {"< 60 SOL at completion": 1}
    assert s["curves"][0]["top1_pct"] == 10.0          # 50M of the mint's real 500M supply (curve field says 1B)


def test_sol_usd_falls_back_and_clears_errors(tmp_path, monkeypatch):
    """12-20: Coinbase v2 spot answered 404 from the box: the next source fills the price, no error kept."""
    import io
    import urllib.error
    gl = _load()
    live = gl.Live(lambda *a, **k: None, str(tmp_path), wallet=None, now=lambda: 1000.0)
    live.errors.append("SOL/USD: old")
    live.errors.append("mint: other")

    def fake(req, timeout=5):
        url = req.full_url
        if "exchange.coinbase" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        if "binance" in url:
            return io.BytesIO(json.dumps({"price": "123.45"}).encode())
        raise AssertionError(url)
    monkeypatch.setattr(gl.urllib.request, "urlopen", fake)
    live._usd(1000.0)
    assert live.sol_usd == 123.45 and live.sol_usd_src == "binance"
    assert list(live.errors) == ["mint: other"]

    def dead(req, timeout=5):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", None, None)
    monkeypatch.setattr(gl.urllib.request, "urlopen", dead)
    live._usd(5000.0)
    assert live.sol_usd == 123.45
    assert live.errors[-1].startswith("SOL/USD: every source failed")


def test_completion_recorded_when_migrated_before_first_complete_read(tmp_path, monkeypatch):
    """12-20 (Jerome: completions missing): the bot's MigrateV2 lands in the completion slot, so the first complete
    read shows real SOL 0; the junk check (< 60 SOL at completion) used to drop it before it was recorded."""
    gl = _load()
    curve = cp.pda([b"bonding-curve", cp.key(MINT)], gc.PUMP)
    acc = gc.derive(MINT, curve, None, base_prog=gc.TOKEN)
    (tmp_path / "grad-watched.txt").write_text(curve + "\n")
    monkeypatch.setattr(gl, "sniper_proc", lambda: {"pid": 1, "fire": True, "env": {"GRAD_MODES": "ride"}})
    clock = [1000.0]
    rpc = FakeRpc(gl, curve)
    live = gl.Live(rpc, str(tmp_path), wallet=WALLET, now=lambda: clock[0])
    monkeypatch.setattr(live, "_usd", lambda t: setattr(live, "sol_usd", 100.0))
    vt, vq = 300_000_000_000_000, 100_000_000_000
    rpc.acc[curve] = curve_raw(vt, vq, 2 * 10 ** 12, 80_000_000_000)
    assert len(live.tick()["curves"]) == 1
    clock[0] = 1001.0                                  # completed AND migrated between reads: real SOL 0, pool exists
    rpc.acc[curve] = curve_raw(vt - 2 * 10 ** 12, vq + 4 * 10 ** 9, 0, 0, complete=True)
    rpc.acc[acc["pool"]] = pool_raw(20 * 10 ** 9)
    s = live.tick()
    c = s["completions"][0]
    assert c["curve"] == curve and c["migrated_on_first_read"] is True and 80 < c["real_sol"] < 81
    assert c["left_before_sol"] is not None and c["left_before_sol"] > 0 and "cap_sol" in c   # 12-31 window check
    clock[0] = 1002.0
    c = live.tick()["completions"][0]
    assert c["t_pool"] == 1002.0
    # a curve first seen already complete and drained (e.g. at a gradlive restart) is still left out
    live2 = gl.Live(rpc, str(tmp_path / "x"), wallet=WALLET, now=lambda: clock[0]) if (tmp_path / "x").mkdir() is None else None
    (tmp_path / "x" / "grad-watched.txt").write_text(curve + "\n")
    monkeypatch.setattr(live2, "_usd", lambda t: setattr(live2, "sol_usd", 100.0))
    assert live2.tick()["completions"] == []


def test_rpc_cap_and_trade_flag(tmp_path, monkeypatch):
    """12-26: gradlive's own request cap; slower while grad_arm's trade flag says a trade is open."""
    gl = _load()
    import time as _t
    flag = tmp_path / "grad-trade-open.json"
    clock = [0.0]
    r = gl.Rpc("https://x/?api-key=k", rps=2.0, rps_trade=0.5, flag=str(flag), clock=lambda: clock[0],
               sleep=lambda d: clock.__setitem__(0, clock[0] + d))
    for _ in range(5):
        r._take()
    assert 1.9 <= clock[0] <= 2.1                      # 5 requests at 2/s (bucket of 1: first is free)
    flag.write_text(json.dumps({"open": True, "t": _t.time()}))
    r._flag_t = 0
    c0 = clock[0]
    for _ in range(3):
        r._take()
    assert clock[0] - c0 >= 3.9                        # 0.5/s while a trade is open
    flag.write_text(json.dumps({"open": True, "t": _t.time() - 60}))   # stale flag = not open
    r._flag_t = 0
    assert r.trade_open() is False


# -- 12-29 rts / top holders from grad_arm's checkpoints + bar check (Jerome: live RTS, grey out failing coins) --
def test_rts_from_ckpt_matches_grad_rts(tmp_path):
    from tradingbot import grad_rts as grts
    m = _load()
    w = {"a": 3, "b": 1, "c": 3, "d": 2}
    pos = {"a": 5e7, "b": 2e8, "c": 0.5, "d": 1e6}
    d = {"curve": "C1", "state": "ready", "w": w, "pos": pos, "trades": 9, "t_ready": 100.0, "t_tail": 150.0}
    r = m.rts_from_ckpt(d, 160.0)
    assert r["rts"] == round(grts.rts_of(w)[0], 4) == 0.5
    h = grts.holders_of(pos)
    assert r["rts_top10"] == h["top10"] and r["rts_top1"] == h["top1"]
    assert r["rts_fresh"] and r["rts_age_s"] == 10.0
    loading = m.rts_from_ckpt(dict(d, state="hist"), 160.0)
    assert loading["rts"] is None and loading["rts_top10"] is None and loading["rts_state"] == "hist"
    # file cache: reads once, re-reads on mtime change, gone file -> None
    f = m.RtsFiles()
    p = tmp_path / "C1.json"
    p.write_text(json.dumps(d))
    assert f.get(str(tmp_path), "C1", 160.0)["rts"] == 0.5
    d2 = dict(d, w={"a": 3, "b": 1})
    p.write_text(json.dumps(d2))
    os.utime(p, (1, 999))
    assert f.get(str(tmp_path), "C1", 160.0)["rts"] == 0.5 and f.get(str(tmp_path), "C1", 160.0)["rts_wallets"] == 2
    p.unlink()
    assert f.get(str(tmp_path), "C1", 160.0) is None


def test_bar_check_uses_running_limits():
    m = _load()
    cfg = m.sniper_cfg({"GRAD_RIDE_MAX_RTS": "0.35", "GRAD_RIDE_MAX_TOP10": "0.5", "GRAD_HOLDERS": "bal"})
    assert cfg["top10_max"] == 0.5 and cfg["top1_max"] == 0.0 and cfg["holders_mode"] == "bal"
    ok = m.bar_check({"rts": 0.30, "top10_pct": 40.0, "top1_pct": 30.0}, cfg)
    assert ok["pass"] and not ok["fails"]                     # top1 rule off: 30% never fails
    bad = m.bar_check({"rts": 0.41, "top10_pct": 50.0, "rts_top10": 0.1}, cfg)
    assert {f["gate"] for f in bad["fails"]} == {"rts", "top10"}   # bal: balance read (50% >= 50%), not history
    pend = m.bar_check({"rts": None, "top10_pct": None}, cfg)
    assert not pend["fails"] and set(pend["pending"]) == {"rts", "top10"} and not pend["pass"]
    hist = m.sniper_cfg({"GRAD_RIDE_MAX_TOP10": "0.3", "GRAD_RIDE_MAX_TOP1": "0.1"})
    r = m.bar_check({"top10_pct": 10.0, "rts_top10": 0.31, "rts_top1": 0.10}, hist)
    assert [f["gate"] for f in r["fails"]] == ["top10"]       # history mode; top1 exactly at the cut passes


def test_rts_dir_from_sniper_env(tmp_path):
    m = _load()
    assert m.rts_dir(None).endswith("grad-rts")
    assert m.rts_dir({"pid": None, "env": {"GRAD_RTS_DIR": "/x/y"}}) == "/x/y"
