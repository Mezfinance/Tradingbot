import base64
import json
import threading
import time
import types

import pytest

solders = pytest.importorskip("solders")
from solders.keypair import Keypair  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402

from tradingbot import creation_probe as cp  # noqa: E402
from tradingbot import grad_arm as ga  # noqa: E402
from tradingbot import grad_crank as gc  # noqa: E402
from tests.test_creation_probe import _glob_raw  # noqa: E402

ga.RIDE_MIN_SOL = 0.0   # test curves complete for tiny amounts; the dust floor has its own test

WA = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"


def _curve_raw(rt, rq, complete=False, vt=None, vq=None, creator=None):
    raw = bytearray(151)
    raw[:8] = bytes([23, 183, 248, 55, 96, 216, 172, 96])
    vt = vt if vt is not None else rt + 279 * 10 ** 12
    vq = vq if vq is not None else rq + 30 * 10 ** 9
    for o, v in ((8, vt), (16, vq), (24, rt), (32, rq), (40, 10 ** 15)):
        raw[o:o + 8] = int(v).to_bytes(8, "little")
    raw[48] = 1 if complete else 0
    raw[49:81] = bytes(creator or Keypair().pubkey())
    return bytes(raw)


class Http:
    def __init__(self, mint, sim_err=None, logs=None):
        self.mint, self.sim_err, self.logs, self.calls = mint, sim_err, logs or ["Program log: ok"], []
        self.mints = {ga.curve_of(mint): mint}

    def new_curve(self):
        m = str(Keypair().pubkey())
        self.mints[ga.curve_of(m)] = m
        return ga.curve_of(m)

    def post(self, url, payload, headers=None):
        m = payload["method"]
        self.calls.append(m)
        if m == "getTokenAccountsByOwner":
            owner, prog = payload["params"][0], payload["params"][1]["programId"]
            acc = lambda m: {"account": {"data": {"parsed": {"info": {"mint": m}}}}}  # noqa: E731
            if prog != cp.TOKEN_2022:   # the curve's WSOL quote ATA + a spam USDC ATA come back first
                return {"result": {"value": [acc(gc.WSOL), acc("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")]}}
            return {"result": {"value": [acc(self.mints[owner])] if owner in self.mints else []}}
        if m == "getBalance":
            return {"result": {"value": 100_000_000}}
        if m == "simulateTransaction":
            tok = bytearray(165)
            tok[64:72] = (123_456).to_bytes(8, "little")
            return {"result": {"value": {"err": self.sim_err, "logs": self.logs, "unitsConsumed": 321_000,
                                         "accounts": [{"lamports": 40_000_000},
                                                      {"data": [base64.b64encode(bytes(tok)).decode(), "base64"]}]}}}
        if m == "getMultipleAccounts":
            b, q = bytearray(165), bytearray(165)
            b[64:72] = (200 * 10 ** 12).to_bytes(8, "little")
            q[64:72] = (90 * 10 ** 9).to_bytes(8, "little")
            return {"result": {"value": [{"data": [base64.b64encode(bytes(b)).decode()]},
                                         {"data": [base64.b64encode(bytes(q)).decode()]}]}}
        if m == "getSignaturesForAddress":
            return {"result": [{"signature": "s2"}, {"signature": "s1"}]}
        if m == "getTransaction":
            return {"result": None}
        return {"result": None}


def _arm(tmp_path, monkeypatch, fire=False, confirm="0", sim_err=None, logs=None):
    monkeypatch.setenv("CONFIRM", confirm)
    mint = str(Keypair().pubkey())
    http = Http(mint, sim_err, logs)
    routes = []
    for name, tips, tip in (("jito", ga.gp.JITO_TIPS, 0.002), ("sender", cp.SENDER_TIPS, 0.001), ("staked", [], 0.0)):
        r = cp.Route.__new__(cp.Route)
        r.name, r.tips, r.tip_sol, r.sent = name, tips, tip, []
        r.mode = "bundle" if name == "jito" else "rpc"
        r.send = (lambda rr: (lambda raw, done: rr.sent.append(raw)))(r)
        routes.append(r)
    kp = Keypair()
    p = ga.Arm(kp, "https://rpc", routes, str(tmp_path / "a.jsonl"), fire=fire, http=http, log=lambda x: None,
               nonce_pub="11111111111111111111111111111113", sleep=lambda s: None, seed_sol=85.0)
    p.glob = cp.parse_global(_glob_raw())
    fr = str(Keypair().pubkey())
    alt = gc.lookup_table(cp.SYSTEM, gc.alt_static(p.glob, WA, p.b.me, list(cp.SENDER_TIPS) + list(ga.gp.JITO_TIPS),
                                                   extra=[fr]))
    p.setup(complete_max_sol=0.5, hold_s=0.0, alt=alt,
            pump_g={"withdraw_authority": WA, "fee_recipient": fr, "pool_migration_fee": 0})
    p.recent_bh = p.nonce_bh = str(Keypair().pubkey())
    p.start_bal = p._last_bal = 100_000_000
    return p, http, routes, mint


def _rows(tmp_path, kind=None, wait=2.0):
    t_end = time.time() + wait
    while True:
        rows = [json.loads(x) for x in open(tmp_path / "a.jsonl").read().splitlines()] \
            if (tmp_path / "a.jsonl").exists() else []
        sel = [r for r in rows if kind is None or r["kind"] == kind]
        if sel or time.time() > t_end:
            return sel
        time.sleep(0.02)


def test_decide_modes():
    c = ga.gc.parse_curve(_curve_raw(10 ** 11, 84 * 10 ** 9))       # 0.1M tokens left: tiny cost
    assert ga.decide(c, {}, ("complete", "race"), 0.5, "C") == "complete"
    assert ga.decide(c, {("C", "complete"): 1}, ("complete", "race"), 0.5, "C") is None
    assert ga.decide(c, {}, ("race",), 0.5, "C") is None
    far = ga.gc.parse_curve(_curve_raw(4 * 10 ** 12, 80 * 10 ** 9))  # ~1.2 SOL left
    assert ga.decide(far, {}, ("complete",), 0.5, "C") is None
    done = ga.gc.parse_curve(_curve_raw(0, 85 * 10 ** 9, complete=True))
    assert ga.decide(done, {}, ("complete", "race"), 0.5, "C") == "race"
    migrated = ga.gc.parse_curve(_curve_raw(0, 0, complete=True))
    assert ga.decide(migrated, {}, ("complete", "race"), 0.5, "C") is None


def test_decide_skips_near_empty_curves():
    # 12-17 box: 'completing' curves with 0.37-0.47 SOL real, pools ended at 0.08 SOL
    junk_done = ga.gc.parse_curve(_curve_raw(0, 470_000_000, complete=True))
    assert ga.decide(junk_done, {}, ("complete", "race"), 0.5, "C", 60.0) is None
    assert ga.decide(junk_done, {}, ("complete", "race"), 0.5, "C") == "race"
    junk_near = ga.gc.parse_curve(_curve_raw(10 ** 11, 370_000_000))
    assert ga.decide(junk_near, {}, ("complete", "race"), 0.5, "C", 60.0) is None
    ok = ga.gc.parse_curve(_curve_raw(10 ** 11, 84 * 10 ** 9))
    assert ga.decide(ok, {}, ("complete", "race"), 0.5, "C", 60.0) == "complete"
    done = ga.gc.parse_curve(_curve_raw(0, 85 * 10 ** 9, complete=True))
    assert ga.decide(done, {}, ("complete", "race"), 0.5, "C", 60.0) == "race"


def test_dry_complete_simulates_sends_nothing(tmp_path, monkeypatch):
    p, http, routes, mint = _arm(tmp_path, monkeypatch, fire=True)   # fire without CONFIRM=1 stays dry
    assert not p.fire
    curve = ga.curve_of(mint)
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = _rows(tmp_path, "garm")[-1]
    assert r["mode"] == "complete" and r["mint"] == mint and r["would_trade"]
    # with the 2 boost extras the complete tx only fits without the nonce: jito rebuilds on a blockhash
    assert set(r["sizes"]) == {"jito(no nonce)", "sender", "staked"}, r["sizes"]
    assert r["sizes"]["jito(no nonce)"] <= gc.TX_LIMIT
    assert r["sizes"]["sender"] > gc.TX_LIMIT and r["sizes"]["staked"] > gc.TX_LIMIT
    assert r["sim"]["units"] == 321_000 and r["sim"]["tokens"] == 123_456 and abs(r["sim"]["sol_spent"] - 0.06) < 1e-9
    assert r["need_sol"] > 0.05 and r["curve_max_cost"] > 0
    assert http.calls.count("simulateTransaction") == 1
    assert not any(rt.sent for rt in routes) and "sendTransaction" not in http.calls
    a = _rows(tmp_path, "garm_after")[-1]
    assert a["quote_sol"] == 90.0 and "net_sol" in a and a["pool_txs_seen"] == 2
    # one fire per curve per mode
    p.handle({"slot": 10, "curve": curve, "raw": _curve_raw(5 * 10 ** 10, 84 * 10 ** 9)}, None)
    assert len(_rows(tmp_path, "garm")) == 1


def test_dry_race_noop_flag(tmp_path, monkeypatch):
    p, http, routes, mint = _arm(tmp_path, monkeypatch, logs=["Program log: Bonding curve already migrated"])
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(0, 85 * 10 ** 9, complete=True)}, None)
    r = _rows(tmp_path, "garm")[-1]
    assert r["mode"] == "race" and r["sim"]["crank_noop"] and r["min_out"] < r["exp_tokens"]


def test_armed_blocks(tmp_path, monkeypatch):
    p, http, routes, mint = _arm(tmp_path, monkeypatch, fire=True, confirm="1")
    assert p.fire
    p.nonce_bh = None
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    assert _rows(tmp_path, "garm")[-1]["skip"] == "no nonce"
    p.nonce_bh = str(Keypair().pubkey())
    p._last_bal = p.start_bal = 20_000_000                          # 0.02 SOL < 0.05 + curve + reserve
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    assert _rows(tmp_path, "garm")[-1]["skip"].startswith("wallet")
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, 0.0)
    assert _rows(tmp_path, "garm")[-1]["skip"].startswith("stale push")
    assert not any(rt.sent for rt in routes)


def test_pure_helpers_and_summary(tmp_path, monkeypatch, capsys):
    pool = "P"
    txs = [{"slot": 5, "transaction": {"message": {"accountKeys": ["mig", gc.PUMP]}}, "meta": {
        "preTokenBalances": [], "postTokenBalances": [{"owner": pool, "mint": gc.WSOL,
                                                        "uiTokenAmount": {"amount": str(67 * 10 ** 9)}}]}},
           {"slot": 5, "transaction": {"message": {"accountKeys": [{"pubkey": "big"}]}}, "meta": {
               "preTokenBalances": [{"owner": pool, "mint": gc.WSOL, "uiTokenAmount": {"amount": str(67 * 10 ** 9)}}],
               "postTokenBalances": [{"owner": pool, "mint": gc.WSOL,
                                      "uiTokenAmount": {"amount": str(131 * 10 ** 9)}}]}}]
    f = ga.pool_first_txs(txs, pool)
    assert f[0]["migration"] and f[0]["sol_in"] == 67.0 and f[1]["payer"] == "big" and f[1]["sol_in"] == 64.0
    p, http, routes, mint = _arm(tmp_path, monkeypatch)
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    _rows(tmp_path, "garm_after")
    ga.summarize(str(tmp_path / "a.jsonl"))
    out = capsys.readouterr().out
    assert "== complete: 1 triggers, 1 simulated, 1 sim OK" in out and "+hold dry net" in out


def test_wrong_mint_never_used(tmp_path, monkeypatch):
    """12-17 dry run: the first token account the curve owns was often WSOL / spam -> wrong MigrateV2 accounts."""
    p, http, routes, mint = _arm(tmp_path, monkeypatch)
    p.handle({"slot": 9, "curve": str(Keypair().pubkey()), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = _rows(tmp_path, "garm")[-1]
    assert r["skip"] == "no mint maps to this curve" and gc.WSOL in r["mints_seen"]
    assert "simulateTransaction" not in http.calls


def test_race_not_complete_resims(tmp_path, monkeypatch, capsys):
    """12-17: race sim 6006 although the push said complete -> curve state before the sim + delayed re-sims."""
    p, http, routes, mint = _arm(tmp_path, monkeypatch, sim_err={"InstructionError": [4, {"Custom": 6006}]})
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(0, 85 * 10 ** 9, complete=True)}, None)
    r = _rows(tmp_path, "garm")[-1]
    assert r["mode"] == "race" and r["sim_curve"] == {"slot": None, "exists": False}
    rs = _rows(tmp_path, "garm_resim")[-1]
    assert [t["wait_s"] for t in rs["tries"]] == list(ga.RESIM_WAITS) and rs["push_slot"] == 9
    assert http.calls.count("simulateTransaction") == 1 + len(ga.RESIM_WAITS)
    ga.summarize(str(tmp_path / "a.jsonl"))
    assert "6006 (curve not complete) diagnostics: 1" in capsys.readouterr().out


def test_complete_creates_token_ata_before_curve_buy(tmp_path, monkeypatch):
    """12-17 dry run 3012 AccountNotInitialized: our token account must exist before the curve buy."""
    p, http, routes, mint = _arm(tmp_path, monkeypatch)
    info = p._prep(ga.curve_of(mint), _curve_raw(10 ** 11, 84 * 10 ** 9))
    c = gc.parse_curve(_curve_raw(10 ** 11, 84 * 10 ** 9))
    for init in (False, True):
        p.pump_g["uva_exists"] = not init
        ixs, _ = p.build("complete", c, info, None)
        progs = [str(ix.program_id) for ix in ixs]
        i_cb = next(i for i, ix in enumerate(ixs) if bytes(ix.data)[:8] == gc.PUMP_BUY)
        tok = cp.ata(p.b.me, info["prog"], mint)
        creates = [i for i, ix in enumerate(ixs) if str(ix.program_id) == cp.ATA_PROGRAM
                   and str(ix.accounts[1].pubkey) == tok]
        assert len(creates) == 1 and creates[0] < i_cb
        inits = [i for i, ix in enumerate(ixs) if bytes(ix.data)[:8] == gc.PUMP_INIT_UVA]
        assert (inits == [i_cb - 1]) if init else not inits
        assert progs.count(gc.PUMP) >= 2


def test_mayhem_uses_reserved_recipients(tmp_path, monkeypatch):
    p, http, routes, mint = _arm(tmp_path, monkeypatch)
    res_amm, res_pump = [str(Keypair().pubkey()) for _ in range(3)], [str(Keypair().pubkey()) for _ in range(2)]
    p.amm_reserved, p.pump_g["reserved_recipients"] = res_amm, res_pump
    raw = bytearray(_curve_raw(10 ** 11, 84 * 10 ** 9))
    raw[81] = 1
    info = p._prep(ga.curve_of(mint), bytes(raw))
    assert info["mayhem"] and info["fee_recipient"] in res_pump
    assert info["st"]["global"]["protocol_recipients"] == res_amm
    assert p.glob["protocol_recipients"] != res_amm          # shared glob untouched
    mint2 = str(Keypair().pubkey())
    http.mints[ga.curve_of(mint2)] = mint2
    info2 = p._prep(ga.curve_of(mint2), _curve_raw(10 ** 11, 84 * 10 ** 9))
    assert not info2["mayhem"] and info2["fee_recipient"] == p.pump_g["fee_recipient"]
    assert info2["st"]["global"]["protocol_recipients"] == p.glob["protocol_recipients"]


def test_reserved_parsers():
    ks = [Keypair().pubkey() for _ in range(8)]
    g = bytearray(800)
    g[483:515] = bytes(ks[0])
    for i in range(7):
        g[516 + 32 * i:548 + 32 * i] = bytes(ks[i + 1])
    assert gc.parse_pump_global(bytes(g))["reserved_recipients"] == [str(k) for k in ks]
    a = bytearray(700)
    a[385:417] = bytes(ks[0])
    a[418:450] = bytes(ks[1])
    assert gc.parse_amm_reserved(bytes(a)) == [str(ks[0]), str(ks[1])]
    assert gc.parse_amm_reserved(b"") == []


def test_summary_migration_lag(tmp_path):
    rows = [{"kind": "garm", "mode": "race", "curve": "C%d" % i, "slot": 100, "t": i, "rem_sol": 0,
             "sim": {"err": {"x": 1}, "logs": ["Program log: AnchorError caused by account: associated_user. Error"]},
             "mayhem": i == 0} for i in range(4)]
    rows += [{"kind": "garm_after", "mode": "race", "curve": "C%d" % i, "mig_lag_slots": lag}
             for i, lag in enumerate((0, 1, 2, 5))]
    f = tmp_path / "s.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows))
    out = []
    ga.summarize(str(f), out.append)
    txt = "\n".join(out)
    assert "reachable (>= push+1) 3 of 4" in txt and "associated_user 4" in txt and "mayhem / -" in txt


def _arm_split(tmp_path, monkeypatch, **kw):
    p, http, routes, mint = _arm(tmp_path, monkeypatch, **kw)
    p.split = True
    for r in routes:
        r.bundles = []
        r.send_bundle = (lambda rr: (lambda raws, done: (rr.bundles.append(list(raws)), done({"route": rr.name}))))(r)
    return p, http, routes, mint


def test_bundle_ixs_split():
    """12-17 box sim MaxInstructionTraceLengthExceeded: Jerome = race 2 txs, complete 3 txs in one Jito bundle."""
    kp = Keypair()
    me = str(kp.pubkey())
    glob = cp.parse_global(_glob_raw())
    mint = str(Keypair().pubkey())
    acc = gc.derive(mint, me, WA)
    st = ga.gp.state_for(gc.event_for(acc), glob, str(Keypair().pubkey()), cp.TOKEN, 67.4e9, 2.069e14)
    b = cp.Builder(kp, "11111111111111111111111111111113")
    tip = (ga.gp.JITO_TIPS[0], 10 ** 6)
    race = gc.bundle_ixs(b, acc, st, 10 ** 7, 1, 10 ** 6, 450_000, 200_000, tip=tip)
    assert len(race) == 2 and b.nonce_pub                       # builder nonce untouched
    assert [bytes(ix.data)[:8] for ix in race[0][2:]] == [gc.MIGRATE_V2]
    assert str(race[1][-1].program_id) == cp.SYSTEM and str(race[1][-1].accounts[1].pubkey) == tip[0]
    assert not any(str(ix.program_id) == cp.SYSTEM and bytes(ix.data)[:4] == bytes([4, 0, 0, 0])
                   for tx in race for ix in tx)                  # no nonce advance anywhere
    assert any(str(ix.program_id) == gc.PUMP_AMM for ix in race[1])
    comp = gc.bundle_ixs(b, acc, st, 10 ** 7, 1, 10 ** 6, 450_000, 200_000, tip=tip, complete={
        "creator": str(Keypair().pubkey()), "fee_recipient": str(Keypair().pubkey()), "amount": 10 ** 12,
        "max_cost": 10 ** 9, "init_uva": True})
    assert len(comp) == 3 and bytes(comp[0][-1].data)[:8] == gc.PUMP_BUY
    assert bytes(comp[0][-2].data)[:8] == gc.PUMP_INIT_UVA and str(comp[0][2].program_id) == cp.ATA_PROGRAM
    assert comp[1][2:] == race[0][2:]
    alt = gc.lookup_table(cp.SYSTEM, gc.alt_static(glob, WA, me, list(ga.gp.JITO_TIPS)))
    for tx in comp:
        assert gc.compile_tx(kp, tx, cp.SYSTEM, [alt])[2] <= gc.TX_LIMIT


def test_dry_bundle_race_and_complete(tmp_path, monkeypatch, capsys):
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    seen = {}
    if ga.gfork is not None:
        def fake_run(rpc, payer, txs, min_slot=None, watch=None, clock_ts=None, fund_lamports=None):
            seen.update(n=len(txs), fund=fund_lamports, payer=payer, slot=min_slot)
            return {"ok": True, "txs": [{"ok": True, "cu": 1}, {"ok": True, "cu": 2}], "pool_existed_before": False,
                    "pool_created": True, "tok_before": 0, "tok": 100, "pool_quote": 90 * 10 ** 9, "ms": 5}
        monkeypatch.setattr(ga.gfork, "run", fake_run)
        monkeypatch.setattr(ga.gfork, "available", lambda: True)
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(0, 85 * 10 ** 9, complete=True)}, None)
    r = _rows(tmp_path, "garm")[-1]
    assert r["mode"] == "race" and r["bundle"] and set(r["sizes"]) == {"jito:crank", "jito:buy"}
    if ga.gfork is not None:                                    # 12-17 race fork: crank tx then buy tx, funded
        assert seen["n"] == 2 and seen["slot"] == 9 and seen["fund"] >= int(p.sol * 1e9)
        assert r["race_fork"]["tokens"] == 100 and r["race_fork"]["tok_vs_exp"] is not None
    assert [x["tx"] for x in r["sims"]] == ["crank", "buy"] and r["sim"]["tx"] == "crank"
    rs = _rows(tmp_path, "garm_resim")[-1]
    assert rs["bundle"] and len(rs["tries"]) == len(ga.RESIM_WAITS) and rs["buy_tokens"] == 123_456
    p.complete_pool_buy = True                                  # GRAD_COMPLETE_POOL_BUY 1 (old 3-tx bundle)
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x["mode"] == "complete"][-1]
    assert set(r["sizes"]) == {"jito:curve", "jito:crank", "jito:buy"} and max(r["sizes"].values()) <= gc.TX_LIMIT
    assert [x["tx"] for x in r["sims"]] == ["curve", "crank", "buy", "curve+crank"]
    assert r["joint"]["size"] <= gc.TX_LIMIT and "pool_created" in r["joint"]
    assert not any(rt.sent or rt.bundles for rt in routes) and "sendTransaction" not in http.calls
    _rows(tmp_path, "garm_after")
    ga.summarize(str(tmp_path / "a.jsonl"))
    out = capsys.readouterr().out
    assert "BUNDLE first sims" in out and "buy tx OK on a re-sim in 1 of 1" in out
    if ga.gfork is not None:
        assert "RACE FORK (local mainnet copy" in out and "WE MIGRATED + bought 1" in out


def test_armed_bundle_sends_one_bundle(tmp_path, monkeypatch):
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch, fire=True, confirm="1")
    p.nonce_bh = None                                           # bundle mode needs no nonce
    p._await_land = lambda variants, poll=0.05: None
    p.land_wait_s = 0
    p.handle({"slot": 9, "curve": http.new_curve(), "raw": _curve_raw(0, 85 * 10 ** 9, complete=True)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    jito = next(r for r in routes if r.name == "jito")
    assert len(jito.bundles) == 1 and len(jito.bundles[0]) == 2
    assert not any(r.sent for r in routes) and not any(r.bundles for r in routes if r.name != "jito")
    assert t["landed"] is None and "nonce_kill" not in t and t["no_nonce_waited"]
    assert len(t["variants"][0]["sigs"]) == 2


def test_curve_buy_v2_and_buyback_parse():
    """12-17 box: legacy curve buy failed 6062 BuybackFeeRecipientMissing -> buy_v2 (docs BUY.md, 27 accounts)."""
    kp = Keypair()
    me = str(kp.pubkey())
    raw = bytearray(1104)
    bb = [str(Keypair().pubkey()) for _ in range(8)]
    for i, k in enumerate(bb):
        raw[741 + 32 * i:773 + 32 * i] = bytes(Pubkey.from_string(k))
    raw[997:1005] = (50).to_bytes(8, "little")
    g = gc.parse_pump_global(bytes(raw))
    assert g["buyback_recipients"] == bb and g["buyback_bps"] == 50
    mint, creator, fr = (str(Keypair().pubkey()) for _ in range(3))
    ix = gc.curve_buy_v2_ix(mint, me, creator, fr, bb[3], 10 ** 12, 10 ** 9, base_prog=cp.TOKEN)
    names = [n for n, _a, _w in gc.curve_buy_v2_accounts(mint, me, creator, fr, bb[3])]
    assert len(ix.accounts) == 27 and names[8] == "buyback_fee_recipient" and names[-1] == "program"
    assert str(ix.accounts[8].pubkey) == bb[3] and ix.accounts[8].is_writable
    assert str(ix.accounts[13].pubkey) == me and ix.accounts[13].is_signer
    assert str(ix.accounts[2].pubkey) == gc.WSOL
    d = bytes(ix.data)
    assert d[:8] == gc.PUMP_BUY_V2 and len(d) == 25 and d[-1] == 1
    glob = cp.parse_global(_glob_raw())
    acc = gc.derive(mint, me, WA)
    st = ga.gp.state_for(gc.event_for(acc), glob, creator, cp.TOKEN, 67.4e9, 2.069e14)
    b = cp.Builder(kp, "11111111111111111111111111111113")
    comp = gc.bundle_ixs(b, acc, st, 10 ** 7, 1, 10 ** 6, 450_000, 200_000, tip=(ga.gp.JITO_TIPS[0], 10 ** 6),
                         complete={"creator": creator, "fee_recipient": fr, "amount": 10 ** 12, "max_cost": 10 ** 9,
                                   "init_uva": False, "buyback_recipient": bb[0]})
    assert bytes(comp[0][-1].data)[:8] == gc.PUMP_BUY_V2
    alt = gc.lookup_table(cp.SYSTEM, gc.alt_static(glob, WA, me, list(ga.gp.JITO_TIPS)))
    assert gc.compile_tx(kp, comp[0], cp.SYSTEM, [alt])[2] <= gc.TX_LIMIT


def test_race_skips_long_migrated_pool(tmp_path, monkeypatch):
    """12-17 box: a race fired on a curve migrated ~2.06M slots earlier (buy 6040 behind 9 days of trading)."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    orig = http.post

    def post(url, payload, headers=None):
        m = payload["method"]
        if m == "getAccountInfo" and payload["params"][0] == gc.derive(
                http.mints[cur], p.b.me, WA)["pool"]:
            http.calls.append(m)
            return {"result": {"value": {"data": ["", "base64"], "lamports": 1}}}
        if m == "getSignaturesForAddress":
            http.calls.append(m)
            return {"result": [{"signature": "s", "slot": sig_slot}]}
        return orig(url, payload, headers)
    http.post = post
    cur, sig_slot = http.new_curve(), 1_000            # old pool: tx 999,000 slots before the push
    p.handle({"slot": 1_000_000, "curve": cur, "raw": _curve_raw(0, 85 * 10 ** 9, complete=True)}, None)
    r = _rows(tmp_path, "garm")[-1]
    assert r["skip"].startswith("pool migrated long ago") and r["pool_age_slots"] == 999_000
    assert "simulateTransaction" not in http.calls
    cur, sig_slot = http.new_curve(), 999_999          # rival migrated 1 slot ago: still in the race
    p.handle({"slot": 1_000_000, "curve": cur, "raw": _curve_raw(0, 85 * 10 ** 9, complete=True)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x["curve"] == cur][-1]
    assert not r.get("skip") and r["pool_existed"] is True and "ms_poolcheck" in r


def test_account_is_creation_probe_bytes():
    """12-17: a dict-returning Arm.account override broke from_env_arm (parse_pump_global needs bytes)."""
    assert ga.Arm.account is ga.gp.GradProbe.account and "account" not in ga.Arm.__dict__


def test_slot_position_same_slot_gap():
    blk = {100: ["a", "comp", "x", "y", "mig", "z"], 99: ["q", "w"]}
    sigs = [{"signature": "late", "slot": 105, "err": None},          # later curve touch: ignored
            {"signature": "mig", "slot": 100, "err": None},
            {"signature": "fail", "slot": 100, "err": {"x": 1}},       # rival's failed migrate: ignored
            {"signature": "comp", "slot": 100, "err": None},
            {"signature": "w", "slot": 99, "err": None}]

    def rpc(m, params):
        return sigs if m == "getSignaturesForAddress" else {"signatures": blk[params[0]]}
    r = ga.slot_position(rpc, "curve", "mig", 100)
    assert (r["complete_sig"], r["complete_idx"], r["mig_idx"], r["idx_gap"], r["mig_block_txs"]) == \
        ("comp", 1, 4, 3, 6) and r["mig_after_complete_slots"] == 0
    sigs.pop(3)                                                     # completion one slot earlier
    r = ga.slot_position(rpc, "curve", "mig", 100)
    assert r["complete_slot"] == 99 and r["complete_idx"] == 1 and "idx_gap" not in r


def _drain(p):
    out = []
    while not p.q.empty():
        out.append(p.q.get_nowait())
    return out


def test_shred_trigger_fires_race_on_completing_buy(tmp_path, monkeypatch, capsys):
    """12-17 Jerome: fire from the shred stream when the completing curve buy shows, not from the WS push."""
    import threading
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.modes = ("race",)                                         # complete-from-shreds has its own test
    curve = ga.curve_of(mint)
    rt, rq = 10 ** 11, 84 * 10 ** 9
    p.on_curve(9, curve, _curve_raw(rt, rq))
    assert curve in p.cstate and curve in p.prep_pending
    stop = threading.Event()
    threading.Thread(target=p.prep_worker, args=(stop,), daemon=True).start()
    t_end = time.time() + 2
    while curve not in p.curves and time.time() < t_end:
        time.sleep(0.01)
    stop.set()
    assert "st" in p.curves[curve]                              # prepped ahead, before any shred buy
    _drain(p)
    # unwatched curve and a buy too small to complete: nothing fires
    p.on_shred_msg(json.dumps({"k": "cb", "curve": str(Keypair().pubkey()), "kind": "tok", "a0": rt, "a1": 10 ** 12}))
    assert p.q.empty() and p.sn["cb"] == 1 and p.sn["cb_watched"] == 0
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": rt // 2, "a1": 10 ** 12, "s": 10}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert not [r for r in _rows(tmp_path, "garm", wait=0.1)]
    # the completing buy (token amount >= remaining, max cost enough)
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": rt, "a1": 10 ** 12, "s": 10, "n": 7,
                               "ms": 150.0, "w": time.time(), "user": "U"}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    r = _rows(tmp_path, "garm")[-1]
    assert r["trigger"] == "shred" and r["mode"] == "race" and r["shred_pos"] == 7 and r["slot"] == 10
    assert set(r["sizes"]) == {"jito:crank", "jito:buy"} and "ms_prep" not in r and "pool_age_slots" not in r
    assert not any(rt_.bundles for rt_ in routes)               # dry
    # WS push showing complete later: lag row, no second race
    p.on_curve(11, curve, _curve_raw(0, rq + 3 * 10 ** 9, complete=True))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    lag = _rows(tmp_path, "garm_ws_lag")[-1]
    assert lag["shred_fired"] and lag["shred_slot"] == 10 and lag["shred_buys_seen"] == 2
    assert len([x for x in _rows(tmp_path, "garm") if x["mode"] == "race"]) == 1
    # migration seen in shreds afterwards
    p.on_shred_msg(json.dumps({"k": "mig", "mint": mint, "pool": "P", "s": 11, "n": 2, "ms": 40.0, "p": "X"}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    m = _rows(tmp_path, "garm_shred_mig")[-1]
    assert m["we_fired"] and m["slots_after_our_trigger"] == 1
    # another curve completes on WS with no shred buy seen = a miss
    c2 = http.new_curve()
    p.on_curve(12, c2, _curve_raw(0, 85 * 10 ** 9, complete=True))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    miss = [x for x in _rows(tmp_path, "garm_ws_lag") if x["curve"] == c2][-1]
    assert not miss["shred_fired"] and miss["shred_buys_seen"] == 0
    assert [x for x in _rows(tmp_path, "garm") if x["curve"] == c2][-1]["trigger"] == "ws"
    _rows(tmp_path, "garm_after")
    ga.summarize(str(tmp_path / "a.jsonl"))
    out = capsys.readouterr().out
    assert "race fired from shreds 1, from WS 1" in out and "shred fired first 1" in out and "missed 1" in out


def test_shred_sol_buy_covers():
    """buy_exact_sol_in style: spendable SOL must cover the remaining cost incl. the fee estimate."""
    c = gc.parse_curve(_curve_raw(10 ** 11, 84 * 10 ** 9))
    cost = gc.complete_cost(c, ga.CURVE_FEE_BPS)
    assert cost["with_fee"] > cost["lamports"] > 0


def test_shred_complete_fires_when_buy_leaves_little(tmp_path, monkeypatch):
    """12-17 (completing buy + migration adjacent in one block = one bundle): complete mode fires from shreds when a
    buy leaves <= GRAD_COMPLETE_MAX_SOL; it asks for the pre-buy remainder, SOL capped at the post-buy cost."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    curve = ga.curve_of(mint)
    rt, rq = 5 * 10 ** 12, 80 * 10 ** 9
    p.on_curve(9, curve, _curve_raw(rt, rq))
    c = p.cstate[curve][1]
    assert ga.decide(c, {}, p.modes, 0.5, curve) is None          # WS view: too much left for complete
    buy = rt - rt // 100                                            # leaves 1% of the tokens
    after = ga.predict_after_buy(c, "tok", buy)
    assert after["real_token"] == rt - buy and gc.complete_cost(after, ga.CURVE_FEE_BPS)["with_fee"] <= 0.5e9
    _drain(p)
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": buy, "a1": 10 ** 12, "s": 10,
                               "n": 3, "ms": 90.0, "w": time.time()}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    r = _rows(tmp_path, "garm")[-1]
    assert r["trigger"] == "shred" and r["mode"] == "complete" and r["rem_sol_after"] <= 0.5
    assert set(r["sizes"]) == {"jito:curve", "jito:crank"}
    # 12-17: predictions never overwrite the WS state (chained failed/unlanded buys drove the box's 6002s)
    assert p.cstate[curve][0] == 9 and p.cstate[curve][1]["real_token"] == rt
    small = rt // 10
    p.fired.clear()
    for _ in range(12):                                              # many small buys: never chained to the line
        p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": small, "a1": 10 ** 12, "s": 11}))
    n0 = len(_rows(tmp_path, "garm"))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert len(_rows(tmp_path, "garm", wait=0.1)) == n0
    sol = ga.predict_after_buy(c, "sol", 10 ** 9)
    assert 0 < c["real_token"] - sol["real_token"] < c["real_token"]


def test_cpi_touch_fires_race_and_ws_lag_explains_miss(tmp_path, monkeypatch, capsys):
    """12-17 box: a race fired from WS with 0 shred buys seen. A router CPI tx on a watched curve fires race
    speculatively (own key, WS race still fires); a miss row says whether the buy was top-level but unwatched."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.modes = ("race",)
    curve = ga.curve_of(mint)
    rt, rq = 10 ** 11, 84 * 10 ** 9
    p.on_curve(9, curve, _curve_raw(rt, rq))
    wf = tmp_path / "watched.txt"
    p.write_watched(str(wf))
    assert wf.read_text().split() == [curve]
    _drain(p)
    p.on_shred_msg(json.dumps({"k": "touch", "curve": curve, "s": 10, "n": 3, "ms": 90.0, "w": time.time(),
                               "p": "PAY", "progs": ["ROUTER1"]}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    r = _rows(tmp_path, "garm")[-1]
    assert r["trigger"] == "touch" and r["mode"] == "race" and r["touch_progs"] == ["ROUTER1"]
    assert (curve, "race_touch") in p.fired and (curve, "race") not in p.fired
    # a second touch does not refire
    p.on_shred_msg(json.dumps({"k": "touch", "curve": curve, "s": 10, "n": 4, "progs": ["ROUTER1"]}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert len([x for x in _rows(tmp_path, "garm") if x["trigger"] == "touch"]) == 1
    # far from completion: a touch only logs
    c3 = http.new_curve()
    p.on_curve(9, c3, _curve_raw(2 * 10 ** 13, 60 * 10 ** 9))
    p.on_shred_msg(json.dumps({"k": "touch", "curve": c3, "s": 10, "progs": ["R"]}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert (c3, "race_touch") not in p.fired and len(p.touches[c3]) == 1
    # unwatched curve: its top-level buy is kept, then it shows up complete on its first WS push = window miss
    c2 = http.new_curve()
    p.on_shred_msg(json.dumps({"k": "cb", "curve": c2, "kind": "sol", "a0": 9 * 10 ** 9, "a1": 1, "s": 20, "n": 5,
                               "ms": 30.0, "user": "BIG"}))
    p.on_curve(21, c2, _curve_raw(0, 85 * 10 ** 9, complete=True))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    miss = [x for x in _rows(tmp_path, "garm_ws_lag") if x["curve"] == c2][-1]
    assert not miss["shred_fired"] and miss["unwatched_cb"]["user"] == "BIG" and miss["first_push_slot"] == 21
    assert miss["ws_slot"] == 21
    _rows(tmp_path, "garm_after")
    ga.summarize(str(tmp_path / "a.jsonl"))
    out = capsys.readouterr().out
    assert "race fired on CPI touches 1" in out and "first WS push already complete" in out
    assert "curve unwatched 1" in out


def test_false_shred_fire_releases_key(tmp_path, monkeypatch):
    """12-17 box: a shred race fired ~70 s before the real completion (the buy never landed) blocked the real one.
    A WS push >= FALSE_FIRE_SLOTS later still showing the curve not complete releases the key."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.modes = ("race",)
    curve = ga.curve_of(mint)
    rt, rq = 10 ** 11, 84 * 10 ** 9
    p.on_curve(9, curve, _curve_raw(rt, rq))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    msg = {"k": "cb", "curve": curve, "kind": "tok", "a0": rt, "a1": 10 ** 12, "s": 10, "n": 7, "ms": 150.0}
    p.on_shred_msg(json.dumps(msg))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert (curve, "race") in p.fired
    p.on_curve(12, curve, _curve_raw(rt, rq))                  # too soon: kept
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert (curve, "race") in p.fired and not _rows(tmp_path, "garm_false_fire", wait=0.1)
    p.on_curve(10 + ga.FALSE_FIRE_SLOTS, curve, _curve_raw(rt, rq))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    ff = _rows(tmp_path, "garm_false_fire")[-1]
    assert ff["key"] == "race" and ff["shred_slot"] == 10 and (curve, "race") not in p.fired
    assert p.sn["false_fire"] == 1
    p.on_shred_msg(json.dumps(dict(msg, s=400)))               # the real completing buy fires again
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert len([r for r in _rows(tmp_path, "garm") if r.get("trigger") == "shred"]) == 2
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ga.summarize(str(tmp_path / "a.jsonl"))
    assert "false shred fires released" in buf.getvalue()


def test_complete_without_pool_buy(tmp_path, monkeypatch):
    """12-17 Jerome: the budget completes the curve; bundle = curve tx + crank tx (tip last), no pool buy."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    assert not p.complete_pool_buy
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x["mode"] == "complete"][-1]
    assert set(r["sizes"]) == {"jito:curve", "jito:crank"} and max(r["sizes"].values()) <= gc.TX_LIMIT
    assert [x["tx"] for x in r["sims"]] == ["curve", "crank", "curve+crank"] and r["pool_buy"] is False
    j = r["joint"]
    assert j["tx"] == "curve+crank" and j["size"] <= gc.TX_LIMIT and "pool_created" in j
    cc = j["curve_check"]
    assert cc["ask"] == 10 ** 11 and "error" not in cc and cc["ask_max_sol"] > 0
    rs = [x for x in _rows(tmp_path, "garm_resim") if x["mode"] == "complete"][-1]
    assert all("curve+crank" in [y["tx"] for y in t["sims"]] for t in rs["tries"] if "sims" in t)
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ga.summarize(str(tmp_path / "a.jsonl"))
    o = buf.getvalue()
    assert "COMPLETION + MIGRATION in one sim" in o and "first curve sim by trigger" in o and "fires per curve" in o
    assert "CURVE AFTER OUR BUY" in o and "FORK (local mainnet copy" in o
    assert "fork" in j and "ok" in j["fork"]
    assert r["exp_tokens"] == 10 ** 11 and abs(r["need_sol"] - r["curve_max_cost"]) < 1e-9
    assert not any(rt.sent or rt.bundles for rt in routes)


def test_open_reserves_and_big_buy_flag():
    """12-17 Jerome: dry runs price the bag behind the rival's bundled big buy; record the opening reserves."""
    pool = "POOLx"
    txs = [{"slot": 5, "transaction": {"message": {"accountKeys": [{"pubkey": "mig"}, {"pubkey": gc.PUMP}]}},
            "meta": {"logMessages": [], "preTokenBalances": [], "postTokenBalances": [
                {"owner": pool, "mint": gc.WSOL, "uiTokenAmount": {"amount": str(67 * 10 ** 9)}},
                {"owner": pool, "mint": "MINT", "uiTokenAmount": {"amount": str(2 * 10 ** 14)}}]}}]
    f = ga.pool_first_txs(txs, pool)
    assert f[0]["open_quote"] == 67 * 10 ** 9 and f[0]["open_base"] == 2 * 10 ** 14


def test_summary_prints_trigger_exceptions(tmp_path, capsys):
    """12-17 box: triggers with 0 simulated and no reason shown; exceptions must be printed."""
    f = tmp_path / "a.jsonl"
    f.write_text(json.dumps({"kind": "garm", "mode": "race", "curve": "C", "t": 1.0, "rem_sol": 0.0,
                             "error": "KeyError('pool')"}) + "\n")
    ga.summarize(str(f))
    assert "EXCEPTIONS (no sim): KeyError('pool') x1" in capsys.readouterr().out


def test_dry_complete_sims_curve_on_funded_standin(tmp_path, monkeypatch, capsys):
    """12-17: wallet 0.1 SOL, complete curve buy costs more -> the curve tx is simmed as a funded stand-in's
    (sigVerify off, unsigned, never sent); the crank tx still sims as ours."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    base_post = http.post
    sim_addrs = []

    def post(url, payload, headers=None):
        m = payload["method"]
        if m == "getMultipleAccounts" and (payload["params"][1] or {}).get("dataSlice"):
            http.calls.append(m)
            return {"result": {"value": [{"owner": cp.SYSTEM, "lamports": 50 * 10 ** 9, "space": 0,
                                          "executable": False} if a == WA else None for a in payload["params"][0]]}}
        if m == "getBalance" and payload["params"][0] == p.b.me:
            return {"result": {"value": 1_000_000}}          # 0.001 SOL wallet: short of the curve buy
        if m == "simulateTransaction":
            sim_addrs.append(payload["params"][1]["accounts"]["addresses"][0])
        return base_post(url, payload, headers)
    http.post = post
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x["mode"] == "complete"][-1]
    assert r["sim_payer"] == WA and r["sim_payer_sol"] == 50.0
    assert r["sims"][0]["tx"] == "curve" and r["sims"][0]["standin"] and not r["sims"][1].get("standin")
    assert sim_addrs[:2] == [WA, p.b.me]
    assert not any(rt.sent or rt.bundles for rt in routes) and "sendTransaction" not in http.calls
    ga.summarize(str(tmp_path / "a.jsonl"))
    assert "funded STAND-IN payer" in capsys.readouterr().out


def test_complete_fire_never_released(tmp_path, monkeypatch):
    """12-17 box: one curve fired complete ~14 times: 'not complete 10 slots later' is normal for a complete fire
    (<= GRAD_COMPLETE_MAX_SOL left), so only race / touch keys are released."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    curve = ga.curve_of(mint)
    c = gc.parse_curve(_curve_raw(10 ** 11, 84 * 10 ** 9))
    p.fired[(curve, "complete")] = 1.0
    p.shred_fired[curve] = {"t": 1.0, "shred_slot": 10, "mode": "complete", "trigger": "shred", "key": "complete"}
    p._release_false_fire({"curve": curve, "slot": 10 + ga.FALSE_FIRE_SLOTS + 5}, c)
    assert (curve, "complete") in p.fired and not p.sn.get("false_fire")


def test_ride_dry_prices_after_migration_bundle(tmp_path, monkeypatch, capsys):
    """12-17 Jerome ride: complete with a plain buy (curve tx only, tip inside, no crank), wait for a bot's
    migration, price the bag on the pool's opening / behind-its-bundle / next-slot states with the boost."""
    monkeypatch.setattr(ga, "RIDE_SETTLE_S", 0.0)
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.modes = ("ride",)
    p.ride_watch_s = 5.0
    curve = ga.curve_of(mint)
    pool_holder = {}

    def bals(pool, base, quote):
        return [{"owner": pool, "mint": gc.WSOL, "uiTokenAmount": {"amount": str(quote)}},
                {"owner": pool, "mint": "MINT", "uiTokenAmount": {"amount": str(base)}}]

    def tx(slot, payer, pre, post, mig=False):
        keys = [{"pubkey": payer}] + ([{"pubkey": gc.PUMP}] if mig else [])
        return {"slot": slot, "transaction": {"message": {"accountKeys": keys}},
                "meta": {"err": None, "logMessages": [], "preTokenBalances": pre, "postTokenBalances": post}}
    orig = http.post

    def post(url, payload, headers=None):
        m, prm = payload["method"], payload.get("params") or []
        pool = pool_holder.get("pool")
        if pool and m == "getSignaturesForAddress" and prm[0] == pool:
            return {"result": [{"signature": s, "slot": 50} for s in ("d3", "b2", "m1")]}
        if pool and m == "getTransaction":
            o, b, d = bals(pool, 2 * 10 ** 14, 67 * 10 ** 9), bals(pool, 17 * 10 ** 13, 79 * 10 ** 9), \
                bals(pool, 19 * 10 ** 13, 70 * 10 ** 9)
            return {"result": {"m1": tx(50, "MIGR", [], o, True), "b2": tx(50, "BIG", o, b),
                               "d3": tx(51, "DUMP", b, d)}[prm[0]]}
        if m == "getBlock":
            return {"result": {"signatures": ["x", "m1", "b2"]}}
        if pool and m == "getAccountInfo" and prm[0] == pool and prm[1].get("commitment") == "confirmed":
            raw = bytearray(300)
            raw[245:261] = (18 * 10 ** 9).to_bytes(16, "little", signed=True)
            return {"result": {"value": {"data": [base64.b64encode(bytes(raw)).decode(), "base64"]}}}
        return orig(url, payload, headers)
    http.post = post
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x["mode"] == "ride"][-1]
    assert set(r["sizes"]) == {"fanout:curve"}          # no crank tx
    assert not any(rt.sent or rt.bundles for rt in routes)
    p.migs[curve] = {"t": time.time(), "slot": 50, "by": "shred"}
    pool_holder["pool"] = r["pool"]
    rd = _rows(tmp_path, "garm_ride", wait=5.0)[-1]
    assert rd["migrated"] and rd["mig_seen"]["by"] == "shred" and rd["mig_slot"] == 50
    assert rd["big_buy_sol"] == 12.0 and [b["sol_in"] for b in rd["bundle_txs"]] == [12.0]
    assert rd["virtual_quote_sol"] == 18.0
    assert rd["quote_open_sol"] == 67.0 and rd["quote_bundle_sol"] == 79.0
    assert rd["tokens"] == 123_456 and rd["bag_src"] == "sim" and rd["net_bundle_pct"] is not None
    v = lambda q: cp.amount_out(123_456, 17 * 10 ** 13, q, 100)   # noqa: E731 bundle state beats open (boost in)
    assert v(97 * 10 ** 9) > v(79 * 10 ** 9)
    ga.summarize(str(tmp_path / "a.jsonl"))
    o = capsys.readouterr().out
    assert "MECHANICS CHECKS" in o and "shred slot == on-chain migration slot 1 of 1" in o
    assert "== ride (DRY" in o and "migration came within" in o and "right behind the migration's bundle" in o


def _ride_armed(tmp_path, monkeypatch, sell_ok_after=1):
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch, fire=True, confirm="1")
    p.nonce_bh = None
    p.modes = ("ride",)
    bal = {"tok": 7_000_000}
    p._await_land = lambda variants, poll=0.05: {"route": "jito", "sig": variants[0]["sig"], "slot": 10, "err": None,
                                                 "seen": 0.0}
    p._token_balance = lambda acct: bal["tok"]
    p.latest_blockhash = lambda: str(Keypair().pubkey())
    p._close_token = lambda acct, prog: {"sig": "close"}
    calls = {"n": 0}

    def statuses(sigs):
        calls["n"] += 1
        if calls["n"] >= sell_ok_after:
            bal["tok"] = 0
            return [{"slot": 12, "err": None}] + [None] * (len(sigs) - 1)
        return [None] * len(sigs)
    p._statuses = statuses
    p._ride_after_trade = lambda info, rec: None
    p.ride_bag_wait_s = 0.5
    return p, http, routes, mint, bal


def test_ride_bag_read_lag_still_sells(tmp_path, monkeypatch):
    """12-18 H7Y2KbTN: buy landed, the first balance reads said 0 (node behind) -> must wait for the bag and sell it,
    not book 'no bag' and leave it unsold."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    reads = {"n": 0}

    def tb(acct):
        reads["n"] += 1
        return 0 if reads["n"] <= 2 else bal["tok"]
    p._token_balance = tb
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["tokens"] == 7_000_000 and t["bag_reads"] == 3, t.get("error")
    assert t["exit"] == "bot_migrated" and t["sell"]["sold_by"] == "fanout"


def test_ride_armed_sells_after_bot_migration(tmp_path, monkeypatch):
    """12-17 Jerome armed ride: curve tx alone as a Jito bundle; a bot's shred migration -> fan-out sell at once."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    jito = next(r for r in routes if r.name == "jito")
    assert not jito.bundles                                               # buy: staked + Sender only, no Jito
    assert t["ride"] and t["exit"] == "bot_migrated" and t["mig_seen"]["by"] == "shred"
    assert t["sell"]["sold_by"] == "fanout" and t["sell"]["sell_slot"] == 12
    assert jito.sent                                                      # the sell also went to Jito
    assert "sendTransaction" in http.calls                               # and to staked / Sender


def test_ride_armed_self_cranks_after_wait(tmp_path, monkeypatch):
    """No migration within GRAD_RIDE_WAIT_S -> 'we migrate and dump immediately': [crank, sell] in ONE bundle."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.ride_wait_s = 0.0
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    jito = next(r for r in routes if r.name == "jito")
    assert len(jito.bundles) == 1 and len(jito.bundles[0]) == 2          # only the crank + sell bundle uses Jito
    assert t["exit"] == "self_crank" and t["sell"]["sold_by"] == "self_crank_bundle"
    assert t["sell"]["crank_sig"]
    # the bundle's sell tx write-locks a Jito tip account as a STATIC key (Jito ignores table-loaded tips)
    from solders.transaction import VersionedTransaction
    import base64 as b64
    tx = VersionedTransaction.from_bytes(b64.b64decode(jito.bundles[0][1]))
    keys = {str(k) for k in tx.message.account_keys}
    assert keys & set(ga.gp.JITO_TIPS)


def test_ride_armed_bails_on_curve_when_not_complete(tmp_path, monkeypatch):
    """Jerome 12-17: our buy landed but the curve is still open -> sell the bag back on the curve at once (fan-out)."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.curve_seen = lambda curve: {"slot": 10, "exists": True, "complete": False, "rq": 80 * 10 ** 9, "rt": 5 * 10 ** 12}
    p.pump_g["buyback_recipients"] = [str(Keypair().pubkey()) for _ in range(8)]   # box Global has 8
    waited = []
    p._ride_wait = lambda *a, **k: waited.append(1)
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["exit"] == "curve_not_complete" and t["curve_after_buy"]["complete"] is False, t.get("error")
    assert "sell" in t, (t.get("error"), sorted(t))
    assert t["sell"]["on_curve"] and t["sell"]["sold_by"] == "curve_sell" and not waited
    assert "sendTransaction" in http.calls and "bag_left" not in t


def test_ride_lagging_node_does_not_bail(tmp_path, monkeypatch):
    """A node read older than our landing slot that shows the curve open is unknown, not a bail."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.curve_seen = lambda curve: {"slot": 9, "exists": True, "complete": False, "rt": 1}
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["curve_after_buy"]["complete"] is None and t["exit"] == "bot_migrated"


def test_curve_sell_v2_ix_accounts():
    k = [str(Keypair().pubkey()) for _ in range(5)]
    ix = gc.curve_sell_v2_ix(k[0], k[1], k[2], k[3], k[4], 1000, 1)
    assert len(ix.accounts) == 26 and bytes(ix.data)[:8] == bytes(gc.PUMP_SELL_V2)


def test_decide_ride():
    c = gc.parse_curve(_curve_raw(10 ** 11, 84 * 10 ** 9))
    assert ga.decide(c, {}, ("ride",), 0.5, "C") == "ride"
    assert ga.decide(c, {("C", "ride"): 1}, ("ride",), 0.5, "C") is None


def test_ride_dust_floor_and_no_bag_not_counted(tmp_path, monkeypatch):
    """12-17 live: dust completions skipped (GRAD_RIDE_MIN_SOL); a landing with no bag doesn't use a trade."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.ride_min_sol = 1000.0
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x.get("mode") == "ride"][-1]
    assert "dust" in (r.get("skip") or r.get("why") or json.dumps(r))
    assert p.trades == 0


def test_ride_measure_only_keeps_fire_off_for_ride(tmp_path, monkeypatch):
    """12-21 Jerome: GRAD_RIDE_FIRE=0 = ride triggers logged + skipped, no buy sent, no trade; tester reserve off."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.ride_fire = False
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x.get("mode") == "ride"][-1]
    assert r.get("skip") == "ride measure only (GRAD_RIDE_FIRE=0)"
    assert p.trades == 0 and not any(rt.sent or rt.bundles for rt in routes)
    assert not _rows(tmp_path, "garm_trade")


def test_ride_never_fires_from_shred_buys(tmp_path, monkeypatch):
    """12-17 Jerome: ride buys fire on the WS curve state only (shred fires on predicted buys gave 6002)."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.modes = ("ride",)
    p.ride_shred = False          # 12-20: GRAD_RIDE_SHRED=0 keeps the old WS-only behaviour
    curve = ga.curve_of(mint)
    rt, rq = 5 * 10 ** 12, 80 * 10 ** 9
    p.on_curve(9, curve, _curve_raw(rt, rq))
    _drain(p)
    n0 = len(_rows(tmp_path, "garm", wait=0.1))
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": rt - rt // 100, "a1": 10 ** 12,
                               "s": 10, "n": 3, "ms": 90.0, "w": time.time()}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert len(_rows(tmp_path, "garm", wait=0.1)) == n0
    assert p.sn.get("ride_shred_skip") == 1


def test_hold_after_prices_bag_into_later_reserves():
    """12-17 Jerome: what would holding past our sell have paid (our sell undone, bag priced later)."""
    pool, mint, me, W = "POOL", "MINT", "ME", ga.gc.WSOL

    def tb(owner, m, amt):
        return {"owner": owner, "mint": m, "uiTokenAmount": {"amount": str(amt)}}
    b0, q0, tok = 200_000_000_000, 80_000_000_000, 2_000_000_000
    paid = ga.cp.amount_out(tok, b0, q0, 25)
    sell = {"slot": 100, "blockTime": 1000, "transaction": {"message": {"accountKeys": [me, pool]}},
            "meta": {"err": None, "fee": 5000, "preBalances": [1_000_000_000, 0], "postBalances":
                     [1_000_000_000 + paid - 5000, 0],
            "preTokenBalances": [tb(pool, mint, b0), tb(pool, W, q0), tb(me, mint, tok)],
            "postTokenBalances": [tb(pool, mint, b0 + tok), tb(pool, W, q0 - paid), tb(me, mint, 0)]}}
    later = {"slot": 125, "blockTime": 1010, "meta": {"err": None, "preTokenBalances": [],
             "postTokenBalances": [tb(pool, mint, b0 + tok - 18_000_000_000), tb(pool, W, q0 - paid + 8_000_000_000)]}}
    txs = [later, sell]          # newest first

    def rpc(m, prm):
        if m == "getTransaction":
            return sell
        if m == "getTransactionsForAddress":
            o = prm[1]
            lte = o["filters"]["blockTime"]["lte"]
            if o["transactionDetails"] == "signatures":
                return {"data": [{"signature": "S", "slot": 100, "blockTime": 1000},
                                 {"signature": "L", "slot": 125, "blockTime": 1010}]}
            return {"data": [x for x in txs if x["blockTime"] <= lte]}
    h = ga.hold_after(rpc, "S", mint, me, delays=(5, 15), account=None)
    assert h["pool"] == pool and h["sold_tokens"] == tok and abs(h["sold_sol"] * 1e9 - paid) < 1000
    r5, r15 = h["hold"]
    assert abs(r5["vs_sold_pct"]) < 0.01 and r5["txs_since"] == 0      # nothing traded yet: holding = our sell
    assert r15["vs_sold_pct"] > 15 and r15["slot"] == 125 and r15["txs_since"] == 1


def test_hold_after_pages_counts_skips_reserveless_and_splits_sell():
    """12-17 coordinator: frozen counts (one page), '+5s reserves unread', 'sold vs pool paid' gap."""
    pool, mint, me, W = "POOL", "MINT", "ME", ga.gc.WSOL
    tip = ga.gp.JITO_TIPS[0]

    def tb(owner, m, amt, i=0):
        return {"owner": owner, "mint": m, "accountIndex": i, "uiTokenAmount": {"amount": str(amt)}}
    b0, q0, tok = 200_000_000_000, 80_000_000_000, 2_000_000_000
    paid = ga.cp.amount_out(tok, b0, q0, 25)
    fee_r = 1_000_000                                         # protocol/creator fee out of the pool vault
    jt = 2_000_000
    sell = {"slot": 100, "blockTime": 1000, "transaction": {"message": {"accountKeys": [me, pool, tip]}},
            "meta": {"err": None, "fee": 5000, "preBalances": [1_000_000_000, 0, 0], "postBalances":
                     [1_000_000_000 + paid - fee_r - jt - 5000, 0, jt],
            "preTokenBalances": [tb(pool, mint, b0, 3), tb(pool, W, q0, 4), tb(me, mint, tok, 5), tb("FEE", W, 0, 6)],
            "postTokenBalances": [tb(pool, mint, b0 + tok, 3), tb(pool, W, q0 - paid, 4), tb(me, mint, 0, 5),
                                  tb("FEE", W, fee_r, 6)]}}
    later = {"slot": 125, "blockTime": 1010, "meta": {"err": None, "preTokenBalances": [],
             "postTokenBalances": [tb(pool, mint, b0 + tok - 18_000_000_000), tb(pool, W, q0 - paid + 8_000_000_000)]}}
    noview = {"slot": 126, "blockTime": 1012, "meta": {"err": None, "preTokenBalances": [], "postTokenBalances": []}}
    txs = [noview, later, sell]
    sig_pages = [[{"slot": 100 + i, "blockTime": 1000 + i} for i in range(3)],
                 [{"slot": 130 + i, "blockTime": 1013 + i} for i in range(4)]]

    def rpc(m, prm):
        if m == "getTransaction":
            return sell
        o = prm[1]
        if o["transactionDetails"] == "signatures":
            k = 1 if o.get("paginationToken") else 0
            return {"data": sig_pages[k], "paginationToken": "130:0" if k == 0 else None}
        return {"data": [x for x in txs if x["blockTime"] <= o["filters"]["blockTime"]["lte"]]}
    h = ga.hold_after(rpc, "S", mint, me, delays=(15, 20), account=None)
    assert h["count_pages"] == 2 and h["count_complete"]
    r15, r20 = h["hold"]
    assert r15["slot"] == 125 and r15["vs_sold_pct"] > 15        # skipped the reserve-less tx at 1012
    assert r20["txs_since"] == 6                                  # both pages counted (slot > sell, bt <= 1020)
    assert abs(h["pool_fee_sol"] * 1e9 - fee_r) < 2 and abs(h["tips_sol"] * 1e9 - jt) < 2
    assert abs(h["unexplained_sol"]) < 1e-5
    assert abs(r15["gain_sol"] - h["bag_gross_sol"] * r15["vs_sold_pct"] / 100) < 1e-5


def test_gt_compare_minute_closes():
    h = {"sell_bt": 1000, "hold": [{"d": 60, "vs_sold_pct": 10.0}, {"d": 120, "vs_sold_pct": 20.0}]}
    closes = {960: 1.0, 1020: 1.05, 1080: 1.2}
    c60, c120 = ga.gt_compare(h, closes)
    assert c60["gt_pct"] == 5.0 and c120["gt_pct"] == 20.0


def test_tp_value():
    val, pct = ga.tp_value(1000, 10_000, 1_000_000, 0, 0, 100_000)
    assert val == ga.cp.amount_out(1000, 10_000, 1_000_000, 0) and round(pct, 1) == round(100 * (val - 1e5) / 1e5, 1)
    assert ga.tp_value(0, 1, 1, 0, 0, 1) == (None, None)


def test_ride_tp_hit_sells_early(tmp_path, monkeypatch):
    """12-18 Jerome: TP +20% during the 120 s hold after a bot's migration -> sell the moment the bag reaches it."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.ride_hold_s, p.ride_tp_pct, p.ride_tp_poll_s, p.ride_sl_pct = 120.0, 20.0, 0.0, 0.0
    p._ride_cost = lambda bal0, acct, flow0=None: 1_000_000_000
    reads = {"n": 0}

    def rd(info):
        reads["n"] += 1
        q = 10 ** 9 if reads["n"] < 3 else 10 ** 12    # bag 7M of 17M tokens: ~0.4 SOL, then ~400 SOL (cost 1 SOL)
        return {"slot": 20 + reads["n"], "base": 10 ** 7, "quote": q, "vq": 0}
    p._ride_tp_read = rd
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["exit"] == "tp" and t["tp"]["hit"] and t["tp"]["reads"] == 3 and t["tp"]["hit_slot"] == 23
    assert t["sell"]["sold_by"] == "fanout"


def test_ride_tp_not_hit_backstop(tmp_path, monkeypatch):
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.ride_hold_s, p.ride_tp_pct, p.ride_tp_poll_s, p.ride_sl_pct = 0.0001, 20.0, 0.0, 0.0
    p._ride_cost = lambda bal0, acct, flow0=None: 10 ** 15
    p._ride_tp_read = lambda info: {"slot": 30, "base": 10 ** 14, "quote": 60 * 10 ** 9, "vq": 0}
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["exit"] == "hold_backstop" and not t["tp"]["hit"] and t["tp"]["reads"] >= 1


def test_ride_sl_hit_sells_early(tmp_path, monkeypatch):
    """12-18 Jerome: no TP, 60 s hold, 20% SL -> sell the moment the bag is down 20% vs buy cost."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    assert ga.RIDE_TP_PCT == 0 and ga.RIDE_SL_PCT == 20
    p.ride_hold_s, p.ride_tp_pct, p.ride_sl_pct, p.ride_tp_poll_s = 60.0, 0.0, 20.0, 0.0
    p._ride_cost = lambda bal0, acct, flow0=None: 1_000_000_000
    reads = {"n": 0}

    def rd(info):
        reads["n"] += 1   # bag ~7M into 10M base: quote 2.6e9 -> ~+5% (no exit), then 1.5e9 -> ~-40% (SL)
        q = 26 * 10 ** 8 if reads["n"] < 4 else 15 * 10 ** 8
        return {"slot": 40 + reads["n"], "base": 10 ** 7, "quote": q, "vq": 0}
    p._ride_tp_read = rd
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["exit"] == "sl" and t["tp"]["which"] == "sl" and t["tp"]["reads"] == 4 and t["tp"]["hit_slot"] == 44
    assert t["tp"]["hit_pct"] <= -20 and t["sell"]["sold_by"] == "fanout"


def test_ride_sl_not_hit_sells_at_hold_end(tmp_path, monkeypatch):
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.ride_hold_s, p.ride_tp_pct, p.ride_sl_pct, p.ride_tp_poll_s = 0.0001, 0.0, 20.0, 0.0
    p._ride_cost = lambda bal0, acct, flow0=None: 10 ** 9
    p._ride_tp_read = lambda info: {"slot": 30, "base": 10 ** 7, "quote": 10 ** 12, "vq": 0}   # bag way up, no TP
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["exit"] == "hold_backstop" and not t["tp"]["hit"] and t["tp"]["best_pct"] > 20


def test_rts_history_starts_only_near_completion(tmp_path, monkeypatch):
    """12-19: the rts history load starts at <= GRAD_RTS_START_SOL left (credits), not at window entry."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    seen = []
    p.rts = types.SimpleNamespace(watch=lambda c, r: seen.append(round(r, 2)))
    p.rts_start_sol = 3.0
    curve = ga.curve_of(mint)
    p.on_curve(9, curve, _curve_raw(5 * 10 ** 13, 80 * 10 ** 9))      # far from completion
    assert not seen
    p.on_curve(10, curve, _curve_raw(10 ** 11, 84 * 10 ** 9))         # near completion
    assert len(seen) == 1 and seen[0] <= 3.0


def _ride_trail_run(tmp_path, monkeypatch, quotes, tmin=None):
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    if tmin is not None:
        p.trail_arm_pct = tmin
    assert ga.RIDE_TRAIL_PCT == 0
    p.ride_hold_s, p.ride_tp_pct, p.ride_sl_pct, p.ride_trail_pct, p.ride_tp_poll_s = 30.0, 0.0, 15.0, 10.0, 0.0
    p._ride_cost = lambda bal0, acct, flow0=None: 1_000_000_000
    reads = {"n": 0}

    def rd(info):
        q = quotes[min(reads["n"], len(quotes) - 1)]
        reads["n"] += 1
        return {"slot": 40 + reads["n"], "base": 10 ** 7, "quote": q, "vq": 0}
    p._ride_tp_read = rd
    clock = {"t": 0.0}
    p.clock = lambda: clock["t"]
    p.sleep = lambda s: clock.__setitem__("t", clock["t"] + 1.0)
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    return _rows(tmp_path, "garm_trade")[-1]


def test_ride_trail_sells_off_the_peak(tmp_path, monkeypatch):
    """12-19 Jerome: 10% trailing stop, armed once the bag is above cost, sells at the read that trips it."""
    t = _ride_trail_run(tmp_path, monkeypatch, [26 * 10 ** 8, 40 * 10 ** 8, 38 * 10 ** 8, 33 * 10 ** 8, 33 * 10 ** 8])
    tp = t["tp"]
    assert t["exit"] == "trail" and tp["which"] == "trail" and tp["trail_pct"] == 10.0
    assert tp["best_pct"] > 0 and (1 + tp["hit_pct"] / 100) <= (1 + tp["best_pct"] / 100) * 0.9
    assert tp["hit_pct"] > -15


def test_ride_trail_not_armed_below_cost(tmp_path, monkeypatch):
    """Peak never above cost -> no trail exit (SL 15 or hold end decide)."""
    t = _ride_trail_run(tmp_path, monkeypatch, [22 * 10 ** 8, 20 * 10 ** 8, 19 * 10 ** 8])
    assert t["tp"]["best_pct"] <= 0 and t["exit"] != "trail"



def test_ride_poll_check_rows(tmp_path, monkeypatch):
    """12-19 Jerome ('as long as it polls every 0.15 seconds'): the hold row carries read gaps, RPC ms, lag vs the
    newest shred slot and the read path; pollcheck prints them."""
    t = _ride_trail_run(tmp_path, monkeypatch, [26 * 10 ** 8, 40 * 10 ** 8, 38 * 10 ** 8, 33 * 10 ** 8])
    tp = t["tp"]
    assert tp["gap_s"]["n"] >= 2 and tp["gap_s"]["p50"] == 1.0 and tp["rpc_ms"]["n"] == tp["reads"]
    assert len(tp["path"]) == tp["reads"]
    lines = []
    ga.pollcheck_cli(str(tmp_path / "a.jsonl"), out=lines.append)
    assert lines[0].startswith("POLL CHECK: 1") and "gap p95" in lines[1]


def test_sweep_seeds_idle_curves_without_a_decide(tmp_path, monkeypatch):
    """12-19 Jerome: curves idle inside the window never get a WS push; the sweep seeds cstate / watched / rts / prep
    from getProgramAccounts, keeps a newer push, skips junk, and never queues a decide (no trade without a push)."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    seen = []
    p.rts = types.SimpleNamespace(watch=lambda c, r: seen.append(c))
    p.rts_start_sol = 3.0
    near, far, small, done, pushed, outside = (http.new_curve() for _ in range(6))
    accs = {near: _curve_raw(10 ** 11, 84 * 10 ** 9), far: _curve_raw(2 * 10 ** 13, 70 * 10 ** 9),
            small: _curve_raw(10 ** 11, 10 * 10 ** 9), done: _curve_raw(0, 85 * 10 ** 9, complete=True),
            pushed: _curve_raw(10 ** 12, 83 * 10 ** 9), outside: _curve_raw(30 * 2 ** 40, 40 * 10 ** 9)}
    p.on_curve(500, pushed, _curve_raw(10 ** 11, 84 * 10 ** 9))      # newer push than the sweep's slot 400
    while not p.q.empty():
        p.q.get_nowait()
    calls = []
    order = [k for k, v in accs.items() if v[30:32] == bytes(2) and v[48] == 0]

    def post(url, payload, headers=None):
        assert payload["method"] == "getProgramAccountsV2"
        calls.append(payload)
        cfg = payload["params"][1]
        f = cfg["filters"]
        assert f[1]["memcmp"] == {"offset": 30, "bytes": cp.b58encode(bytes([0, 0]))}
        assert f[2]["memcmp"] == {"offset": 48, "bytes": cp.b58encode(bytes([0]))}
        assert cfg["dataSlice"] == {"offset": 0, "length": 115}
        acc = lambda k: {"pubkey": k, "account": {"data": [base64.b64encode(accs[k][:115]).decode(), "base64"]}}  # noqa: E731
        page = cfg.get("paginationKey")
        # Helius pages over its index: empty pages with a key until the end
        if page is None:
            return {"result": {"context": {"slot": 400}, "value": {"accounts": [acc(order[0])], "paginationKey": "p2"}}}
        if page == "p2":
            return {"result": {"context": {"slot": 401}, "value": {"accounts": [], "paginationKey": "p3"}}}
        return {"result": {"context": {"slot": 402}, "value": {"accounts": [acc(k) for k in order[1:]],
                                                               "paginationKey": None}}}
    p.min_curve_sol = 60.0
    r = p.sweep_once(24, post=post, url="x")
    assert len(calls) == 3 and r["in_window"] == 4 and r["errors"] == 0 and r["reached_end"]
    assert r["scanned"] == 5 and outside not in p.cstate                # read, but byte29 30 >= 24
    assert r["new"] == 2 and r["refresh"] == 1 and r["small"] == 1
    assert p.sweep_since == 100 and "changedSinceSlot" not in calls[0]["params"][1]
    calls.clear()
    p.sweep_once(24, post=post, url="x")
    assert calls[0]["params"][1]["changedSinceSlot"] == 100           # later sweeps: changed since last full scan
    assert near in p.cstate and far in p.cstate and small not in p.cstate and done not in p.cstate
    assert p.cstate[pushed][0] == 500 and p.cstate[pushed][1]["real_token"] == 10 ** 11   # push kept
    assert near in seen and pushed in seen and far not in seen      # rts only within GRAD_SWEEP_RTS_SOL
    assert near in p.prep_pending and far not in p.prep_pending
    assert p.q.empty()                                              # no decide from a sweep
    p.write_watched(str(tmp_path / "w.txt"))
    assert set(open(tmp_path / "w.txt").read().split()) == {near, far, pushed}


def test_ride_sl_delay_skips_early_dump():
    """12-19 Jerome: SL armed only GRAD_RIDE_SL_DELAY_S into the hold (gradfilter sldelay D 2 s)."""
    import types
    from tradingbot import grad_arm as ga

    clock = [0.0]
    # pct by read: -25% at t 0 (early dump), then +5%, then hold ends
    quotes = iter([75, 105, 105, 105, 105, 105, 105, 105])

    class F:
        ride_tp_pct, ride_sl_pct, ride_trail_pct, ride_tp_poll_s, ride_sl_delay_s = 0.0, 15.0, 0.0, 1.0, 2.0
        def clock(self):
            return clock[0]
        def sleep(self, s):
            clock[0] += s
        def _ride_tp_read(self, info):
            return {"slot": 1, "base": 1, "quote": next(quotes), "vq": 0}
    orig = ga.tp_value
    ga.tp_value = lambda tok, b, q, vq, fee, cost: (q, q - 100.0)
    try:
        f = F()
        f._tp_close = ga.Arm._tp_close
        out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 4.0)
        assert not out["hit"] and out["sl_delay_s"] == 2.0 and out["last_pct"] == 5.0
        clock[0] = 0.0
        quotes = iter([75, 105])
        f.ride_sl_delay_s = 0.0
        F._ride_tp_read = lambda self, info: {"slot": 1, "base": 1, "quote": next(quotes), "vq": 0}
        out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 4.0)
        assert out["hit"] and out["which"] == "sl"
    finally:
        ga.tp_value = orig


def test_ride_ask_headroom():
    """12-20 Jerome: ask H% more tokens than left, max_sol_cost priced on that bigger ask; H 0 = old ask."""
    c = gc.parse_curve(_curve_raw(5 * 10 ** 12, 80 * 10 ** 9))
    amt0, cost0, hr0 = ga.ride_ask(c, 0, 500)
    assert amt0 == c["real_token"] == hr0
    assert cost0 == gc.complete_cost(c, ga.CURVE_FEE_BPS)["with_fee"] * 10_500 // 10_000
    amt, cost, hr = ga.ride_ask(c, 10, 500)
    assert hr == c["real_token"] * 11 // 10 and amt == hr and cost > cost0
    # shred fire: asks the PRE-buy remainder when that is larger than the headroom ask
    amt2, cost2, _ = ga.ride_ask(dict(c, req_token=10 ** 14), 10, 500)
    assert amt2 == 10 ** 14 and cost2 == cost


def test_ride_fires_from_shred_buys_with_headroom(tmp_path, monkeypatch):
    """12-20 Jerome ('firing earlier should be enough'): GRAD_RIDE_SHRED fires the ride buy on a shred buy that
    leaves <= cap; ask = pre-buy remainder, SOL cap = headroom ask on the predicted post-buy curve."""
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.modes = ("ride",)
    p.ride_shred, p.ride_headroom_pct, p.ride_min_sol = True, 10.0, 0.0
    curve = ga.curve_of(mint)
    rt, rq = 5 * 10 ** 12, 80 * 10 ** 9
    p.on_curve(9, curve, _curve_raw(rt, rq))
    _drain(p)
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": rt - rt // 100, "a1": 10 ** 12,
                               "s": 10, "n": 3, "ms": 90.0, "w": time.time()}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    rows = [x for x in _rows(tmp_path, "garm") if x.get("mode") == "ride" and x.get("trigger") == "shred"]
    assert rows, _rows(tmp_path, "garm")
    r = rows[-1]
    assert r["ask_tokens"] == rt and r["headroom_pct"] == 10.0
    c_new = ga.predict_after_buy(gc.parse_curve(_curve_raw(rt, rq)), "tok", rt - rt // 100)
    _, cost, hr = ga.ride_ask(c_new, 10, p.complete_slip_bps)
    assert r["headroom_tokens"] == hr and abs(r["curve_max_cost"] - cost / 1e9) < 1e-9
    assert not p.sn.get("ride_shred_skip")


def test_check_transfer_books_topup_outside_pnl(tmp_path, monkeypatch):
    # 12-20 25WKKkk7: a ~3 SOL top-up between trades was booked as the next no-bag trade's +2.9985 SOL net
    p, http, routes, mint = _arm(tmp_path, monkeypatch, fire=True, confirm="1")
    bal = {"v": 100_000_000 + 3_000_000_000}
    p.balance = lambda: bal["v"]
    assert p.check_transfer() == 3_000_000_000
    assert p._last_bal == bal["v"] and p.start_bal == bal["v"]       # loss cap base moved with the deposit
    (row,) = _rows(tmp_path, "garm_transfer")
    assert abs(row["delta_sol"] - 3.0) < 1e-9
    bal["v"] -= 1_000_000                                             # small change (late fee): no transfer
    assert p.check_transfer() == 0 and p._last_bal == bal["v"] and p.start_bal == bal["v"] + 1_000_000
    p.busy.acquire()                                                  # trade open: never read / never blocks
    bal["v"] += 5_000_000_000
    assert p.check_transfer() == 0 and p._last_bal != bal["v"]
    p.busy.release()
    p.fire = False                                                    # dry run: nothing
    assert p.check_transfer() == 0


def test_shred_cap_ask_covers_both_outcomes():
    # 12-20: 5 of 5 shred ride fires 6002 (shred buy never landed, 4.9-5.9 SOL left vs cap 4.0)
    pre = ga.gc.parse_curve(_curve_raw(18 * 10 ** 12, 64 * 10 ** 9))
    rem_pre = gc.complete_cost(pre, ga.CURVE_FEE_BPS)["with_fee"] / 1e9
    assert rem_pre > 4.0
    post = ga.predict_after_buy(pre, "sol", int(2.5e9))
    assert gc.complete_cost(post, ga.CURVE_FEE_BPS)["with_fee"] / 1e9 <= 4.0
    amt, mx = ga.shred_cap_ask(pre, post, 4.0, 10.0, 500)
    assert amt >= post["real_token"]                       # rival landed: the ask covers what is left
    assert amt < pre["real_token"]                         # rival didn't: buys the cap's worth, curve stays open
    vt, vq = pre["virtual_token"], pre["virtual_quote"]
    tok = min(amt, pre["real_token"])
    cost_pre = (vq * tok // (vt - tok) + 1) * (10_000 + ga.CURVE_FEE_BPS) // 10_000
    assert cost_pre <= mx <= 4.0e9 * 1.06                  # affordable on the pre-buy state, about the cap
    assert gc.complete_cost(post, ga.CURVE_FEE_BPS)["with_fee"] <= mx


def test_ride_rts_loading_skip_retries_next_push(tmp_path, monkeypatch):
    """12-20 Akame: a ride skip because history is still loading releases the key; the next WS push re-gates and
    fires once history is ready (one skip row while waiting). A top10 over the cut stays final."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.ride_hold_s, p.ride_tp_pct, p.ride_sl_pct, p.ride_trail_pct, p.ride_tp_poll_s = 0.0, 0.0, 0.0, 0.0, 0.0
    p._ride_cost = lambda bal0, acct, flow0=None: 1_000_000_000
    st = {"v": {"rts": None, "top10": None, "rts_state": "hist", "rts_chunks": "0/6"}}
    p.rts = types.SimpleNamespace(watch=lambda c, r: None, value=lambda c: dict(st["v"]))
    p.ride_max_top10, p.ride_max_rts = 0.5, 0.30
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    raw = _curve_raw(10 ** 11, 84 * 10 ** 9)
    p.handle({"slot": 9, "curve": curve, "raw": raw}, None)
    p.handle({"slot": 10, "curve": curve, "raw": raw}, None)
    skips = [r for r in _rows(tmp_path, "garm") if r.get("skip") or r.get("reason")]
    assert len(skips) == 1 and skips[0].get("rts_retry") is True
    assert not _rows(tmp_path, "garm_trade")
    st["v"] = {"rts": 0.2, "top10": 0.3, "rts_state": "ready", "rts_chunks": "6/6"}
    p.handle({"slot": 11, "curve": curve, "raw": raw}, None)
    _rows(tmp_path, "garm_trade", wait=5.0)
    rows = _rows(tmp_path)
    fired = [r for r in rows if r.get("rts_wait_pushes")]
    assert fired and fired[-1]["rts_wait_pushes"] == 2
    assert p.sn["ride_rts_wait"] == 2
    assert "tail" in ga.Arm.RTS_RETRY_STATES      # 12-26: ready but tail not caught up = loading, retried


def test_ride_top10_over_cut_stays_final(tmp_path, monkeypatch):
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.rts = types.SimpleNamespace(watch=lambda c, r: None,
                                  value=lambda c: {"rts": 0.2, "top10": 0.7, "rts_state": "ready"})
    p.ride_max_top10, p.ride_max_rts = 0.5, 0.30
    curve = ga.curve_of(mint)
    raw = _curve_raw(10 ** 11, 84 * 10 ** 9)
    p.handle({"slot": 9, "curve": curve, "raw": raw}, None)
    p.handle({"slot": 10, "curve": curve, "raw": raw}, None)
    assert (curve, "ride") in p.fired
    assert len([r for r in _rows(tmp_path, "garm") if "top10" in str(r.get("skip") or r.get("reason") or "")]) == 1


def test_ride_top1_cut(tmp_path, monkeypatch):
    """12-23 Jerome: buy only when top1 <= GRAD_RIDE_MAX_TOP1. Over the cut = final skip with its own reason;
    exactly at the cut still passes the gate; off (0) never skips on top1."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    st = {"v": {"rts": 0.2, "top10": 0.45, "top1": 0.49, "rts_state": "ready"}}
    p.rts = types.SimpleNamespace(watch=lambda c, r: None, value=lambda c: dict(st["v"]))
    p.ride_max_top10, p.ride_max_rts, p.ride_max_top1 = 0.5, 0.35, 0.30
    curve = ga.curve_of(mint)
    rec = {}
    assert p.rts_gate(curve, rec) == "top1 0.490 > GRAD_RIDE_MAX_TOP1 0.300" and rec["top1_cut"] == 0.30
    st["v"]["top1"] = 0.30
    assert p.rts_gate(curve, {}) is None
    st["v"]["top1"] = None
    st["v"]["rts_state"] = "hist"
    assert p.rts_gate(curve, {}).startswith("top1 unknown")      # loading -> same retry path as top10 unknown
    p.ride_max_top1 = 0.0
    st["v"].update(top1=0.9, rts_state="ready")
    assert p.rts_gate(curve, {}) is None
    p.ride_max_top1 = 0.30
    raw = _curve_raw(10 ** 11, 84 * 10 ** 9)
    p.handle({"slot": 9, "curve": curve, "raw": raw}, None)
    p.handle({"slot": 10, "curve": curve, "raw": raw}, None)
    assert (curve, "ride") in p.fired
    assert len([r for r in _rows(tmp_path, "garm") if "GRAD_RIDE_MAX_TOP1" in str(r.get("skip") or r.get("reason") or "")]) == 1
    assert not _rows(tmp_path, "garm_trade")


def _ride_shred_ws_setup(tmp_path, monkeypatch, rem_sol_target):
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.modes = ("ride",)
    p.ride_shred, p.ride_shred_ws, p.ride_headroom_pct, p.ride_min_sol = False, True, 10.0, 0.0
    p.complete_max_sol, p.ride_shred_over_sol = 4.0, 0.5
    curve = ga.curve_of(mint)
    rq = 80 * 10 ** 9
    rt = 10 ** 12
    while gc.complete_cost(gc.parse_curve(_curve_raw(rt, rq)), ga.CURVE_FEE_BPS)["with_fee"] / 1e9 < rem_sol_target:
        rt += 10 ** 11
    return p, curve, rt, rq


def test_ride_shred_ws_asks_whole_ws_remainder(tmp_path, monkeypatch):
    """12-20 diag1 (38nrHYJx reacts inside the slot to the buy that takes the curve under the cap): a shred buy that
    takes the curve under the cap fires the ride buy for the whole LAST WS remainder (+headroom) priced on that
    state, so it completes whether or not the shred buy landed first."""
    p, curve, rt, rq = _ride_shred_ws_setup(tmp_path, monkeypatch, 4.2)
    p.on_curve(9, curve, _curve_raw(rt, rq))
    _drain(p)
    pre = gc.parse_curve(_curve_raw(rt, rq))
    assert gc.complete_cost(pre, ga.CURVE_FEE_BPS)["with_fee"] / 1e9 > 4.0
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "sol", "a0": int(0.35e9), "s": 10, "n": 3,
                               "ms": 90.0, "w": time.time()}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    rows = [x for x in _rows(tmp_path, "garm") if x.get("mode") == "ride" and x.get("trigger") == "shred"]
    assert rows, _rows(tmp_path, "garm")
    r = rows[-1]
    amt, mx, hr = ga.ride_ask(pre, 10.0, p.complete_slip_bps)
    assert r.get("shred_ws_ask") is True and r["ask_tokens"] == amt and amt > rt
    assert abs(r["curve_max_cost"] - mx / 1e9) < 1e-9
    assert mx / 1e9 > gc.complete_cost(pre, ga.CURVE_FEE_BPS)["with_fee"] / 1e9    # affords the whole WS remainder
    assert not p.sn.get("ride_shred_skip")


def test_ride_shred_ws_skips_ws_remainder_over_guard(tmp_path, monkeypatch):
    # the 5 old shred 6002s: WS state still had 4.9-5.9 SOL left -> no fire (WS push still fires later)
    p, curve, rt, rq = _ride_shred_ws_setup(tmp_path, monkeypatch, 5.2)
    p.on_curve(9, curve, _curve_raw(rt, rq))
    _drain(p)
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "sol", "a0": int(1.6e9), "s": 10, "n": 3,
                               "ms": 90.0, "w": time.time()}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    rows = [x for x in _rows(tmp_path, "garm") if x.get("mode") == "ride" and x.get("trigger") == "shred"]
    assert not rows and p.sn.get("ride_shred_ws_over") == 1
    assert (curve, "ride") not in p.fired


def test_ride_shred_chain_same_slot_only(tmp_path, monkeypatch):
    """12-21 post mortem (4RJF: three small buys in one slot took the curve under the cap, none alone): ride shred
    buys in the SAME slot (newer than the WS state) chain; buys in other slots are each predicted on the WS state."""
    p, curve, rt, rq = _ride_shred_ws_setup(tmp_path, monkeypatch, 4.6)
    p.ride_shred, p.ride_shred_ws = True, False
    p.on_curve(9, curve, _curve_raw(rt, rq))
    _drain(p)
    small = int(0.25e9)

    def send(slot):
        p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "sol", "a0": small, "s": slot, "n": 3,
                                   "ms": 90.0, "w": time.time()}))
        for t_q, ev in _drain(p):
            p.handle(ev, t_q)

    def fires():
        return [x for x in _rows(tmp_path, "garm", wait=0.05) if x.get("mode") == "ride" and x.get("trigger") == "shred"]

    for s in (10, 11, 12, 13):                    # one small buy per slot: never under the cap
        send(s)
    assert not fires()
    seen = _rows(tmp_path, "garm_shred_seen", wait=0.05)
    assert len(seen) == 4 and all(r["out"] == "no mode" and not r["chained"] for r in seen)
    for _ in range(4):                            # four in slot 14: chained to the line -> one fire
        send(14)
    assert len(fires()) == 1
    seen = _rows(tmp_path, "garm_shred_seen", wait=0.05)
    assert any(r["chained"] and r["out"] == "ride" for r in seen)
    p.ride_shred_chain = False                    # off = old behaviour (state per buy)
    assert ga.decide(p.cstate[curve][1], {}, p.modes, 4.0, curve) is None


def _crew_setup(tmp_path, monkeypatch, **kw):
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch, **kw)
    p.modes = ("ride",)
    p.crew_on, p.crew_paper = True, False
    p.crew_max_rts = p.crew_max_top10 = 0.0      # gates tested apart (no rts tracker in the fake)
    p._ride_tp_read = lambda info_, *a: {"slot": 51, "base": 10 ** 15, "quote": int(80e9), "vq": int(6.005e9)}
    curve = ga.curve_of(mint)
    raw = _curve_raw(4 * 10 ** 13, 70 * 10 ** 9)
    p.on_curve(9, curve, raw)
    info = p._prep(curve, raw)
    _drain(p)
    return p, http, routes, mint, curve, info


def _crew_bundle(p, curve, mint, pool, slot=50, users=("81miJpcpAAA", "AoYJAEAr", "DnbG8GxY", "E1xCvr5j"),
                 complete=True):
    # complete: the last forwarded buy takes the whole remainder (the real migration slot: completing buy + migrate;
    # 01-01 wait rule: a watched curve with no completing buy seen waits)
    for i, u in enumerate(users):
        last = complete and i == len(users) - 1
        p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": 10 ** 15 if last else 10 ** 12,
                                   "a1": int(15e9) if last else int((3.0 + i) * 1e9), "s": slot, "n": 19 + i,
                                   "user": u}))
    for t_q, ev in _drain(p):                   # watched curve buys: the crew wait rule sees the completing buy
        p.handle(ev, t_q)
    p.on_shred_msg(json.dumps({"k": "mig", "mint": mint, "pool": pool, "s": slot, "n": 23, "ms": 40.0,
                               "p": users[-1]}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)


def test_crew_match_rules(tmp_path, monkeypatch):
    """12-21 Jerome crew tester: crew wallet prefix OR >= 3 big buyers in the migration slot (either by default)."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    p.crew_rule = "either"
    p._crew_note_buy(7, {"curve": curve, "user": "zzzzzzzz1", "kind": "sol", "a0": int(5e9)})
    p._crew_note_buy(7, {"curve": curve, "user": "81miJpcpX", "kind": "tok", "a1": int(0.5e9)})
    f, _ = p.crew_match(curve, 7)
    assert f["match"] and f["by_wallets"] and not f["by_pattern"] and f["crew_hits"] == ["81miJpcp"]
    p.crew_rule = "pattern"
    assert not p.crew_match(curve, 7)[0]["match"]
    for u in ("a1", "a2"):
        p._crew_note_buy(7, {"curve": curve, "user": u, "kind": "sol", "a0": int(3e9)})
    f, _ = p.crew_match(curve, 7)
    assert f["match"] and f["big_buyers"] == 3
    assert not p.crew_match(curve, 8)[0]["match"] and not p.crew_match("other", 7)[0]["match"]
    p.crew_rule = "bundled"                       # default (12-21): any curve buy / touch in the migration slot
    assert p.crew_match(curve, 7)[0]["match"] and not p.crew_match(curve, 8)[0]["match"]
    p._crew_note_buy(8, {"k": "touch", "curve": curve, "p": "rtr"})
    assert p.crew_match(curve, 8)[0]["match"]
    for s_ in range(100, 120):                    # old slots are dropped
        p._crew_note_buy(s_, {"curve": curve, "user": "u", "kind": "sol", "a0": 1})
    assert 7 not in p.slot_cb and len(p.slot_cb) <= ga.CREW_SLOTS_KEPT + 4


def test_crew_dry_logs_match_and_non_match(tmp_path, monkeypatch):
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    r = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve][-1]
    assert r["match"] and r["skip"].startswith("dry") and r["buys_in_slot"] == 4 and r["big_buyers"] == 4
    assert r["pool_match"] and r["min_out"] < r["exp_tokens"] and r["mig_payer_bought"] and r["bundled"]
    assert r["pool_in_sol"] == 1.0 and r["pool_read_lag"] == 1
    assert len(p.migs) == 1 and _rows(tmp_path, "garm_shred_mig")            # ride's migration view still kept
    # a second migration message on the same curve (bots retry) is not checked again
    p.on_shred_msg(json.dumps({"k": "mig", "mint": mint, "pool": "P", "s": 51, "n": 2, "ms": 1.0, "p": "x"}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert len([x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve]) == 1
    # an UNWATCHED curve migrating with no crew buys: logged as no pattern
    c2 = http.new_curve()
    m2 = http.mints[c2]
    p.on_shred_msg(json.dumps({"k": "mig", "mint": m2, "pool": "P2", "s": 60, "n": 1, "ms": 1.0, "p": "y"}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    r2 = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == c2][-1]
    assert not r2["match"] and r2["skip"].startswith("not bundled") and not r2["watched"]
    assert not any(rt_.bundles for rt_ in routes) and "sendTransaction" not in http.calls


def test_crew_armed_buys_and_sells_with_ride_exit(tmp_path, monkeypatch):
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire = True
    p.start_bal = p._last_bal = 10 * 10 ** 9
    bal = {"tok": 5_000_000}
    p._await_land = lambda variants, poll=0.05: {"route": "fanout", "sig": variants[0]["sig"], "slot": 52,
                                                 "err": None, "seen": 0.0}
    p._token_balance = lambda acct: bal["tok"]
    p.latest_blockhash = lambda: str(Keypair().pubkey())
    p._close_token = lambda acct, prog: {"sig": "close"}

    def statuses(sigs):
        bal["tok"] = 0
        return [{"slot": 60, "err": None}] + [None] * (len(sigs) - 1)
    p._statuses = statuses
    p.crew_hold_s = 0.0
    # 12-21 crew ledger: P&L from the tester's own txs (buy -0.502, sell +0.55, close +0.002 rent back)
    deltas = {"close": 2_039_280}
    p._crew_tx_delta = lambda sig, wait_s=None: deltas.get(sig, -502_000_000 if not deltas.get("sold") else 550_000_000)
    p._rent_of = lambda acct: 2_039_280
    p.sleep = lambda s: None
    p.balance = lambda: 1                      # a wallet read would be wrong: the ledger must not use it
    orig_ride_sell = p._ride_sell

    def ride_sell(*a, **k):
        deltas["sold"] = True
        return orig_ride_sell(*a, **k)
    p._ride_sell = ride_sell
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["crew"] and t["mode"] == "crew" and not t["ride"], t.get("error")
    assert abs(t["true_net_sol"] - (-0.502 + 0.55 + 0.00203928)) < 1e-9 and t["pnl_basis"].startswith("crew ledger")
    assert t["cost_lam"] == 502_000_000 - 2_039_280 and [x["what"] for x in t["crew_ledger"]] == ["buy", "sell", "close"]
    for _ in range(200):                       # the trade thread writes its row, then frees crew_busy
        if not p._crew_open():
            break
        time.sleep(0.005)
    assert p._last_bal == 10 * 10 ** 9 + int((-0.502 + 0.55) * 1e9) + 2_039_280 and not p._crew_open()
    assert t["land_slots_after_mig"] == 2 and t["tokens"] == 5_000_000 and t["exit"] == "hold_end"
    assert t["sell"]["sold_by"] == "fanout" and p.crew_trades == 1 and "crew_net_sol" in t
    assert "sendTransaction" in http.calls
    # own caps: max trades reached -> skip (paper off)
    p.crew_max_trades = 1
    c2 = http.new_curve()
    p.on_curve(9, c2, _curve_raw(4 * 10 ** 13, 70 * 10 ** 9))
    i2 = p._prep(c2, _curve_raw(4 * 10 ** 13, 70 * 10 ** 9))
    _drain(p)
    _crew_bundle(p, c2, http.mints[c2], i2["acc"]["pool"], slot=70)
    r = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == c2][-1]
    assert r["skip"] == "crew max trades 1 reached"


def test_crew_gates_and_pool_checks(tmp_path, monkeypatch):
    """bundled1 (12-21): rts <= 0.35 + top10 < 0.5 (unknown skips), skip >= 5 SOL into the pool, read <= +2 slots."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    vals = {"rts": 0.2, "top10": 0.3, "rts_state": "ready"}

    class R:
        def value(self, c):
            return dict(vals)
    p.rts, p.crew_max_rts, p.crew_max_top10 = R(), 0.35, 0.5
    assert p._crew_gates(curve, {}) is None
    vals["rts"] = 0.4
    assert p._crew_gates(curve, {}).startswith("rts 0.400 >")
    vals.update(rts=0.3, top10=0.55)
    assert p._crew_gates(curve, {}).startswith("top10 0.550 >=")
    vals.update(rts=None, top10=None, rts_state="untracked")
    assert p._crew_gates(curve, {}).startswith("rts unknown")
    # 12-26: ready but the tail never caught up (bundled jump): default uses the stale rts, flagged on the row
    vals.update(rts=None, rts_stale=0.2, top10=0.3, rts_state="tail", rts_fresh=False)
    rec0 = {}
    assert p._crew_gates(curve, rec0) is None and rec0["rts"] == 0.2 and rec0["rts_state"] == "ready (stale)"
    p.crew_rts_fresh = True
    assert p._crew_gates(curve, {}).startswith("rts unknown (history tail")
    p.crew_rts_fresh = False
    vals.pop("rts_stale")
    p.crew_big_sol, p.crew_max_lag = 5.0, 2
    rec = {"slot": 50}
    assert p._crew_pool_check(info, rec) is None and rec["pool_in_sol"] == 1.0
    p._ride_tp_read = lambda info_, *a: {"slot": 51, "base": 10 ** 15, "quote": int(86e9), "vq": int(5.005e9)}
    assert p._crew_pool_check(info, {"slot": 50}).startswith("big buy: 6.00 SOL")
    p._ride_tp_read = lambda info_, *a: {"slot": 54, "base": 10 ** 15, "quote": int(80e9), "vq": int(5.005e9)}
    assert p._crew_pool_check(info, {"slot": 50}).startswith("late: pool read 4 slots")
    # end to end: a gated-out bundle is logged with its reason and never sent
    vals.update(rts=0.5, top10=0.1, rts_state="ready")
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    r = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve][-1]
    assert r["match"] and r["skip"].startswith("rts 0.500 >") and "sendTransaction" not in http.calls


def test_crew_plain_hold_default():
    """Jerome 12-21 08:04: no SL, no trail, plain 300 s hold, 0.5 SOL."""
    p = ga.Arm.__new__(ga.Arm)
    ga.Arm.setup(p)
    assert p.crew_hold_s == 300.0 and p.crew_sl_pct == 0.0 and p.crew_trail_pct == 0.0 and p.crew_sol == 0.5
    assert p.crew_rule == "bundled" and p.crew_max_rts == 0.35 and p.crew_max_top10 == 0.5 and p.crew_big_sol == 5.0


def test_crew_uses_its_own_exit(tmp_path, monkeypatch):
    """Crew trades use their own exit, whatever the ride exit is set to."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    p.crew_sl_pct, p.crew_trail_pct = 15.0, 15.0
    p.ride_sl_pct, p.ride_trail_pct, p.ride_tp_pct, p.ride_tp_poll_s = 0.0, 0.0, 0.0, 0.0
    p.crew_sl_delay_s, p.crew_poll_s = 0.0, 0.0
    q = iter([10 ** 12, 4 * 10 ** 11] + [4 * 10 ** 11] * 50)
    p._ride_tp_read = lambda info_: {"slot": 30, "base": 10 ** 7, "quote": next(q), "vq": 0}
    out = p._ride_tp_watch(info, {}, 5_000_000, 10 ** 12 * 5 // 15, 120.0, ex=p.crew_exit())
    assert out["hit"] and out["which"] in ("sl", "trail") and out["sl_pct"] == 15.0 and out["trail_pct"] == 15.0


def test_crew_own_lock_reserve_and_ride_pnl(tmp_path, monkeypatch):
    """12-21 Jerome: the tester never blocks a ride fire and the ride never blocks the tester; the tester keeps the
    ride's full-cap need in the wallet; ride P&L takes the tester's booked txs out of its wallet difference."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire = True
    p.complete_max_sol, p.ride_headroom_pct, p.reserve_sol = 6.0, 10.0, 0.05
    need = p._ride_full_need()
    assert 7.0 < need < 7.2
    # wallet 7.5 SOL: tester 0.5 would leave < the ride's need -> skip, no lock taken
    p.start_bal = p._last_bal = int(7.5e9)
    rec = {}
    why = p._crew_block(rec, 0.505)
    assert why.startswith("wallet 7.5000 SOL < tester 0.5050 + ride reserve") and not p.crew_busy.locked()
    p.crew_ride_reserve = False
    assert p._crew_block({}, 0.505) is None and p.crew_busy.locked()
    p.crew_busy.release()
    p.crew_ride_reserve = True
    # wallet 9 SOL, a ride bag open (ride lock held): the tester still fires (reads the wallet itself)
    p._last_bal = int(9e9)
    assert p.busy.acquire(blocking=False)
    p.balance = lambda: int(2e9)
    assert p._crew_block({}, 0.505) is None and p.crew_busy.locked()
    p.busy.release()
    # a tester bag open: the ride's own armed check never looks at the tester lock
    assert p._armed_block({}, 1.0) is None and p.busy.locked()
    # check_transfer stays out while the tester is open
    p.balance = lambda: int(5e9)
    p.busy.release()
    assert p.check_transfer() == 0 and p._last_bal == int(9e9)
    p.crew_busy.release()
    # ride P&L: ride bal0 9.0, tester buy -0.502 booked during the ride, wallet at the end 8.398 -> ride -0.1
    p.sleep = lambda s: None
    bal0, flow0 = p._last_bal, p._crew_flow
    p._crew_begin()
    assert p._crew_open()
    p._crew_end(-502_000_000)
    assert p._last_bal == int(9e9) - 502_000_000
    p.balance = lambda: int(9e9) - 502_000_000 - 100_000_000
    r = {}
    p._settle_trade(r, bal0, flow0)
    assert abs(r["true_net_sol"] + 0.1) < 1e-9 and r["crew_flow_lam"] == -502_000_000 and not r.get("crew_unsettled")
    assert p._last_bal == int(9e9) - 602_000_000
    # buy cost read while a tester buy is booked during the ride: taken out too
    p._rent_of = lambda a: 0
    bal0, flow0 = p._last_bal, p._crew_flow
    p._crew_end(-502_000_000)             # (no begin: inflight floors at 0)
    p.balance = lambda: bal0 - 502_000_000 - 3_000_000_000
    http_acc = p.rpc
    p.rpc = lambda m, a=None: {"value": {"lamports": 2_039_280}} if m == "getAccountInfo" else http_acc(m, a)
    assert p._ride_cost(bal0, "tok", flow0) == 3_000_000_000 - 2_039_280


def test_crew_pool_read_waits_for_the_node(tmp_path, monkeypatch):
    """12-21 Jerome: shred migration arrives before the node has the pool -> retry with minContextSlot instead
    of skipping 'empty vault'."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    p.crew_big_sol, p.crew_max_lag, p.crew_read_wait_s, p.crew_read_step_s = 5.0, 2, 1.0, 0.05
    reads, seen = iter([None, 0, 0, int(80e9)]), []

    def rd(info_, min_slot=None):
        seen.append(min_slot)
        q = next(reads)
        if q is None:
            raise RuntimeError("Minimum context slot has not been reached")
        return {"slot": 51, "base": 10 ** 15, "quote": q, "vq": int(5.005e9)}
    p._ride_tp_read = rd
    t = [0.0]
    p.clock, p.sleep = (lambda: t[0]), (lambda s: t.__setitem__(0, t[0] + s))
    rec = {"slot": 50}
    assert p._crew_pool_check(info, rec) is None and rec["pool_reads"] == 4 and set(seen) == {50}
    p._ride_tp_read = lambda info_, *a: {"slot": 49, "base": 0, "quote": 0, "vq": 0}
    why = p._crew_pool_check(info, {"slot": 50})
    assert why.startswith("pool not readable (empty vault after")


def test_crew_shred_fire_guard_fails_behind_a_big_buy(tmp_path, monkeypatch):
    """12-21 Jerome: fire on the shred migration, no pool read; min_out = tokens after a GRAD_CREW_BIG_SOL buy."""
    import tradingbot.creation_probe as cp
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    st, lam = info["st"], int(0.5e9)
    g = ga.crew_big_guard(st, lam, 5.0)
    exp = cp.expected_tokens(st, lam)
    assert 0.85 * exp < g < 0.92 * exp                      # 5 SOL into ~85 SOL lifts price ~12%
    assert ga.crew_big_guard(st, lam, 4.0) > g               # a smaller buy ahead still fills
    p.crew_shred_fire, p.crew_big_sol = True, 5.0
    p._ride_tp_read = lambda *a: (_ for _ in ()).throw(AssertionError("no pool read in shred fire"))
    v, meta = p._crew_variant(info)
    assert meta["min_out"] == g and meta["big_guard"] == g


def test_ride_reverted_buy_frees_lock_at_once(tmp_path, monkeypatch):
    """12-21 Jerome: busy skips 1-2 s after each 6002 ride buy. A reverted buy (landed with an error, no bag) is
    booked at once: no close tx, no 1 s sleep, lock free when the trade thread returns."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    bal["tok"] = 0
    p._await_land = lambda variants, poll=0.05: {"route": "staked", "sig": variants[0]["sig"], "slot": 10,
                                                 "err": {"InstructionError": [3, {"Custom": 6002}]}, "seen": 0.0}
    closed, slept = [], []
    p._close_token = lambda acct, prog: closed.append(acct) or {"sig": "close"}
    real_sleep = p.sleep
    p.sleep = lambda s: slept.append(s) or real_sleep(min(s, 0.01))
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    for _ in range(200):
        if _rows(tmp_path, "garm_trade") and not p.busy.locked():
            break
        time.sleep(0.01)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["fast_release"] and t["close"] == {"skipped": "buy reverted"} and t["tokens"] == 0
    assert "true_net_sol" in t and not closed and 1.0 not in slept
    assert not p.busy.locked() and p.trades == 0


def test_crew_paper_refuses_like_the_real_order(tmp_path, monkeypatch):
    """12-22 Jerome 'go the paper fix': paper counts only what the real order would fill: min_out (big guard),
    late entry, failed / older migration -> paper_refused, no paper_pct; pool_in_sol + lag logged."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    p.crew_hold_s, p.crew_tp_pct, p.crew_sl_pct, p.crew_trail_pct = 0.0, 0.0, 0.0, 0.0
    monkeypatch.setattr(ga.gc, "oldest_sigs", lambda rpc, addr, max_pages=20: ([{"slot": 50, "err": None}], 1, True))
    lam = int(p.crew_sol * 1e9)
    # entry state at slot 51 (lag 1), 1 SOL in the pool: gives ~ tokens on 86 SOL
    p._ride_tp_read = lambda info_, *a: {"slot": 51, "base": 10 ** 15, "quote": int(80e9), "vq": int(6.005e9)}
    toks = ga.cp.amount_out(lam, int(86.005e9), 10 ** 15, info["st"]["fee_bps"])
    p._crew_paper(info, {"slot": 50, "skip": "dry", "min_out": toks + 1})
    r = _rows(tmp_path, "garm_crew_paper", wait=0.05)[-1]
    assert r["paper_refused"].startswith("min_out") and r.get("paper_pct") is None and r["pool_in_sol"] == 1.0
    p._crew_paper(info, {"slot": 50, "skip": "dry", "min_out": toks - 1})
    r = _rows(tmp_path, "garm_crew_paper", wait=0.05)[-1]
    assert not r.get("paper_refused") and r["paper_pct"] is not None and r["mig_ok"] is True
    assert r["entry_slots_after_mig"] == 1 and r["paper_v"] == 2
    p._crew_paper(info, {"slot": 47, "skip": "dry", "min_out": 1})          # read 4 slots after: late
    assert _rows(tmp_path, "garm_crew_paper", wait=0.05)[-1]["paper_refused"].startswith("late")
    monkeypatch.setattr(ga.gc, "oldest_sigs", lambda rpc, addr, max_pages=20: ([{"slot": 52, "err": None}], 1, True))
    p._crew_paper(info, {"slot": 50, "skip": "dry", "min_out": 1})
    r = _rows(tmp_path, "garm_crew_paper", wait=0.05)[-1]
    assert r["paper_refused"].startswith("failed migrate") and r.get("paper_pct") is None
    assert r["would_pct"] is not None


def test_crew_paper_stop_books_next_state_and_keeps_plain(tmp_path, monkeypatch):
    """12-23 coordinator: a paper stop books the NEXT pool state after the tripping read (fill_pct), keeps the trip
    (tp.hit_pct) and the plain-hold result of the same bag (plain_pct, read at the end of GRAD_CREW_HOLD_S)."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    p.crew_hold_s, p.crew_tp_pct, p.crew_sl_pct, p.crew_trail_pct, p.crew_sl_delay_s = 300.0, 0.0, 30.0, 0.0, 2.0
    monkeypatch.setattr(ga.gc, "oldest_sigs", lambda rpc, addr, max_pages=20: ([{"slot": 50, "err": None}], 1, True))
    t = [0.0]
    p.clock, p.sleep = (lambda: t[0]), (lambda s: t.__setitem__(0, t[0] + s))
    # quote side over time: entry 80 SOL, crash to 40 at 10 s (trip, slot 60), slot 61 = 35 SOL, end of hold 120 SOL
    def rd(info_, *a):
        el = t[0]
        if el < 10:
            return {"slot": 51 + int(el), "base": 10 ** 15, "quote": int(80e9), "vq": int(5.005e9)}
        if el < 10.3:
            return {"slot": 60, "base": 2 * 10 ** 15, "quote": int(40e9), "vq": int(5.005e9)}
        if el < 250:
            return {"slot": 61, "base": 2 * 10 ** 15, "quote": int(35e9), "vq": int(5.005e9)}
        return {"slot": 900, "base": 10 ** 15, "quote": int(120e9), "vq": int(5.005e9)}
    p._ride_tp_read = rd
    p._crew_paper(info, {"slot": 50, "skip": "dry", "min_out": 1})
    r = _rows(tmp_path, "garm_crew_paper", wait=0.05)[-1]
    assert r["exit"] == "sl" and r["tp"]["hit_slot"] == 60 and r["fill_slot"] == 61
    assert r["paper_pct"] == r["fill_pct"] < r["tp"]["hit_pct"] <= -30
    assert r["fill_rule"] == "next_state" and r["plain_slot"] == 900 and r["plain_pct"] > 0
    assert r["paper_net_sol"] < 0


# -- 12-23 fast curve sell-back + crew late / old-pool refusals ----------------------------------------------------
def test_bail_timing_pure():
    b = ga.bail_timing({"slot": 100, "seen": 10.0}, {"t_first_send": 10.012, "t_landed_seen": 10.5,
                                                    "send_slot_real": 101, "sell_slot": 102}, 10.0, True)
    assert b["ms_seen_to_send"] == 12.0 and b["ms_seen_to_sell_seen"] == 500.0
    assert b["slots_land_to_send"] == 1 and b["slots_land_to_sell"] == 2 and b["fast"]
    assert "slots_land_to_sell" not in ga.bail_timing(None, {}, 1.0, False)


def test_ride_fast_read_waits_for_landing_slot(tmp_path, monkeypatch):
    """One getMultipleAccounts at minContextSlot = our landing slot; a node not there yet errors -> retry."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    curve = ga.curve_of(mint)
    calls = []

    def rpc(m, params, *a, **k):
        calls.append(params[1].get("minContextSlot"))
        if len(calls) < 3:
            raise RuntimeError("getMultipleAccounts: Minimum context slot has not been reached")
        tok = bytearray(165)
        tok[64:72] = (7_000_000).to_bytes(8, "little")
        import base64 as b64
        return {"context": {"slot": 10}, "value": [
            {"data": [b64.b64encode(_curve_raw(10 ** 11, 84 * 10 ** 9)).decode(), "base64"]},
            {"data": [b64.b64encode(bytes(tok)).decode(), "base64"], "lamports": 2_039_280}]}
    p.rpc = rpc
    p.sleep = lambda s: None
    f = p._ride_fast_read({"curve": curve}, "TOK", 10)
    assert calls == [10, 10, 10] and f["reads"] == 3 and f["tokens"] == 7_000_000 and f["rent"] == 2_039_280
    assert f["complete"] is False and f["slot"] == 10
    p.rpc = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
    p.ride_fast_read_s = 0.0
    assert p._ride_fast_read({"curve": curve}, "TOK", 10)["timeout"]


def test_ride_fast_bail_sells_from_the_landing_read(tmp_path, monkeypatch):
    """Jerome 12-23: buy landed, curve still open -> curve sell at once from the read at our landing slot: no
    cost read, no curve re-reads, the bag read is passed into the first sell; timing logged."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.pump_g["buyback_recipients"] = [str(Keypair().pubkey()) for _ in range(8)]
    p._ride_fast_read = lambda info, tok, slot: {"slot": slot, "complete": False, "rq": 80 * 10 ** 9,
                                                 "rt": 5 * 10 ** 12, "tokens": 7_000_000, "rent": 2_039_280,
                                                 "reads": 1, "ms": 30.0, "fast": True}
    p._ride_curve_after = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no re-read before the sell"))
    cost_reads = []
    p._ride_cost = lambda *a, **k: cost_reads.append(1)
    p._crew_tx_delta = lambda sig, wait_s=None: -800_000_000
    p.shred_slot_hi = 11
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["exit"] == "curve_not_complete" and t["sell"]["sold_by"] == "curve_sell", t.get("error")
    assert t["sell"]["tries"][0]["qty"] == 7_000_000 and t["curve_after_buy"]["fast"]
    assert t["bail"]["fast"] and t["bail"]["land_slot"] == 10 and t["bail"]["send_slot"] == 11
    assert t["bail"]["sell_slot"] == 12 and t["bail"]["slots_land_to_sell"] == 2 and "ms_seen_to_send" in t["bail"]
    assert t["cost_lam"] == 800_000_000 - 2_039_280 and not cost_reads


def test_ride_fast_read_complete_rides_on(tmp_path, monkeypatch):
    """Our buy completed the curve (read at our landing slot) -> no curve sell, normal ride."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p._ride_fast_read = lambda info, tok, slot: {"slot": slot, "complete": True, "rq": 85 * 10 ** 9, "rt": 0,
                                                 "tokens": 7_000_000, "reads": 1, "fast": True}
    curve = ga.curve_of(mint)
    p.migs[curve] = {"t": 0.0, "slot": 11, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 9, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert t["exit"] == "bot_migrated" and not t["sell"]["on_curve"] and "bail" not in t, t.get("error")


def test_curve_sell_stops_when_curve_completes_meanwhile(tmp_path, monkeypatch):
    """Curve sells fail once someone completes the curve: stop resending, then ride on (bag never unmanaged)."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch, sell_ok_after=10 ** 9)
    p.pump_g["buyback_recipients"] = [str(Keypair().pubkey()) for _ in range(8)]
    slot = {"n": 0}

    def slot_now():
        slot["n"] += 1
        return slot["n"]
    p.slot_now = slot_now
    seen = {"n": 0}

    def curve_seen(c):
        seen["n"] += 1
        return {"slot": 20, "complete": seen["n"] >= 2, "rq": 85 * 10 ** 9, "rt": 0}
    p.curve_seen = curve_seen
    p.ride_sell_max_s = 5.0
    p._lanes = lambda: []
    n = {"i": 0}

    def sell_tx(info, qty, micro, jr, i, on_curve=False):
        n["i"] += 1
        return "raw%d" % n["i"], "sig%d" % n["i"]
    p._ride_sell_tx = sell_tx
    p.sleep = lambda s: None
    out = p._ride_sell({"acc": {"pool": "P"}, "curve": "C", "mint": mint}, "TOK", on_curve=True, qty0=7_000_000)
    assert out["curve_completed_during_sell"] and out["tries"][0]["qty"] == 7_000_000
    assert len(out["tries"]) <= 3 and out.get("sell_sig") is None


def test_crew_resend_stops_at_lag_and_late_fill_sold_at_once(tmp_path, monkeypatch):
    """12-23: crew buy resends stop once the shred slot passes migration + GRAD_CREW_MAX_LAG_SLOTS; a buy that
    still lands later is logged LATE FILL and sold at once (no 300 s hold)."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire, p.crew_max_lag = True, 2
    p.start_bal = p._last_bal = 10 * 10 ** 9
    bal = {"tok": 5_000_000}
    sends = []
    real_bs = p._ride_buy_send

    def bs(v, done, stop, until_slot=None):
        sends.append(until_slot)
        return real_bs(v, done, stop, until_slot=until_slot)
    p._ride_buy_send = bs
    p._await_land = lambda variants, poll=0.05: {"route": "fanout", "sig": variants[0]["sig"], "slot": 55,
                                                 "err": None, "seen": 0.0}
    p._token_balance = lambda acct: bal["tok"]
    p.latest_blockhash = lambda: str(Keypair().pubkey())
    p._close_token = lambda acct, prog: {"sig": "close"}

    def statuses(sigs):
        bal["tok"] = 0
        return [{"slot": 56, "err": None}] + [None] * (len(sigs) - 1)
    p._statuses = statuses
    p.crew_hold_s = 300.0
    slept = []
    p.sleep = lambda s: slept.append(s)
    p._crew_tx_delta = lambda sig, wait_s=None: -502_000_000
    p._rent_of = lambda acct: 2_039_280
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    for _ in range(300):
        if _rows(tmp_path, "garm_trade"):
            break
        time.sleep(0.01)
    t = _rows(tmp_path, "garm_trade")[-1]
    assert sends == [52] and t["resend_until_slot"] == 52, t.get("error")
    assert t["late_fill"] and t["exit"] == "late_fill" and 300.0 not in slept
    assert t["land_slots_after_mig"] == 5 and t["fill_pool_in_sol"] == 1.0 and "fill_vs_lag0_pct" in t


def test_crew_buy_resend_loop_honours_until_slot(tmp_path, monkeypatch):
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    sent = []

    class L:
        def send(self, raw, done=None):
            sent.append(raw)
    p._send_lanes = [L()]
    p._tpu = None
    p.shred_slot_hi = 60
    stop = threading.Event()
    p._ride_buy_send({"raw": "R"}, None, stop, until_slot=52)
    time.sleep(0.3)
    assert len(sent) == 1           # first send only: the slot is already past 52
    sent.clear()
    p.shred_slot_hi = 50
    p._ride_buy_send({"raw": "R"}, None, stop, until_slot=52)
    time.sleep(0.2)
    stop.set()
    assert len(sent) > 1


def test_crew_refuses_older_pool(tmp_path, monkeypatch):
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire, p.crew_shred_fire = True, True
    p._crew_pool_age = lambda pool, slot, out: out.update({"slot": slot - 5, "exists": True, "older": True})
    started = []
    p._trade_crew = lambda *a: started.append(1)
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    r = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve][-1]
    assert r["skip"].startswith("pool older than this migration") and not started
    # the pool-age rule itself
    out = {}
    p.rpc = lambda m, params, *a, **k: {"context": {"slot": 49}, "value": {"lamports": 1}}
    ga.Arm._crew_pool_age(p, "P", 50, out)
    assert out["older"]
    out = {}
    p.rpc = lambda m, params, *a, **k: {"context": {"slot": 50}, "value": {"lamports": 1}}
    ga.Arm._crew_pool_age(p, "P", 50, out)
    assert not out["older"]


def test_sender_url_default_is_global_with_key(monkeypatch):
    monkeypatch.delenv("GRAD_SENDER_URL", raising=False)
    monkeypatch.setenv("HELIUS_MAIN_KEY", "K1")
    assert ga.sender_url_from_env() == "https://beta.helius-rpc.com/fast?api-key=K1&swqos_only=true"
    monkeypatch.setenv("GRAD_SENDER_URL", "fra")
    assert ga.sender_url_from_env().startswith("http://fra-sender.helius-rpc.com/fast")
    monkeypatch.setenv("GRAD_SENDER_URL", "off")
    assert ga.sender_url_from_env() is None


def test_lane_logs_status_and_body_on_non_json():
    ln = ga.Lane.__new__(ga.Lane)
    ln.name, ln.poster, ln.clock, ln.sends, ln.path = "sender", None, time.time, 0, "/fast"
    ln._req = lambda m, path, body=None: (429, b"Too Many Requests")
    out = []
    ln._post("AAAA", out.append, time.time())
    assert out[0]["http"] == 429 and out[0]["body"] == "Too Many Requests" and "non-JSON" in out[0]["error"]
    ln._req = lambda m, path, body=None: (200, b'{"jsonrpc":"2.0","result":"SIG","id":1}')
    out = []
    ln._post("AAAA", out.append, time.time())
    assert out[0]["sig"] == "SIG" and out[0]["error"] is None


def test_sender_lane_resends_at_most_4_per_s():
    ln = ga.Lane("sender", "http://x.invalid/fast", 0, poster=lambda u, p: {"result": "S"})
    t = {"v": 100.0}
    ln.clock = lambda: t["v"]
    got = []
    ln.poster = lambda u, p: got.append(1) or {"result": "S"}
    ln.send("A", lambda o: None)               # first send always
    for i in range(10):
        t["v"] += 0.05
        ln.send("A")
    assert len(got) == 1 + 2 and ln.dropped == 8


# -- 12-23 per-coin block list (dashboard Block button / box command) ------------------------------------------------
def test_ride_block_skips_buy_and_unblock_refires(tmp_path, monkeypatch):
    from tradingbot import grad_blocks as gb
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.blocks = gb.Watcher(str(tmp_path), log=lambda s: None)
    curve = ga.curve_of(mint)
    gb.apply(p.blocks.path, "block", curve, alt=mint, sym="ABC", by="dashboard")
    assert p.blocks.poll()
    for slot in (9, 10):                                  # two pushes inside the cap: one skip row, no buy
        p.handle({"slot": slot, "curve": curve, "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    rows = [x for x in _rows(tmp_path, "garm") if x.get("mode") == "ride"]
    assert len(rows) == 1 and rows[0]["skip"] == "blocked by Jerome (dashboard)" and rows[0]["blocked"]["key"] == curve
    assert p.trades == 0 and not any(rt.sent or getattr(rt, "bundles", None) for rt in routes)
    assert (curve, "ride") not in p.fired                 # key released
    gb.apply(p.blocks.path, "unblock", mint)               # unblock by the other address
    assert p.blocks.poll() and not p.blocks.entries
    p.migs[curve] = {"t": 0.0, "slot": 13, "pos": 3, "payer": "B", "ms": 5, "by": "shred"}
    p.handle({"slot": 11, "curve": curve, "raw": _curve_raw(9 * 10 ** 10, 84 * 10 ** 9 + 10 ** 7)}, None)
    assert _rows(tmp_path, "garm_trade")


def test_block_checked_again_right_before_send(tmp_path, monkeypatch):
    from tradingbot import grad_blocks as gb
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.blocks = gb.Watcher(str(tmp_path), log=lambda s: None)
    real = p._block_gate
    p._block_gate = lambda *a: False                      # block lands after the early gate
    gb.apply(p.blocks.path, "block", mint, by="box command")
    p.blocks.poll()
    p.handle({"slot": 9, "curve": ga.curve_of(mint), "raw": _curve_raw(10 ** 11, 84 * 10 ** 9)}, None)
    r = [x for x in _rows(tmp_path, "garm") if x.get("mode") == "ride"][-1]
    assert r["skip"] == "blocked by Jerome (box command)" and p.trades == 0
    assert real is not None and not _rows(tmp_path, "garm_trade", wait=0.2)


def test_crew_block_skips_tester_buy(tmp_path, monkeypatch):
    from tradingbot import grad_blocks as gb
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire = True
    p.start_bal = p._last_bal = 10 * 10 ** 9
    p.blocks = gb.Watcher(str(tmp_path), log=lambda s: None)
    gb.apply(p.blocks.path, "block", mint, by="dashboard")
    p.blocks.poll()
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    r = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve][-1]
    assert r["skip"] == "blocked by Jerome (dashboard)" and p.crew_trades == 0
    assert not p.crew_busy.locked()


def test_blocks_never_touch_sells():
    import inspect
    for fn in ("_ride_sell", "_trade_ride", "sellbag"):
        f = getattr(ga.Arm, fn, None) or getattr(ga, fn, None)
        if f is not None:
            assert "_block_why" not in inspect.getsource(f) and "blocks" not in inspect.getsource(f)


def _watch_fake(quotes, bag=None, fail_after=None):
    clock = [0.0]

    class F:
        ride_tp_pct, ride_sl_pct, ride_trail_pct, ride_tp_poll_s, ride_sl_delay_s = 0.0, 25.0, 25.0, 0.15, 2.0
        ride_bag_check_s, ride_blind_s = 2.0, 5.0
        n = 0

        def clock(self):
            return clock[0]

        def sleep(self, s):
            clock[0] += s

        def _ride_tp_read(self, info):
            F.n += 1
            if fail_after is not None and F.n > fail_after:
                raise RuntimeError("429")
            return {"slot": 1, "base": 1, "quote": quotes(clock[0]), "vq": 0}

        def _bag_read(self, acct):
            return bag(clock[0]) if bag else 5
    f = F()
    f._tp_close = ga.Arm._tp_close
    return f


def test_hold_ends_when_bag_sold_outside(monkeypatch):
    """12-26: two zero bag reads in a row end the hold ('closed_outside'); a failed read (None) never counts."""
    monkeypatch.setattr(ga, "tp_value", lambda tok, b, q, vq, fee, cost: (q, q - 100.0))
    seq = {}

    def bag(t):        # 5, None (failed), 0, None, 0 -> second zero at the 5th check
        k = int(round(t / 2.0))
        return {1: 5, 2: None, 3: 0, 4: None, 5: 0}.get(k, 5)
    f = _watch_fake(lambda t: 100, bag=bag)
    out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 900.0, tok_acct="acct")
    assert out["hit"] and out["which"] == "closed_outside" and 9.0 < out["s_to_hit"] < 11.0
    assert out["bag_read_fails"] == 2
    # one zero then a real balance: no exit
    f = _watch_fake(lambda t: 100, bag=lambda t: 0 if int(round(t / 2.0)) == 2 else 5)
    out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 30.0, tok_acct="acct")
    assert not out["hit"]
    # no tok_acct (crew tester): no bag reads
    f = _watch_fake(lambda t: 100, bag=lambda t: 0)
    out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 10.0)
    assert not out["hit"]


def test_hold_blind_sell_and_path_thinning(monkeypatch):
    """12-26: pool reads failing >= GRAD_RIDE_BLIND_S -> 'blind' exit; a 900 s hold keeps a thinned full path."""
    monkeypatch.setattr(ga, "tp_value", lambda tok, b, q, vq, fee, cost: (q, q - 100.0))
    f = _watch_fake(lambda t: 100, fail_after=10)
    out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 900.0, tok_acct="acct")
    assert out["hit"] and out["which"] == "blind" and out["s_to_hit"] < 8.0
    f = _watch_fake(lambda t: 100)
    out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 900.0, tok_acct="acct")
    assert not out["hit"] and len(out["path"]) < ga.RIDE_PATH_MAX
    assert out["path"][0][0] == 0.0 and out["path"][-1][0] > 850 and out["path_stride"] >= 2
    # SL still fires with trail on (SL checked first)
    f = _watch_fake(lambda t: 100 if t < 3 else 70)
    out = ga.Arm._ride_tp_watch(f, {"st": {"fee_bps": 0}}, {}, 1, 100, 900.0, tok_acct="acct")
    assert out["hit"] and out["which"] == "sl"


def test_rate_gate_priority():
    """12-26 free plan: total capped at rps; background reads keep the reserve free for the open trade."""
    t = [0.0]
    open_ = [True]
    g = ga.RateGate(8, trade_open=lambda: open_[0], clock=lambda: t[0], sleep=lambda d: t.__setitem__(0, t[0] + d))
    for _ in range(4):                 # lo may take only down to the reserve (4 of 8 tokens)
        g.take(hi=False)
    assert g.take(hi=False) > 0        # 5th lo waits
    w = sum(g.take(hi=True) for _ in range(3))
    assert w < 0.5                     # hi gets the reserve at once
    t0 = t[0]
    for _ in range(80):
        g.take(hi=True)
    assert t[0] - t0 >= 80 / 8 - 1.5   # never faster than rps
    off = ga.RateGate(0)
    assert off.take() == 0.0


def test_bag_read_strict():
    class P:
        def __init__(self, r):
            self.r = r

        def rpc(self, m, params):
            if isinstance(self.r, Exception):
                raise self.r
            return self.r
    br = ga.Arm._bag_read
    assert br(P({"value": {"amount": "0"}}), "a") == 0
    assert br(P({"value": {"amount": "12"}}), "a") == 12
    assert br(P(RuntimeError("getTokenAccountBalance: 429 Too Many Requests")), "a") is None
    assert br(P(RuntimeError("Invalid param: could not find account")), "a") == 0
    assert br(P({}), "a") is None


def test_outside_sale_finds_sellbag_row(tmp_path, monkeypatch):
    monkeypatch.setattr(ga, "HERE", str(tmp_path))
    rows = [{"kind": "garm_sellbag", "mint": "M", "t": 50.0, "sell": {"sell_sig": "old"}},
            {"kind": "garm_sellbag", "mint": "M", "t": 150.0, "sell": {"sell_sig": "S1", "sell_slot": 9}, "sol_out": 1.2},
            {"kind": "garm_sellbag", "mint": "X", "t": 160.0, "sell": {"sell_sig": "S2"}}]
    (tmp_path / "grad-sellbag.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    class P:
        def rpc(self, m, params):
            return [{"signature": "H1", "slot": 3, "err": None}]
    out = ga.Arm._outside_sale(P(), {"mint": "M"}, "acct", 100.0)
    assert out["sell_sig"] == "S1" and out["sell_slot"] == 9 and out["found_by"] == "sellbag row"
    out = ga.Arm._outside_sale(P(), {"mint": "Z"}, "acct", 100.0)
    assert out["sell_sig"] == "H1" and out["found_by"] == "token account history"


def test_blind_default_off_and_gate_burst():
    assert ga.RIDE_BLIND_S == 0.0
    g = ga.RateGate(6, burst=2)
    assert g.cap == 2.0 and g.reserve == 1.0
    assert ga.RateGate(6).cap == 6.0


def test_rpc_minute_row():
    cp = ga.cp
    p = ga.Arm.__new__(ga.Arm)
    p.gate = ga.RateGate(6, burst=2)
    p.rts = None
    p.busy = __import__("threading").Lock()
    p._crew_open = lambda: False
    cp.Http.stats.clear()
    prev, row = p.rpc_minute(None)
    assert row is None
    cp.Http.count(200)
    cp.Http.count(200)
    cp.Http.count(429)
    p.gate.take(hi=True)
    _, row = p.rpc_minute(prev)
    assert row["requests"] == 3 and row["http"] == {"200": 2, "429": 1} and row["gate_hi"] == 1


def test_ride_holders_log_vs_live(tmp_path, monkeypatch):
    """12-26 Jerome: capped curves get a top-20-holder check. log = fields + hold_would, gate unchanged (capped =
    unknown skip); live = holder figures replace top10 / top1 / rts; loading = unknown with hold_retry."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    p.rts = types.SimpleNamespace(watch=lambda c, r: None,
                                  value=lambda c: {"rts": None, "top10": None, "top1": None, "rts_state": "capped",
                                                   "rts_chunks": "0/0"})
    st = {"v": {"hold_state": "ready", "hold_top10": 0.2, "hold_top1": 0.05, "hold_rts": 0.3}}
    p.holders = types.SimpleNamespace(value=lambda c: dict(st["v"]), want=lambda c, r: None)
    p.ride_max_top10, p.ride_max_rts, p.ride_max_top1 = 0.30, 0.35, 0.10
    curve = ga.curve_of(mint)
    p.holders_mode = "log"
    rec = {}
    assert p.rts_gate(curve, rec).startswith("top10 unknown") and rec["hold_would"] == "pass"
    p.holders_mode = "live"
    rec = {}
    assert p.rts_gate(curve, rec) is None and rec["rts_src"] == "holders" and rec["rts"] == 0.3
    st["v"]["hold_rts"] = 0.5
    assert p.rts_gate(curve, {}) == "rts 0.500 > GRAD_RIDE_MAX_RTS 0.350"
    st["v"].update(hold_rts=0.3, hold_top1=0.2)
    assert p.rts_gate(curve, {}) == "top1 0.200 > GRAD_RIDE_MAX_TOP1 0.100"
    st["v"] = {"hold_state": "loading"}
    rec = {}
    assert p.rts_gate(curve, rec).startswith("top10 unknown") and rec["hold_retry"]


def test_ride_balances_mode_replaces_top_holders(tmp_path, monkeypatch):
    """12-26 Jerome: GRAD_HOLDERS=bal = top10 / top1 from balances for every gated curve, history kept as
    top10_hist / top1_hist; stale / missing read = unknown skip with retry; capped curves untouched."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    hv = {"v": {"rts": 0.2, "top10": 0.12, "top1": 0.04, "rts_state": "ready", "rts_chunks": "3/3"}}
    p.rts = types.SimpleNamespace(watch=lambda c, r: None, value=lambda c: dict(hv["v"]))
    st = {"v": {"hold_state": "ready", "hold_top10": 0.45, "hold_top1": 0.05, "hold_age_s": 3.0, "hold_checks": 4}}
    p.holders = types.SimpleNamespace(value=lambda c: dict(st["v"]), want=lambda c, r: None)
    p.holders_mode, p.holders_max_age_s = "bal", 15.0
    p.ride_max_top10, p.ride_max_rts, p.ride_max_top1 = 0.30, 0.35, 0.10
    curve = ga.curve_of(mint)
    rec = {}
    assert p.rts_gate(curve, rec) == "top10 0.450 >= GRAD_RIDE_MAX_TOP10 0.300"
    assert rec["top10_hist"] == 0.12 and rec["top_src"] == "balances"
    st["v"].update(hold_top10=0.2)
    rec = {}
    assert p.rts_gate(curve, rec) is None and rec["top10"] == 0.2 and rec["top1_hist"] == 0.04
    st["v"]["hold_age_s"] = 40.0
    rec = {}
    assert p.rts_gate(curve, rec) == "top10 unknown (balances stale 40s)" and rec["hold_retry"]
    st["v"] = {"hold_state": "none"}
    assert p.rts_gate(curve, {}) == "top10 unknown (balances none)"
    hv["v"] = {"rts": None, "top10": None, "top1": None, "rts_state": "capped", "rts_chunks": "0/0"}
    rec = {}
    assert p.rts_gate(curve, rec).startswith("top10 unknown (history capped") and "hold_retry" not in rec


def test_rpc_retries_transient_errors_boot_and_run(tmp_path, monkeypatch):
    """12-26: Jerome's sniper died at start on one HTTP 429 (refresh_nonce). Transient errors now retry: long at
    start, short while running; other errors raise at once."""
    p, http, _r, _m = _arm(tmp_path, monkeypatch)
    real = http.post
    fails = {"n": 0}

    def post(url, payload, headers=None):
        if fails["n"] > 0:
            fails["n"] -= 1
            raise cp.HttpStatusError(429, b"Too Many Requests")
        return real(url, payload, headers) if headers else real(url, payload)
    p.http.post = post
    waits = []
    p.sleep = waits.append
    p.booting = True
    fails["n"] = 8                                  # boot: 12 tries -> survives 8 failures
    p.balance()
    assert len(waits) == 8 and waits[-1] == 30.0 and p.rpc_retries[429] == 8
    p.booting = False
    waits.clear()
    fails["n"] = 2                                  # running: 3 tries -> survives 2
    p.balance()
    assert waits == [0.25, 0.5]
    fails["n"] = 5                                  # running: gives up after 3 tries, raises
    try:
        p.balance()
        assert False
    except cp.HttpStatusError:
        pass

    def bad(url, payload, headers=None):
        raise cp.HttpStatusError(400, b"bad request")
    p.http.post = bad
    waits.clear()
    try:
        p.balance()
        assert False
    except cp.HttpStatusError:
        assert waits == []                          # not transient: no retry
    assert ga.rpc_transient(RuntimeError("getBalance: {'code': -32429, 'message': 'rate limited'}"))
    assert ga.rpc_transient(ConnectionResetError()) and not ga.rpc_transient(ValueError("x"))


def test_sweep_page_retried_and_paced(tmp_path, monkeypatch):
    """12-26: the start sweep ran unpaced (23 pages in 1.5 s), one 429 ended it. Pages now go through post_retry
    (gate lo + backoff) at GRAD_SWEEP_RPS."""
    p, http, _r, _m = _arm(tmp_path, monkeypatch)
    p.booting = False
    p.sweep_max, p.sweep_max_pages, p.sweep_rps = 100, 100, 2.0
    seq = [cp.HttpStatusError(429, b"x"),
           {"result": {"context": {"slot": 9}, "value": {"accounts": [], "paginationKey": "k"}}},
           {"error": {"code": -32429, "message": "rate limited"}},
           {"result": {"context": {"slot": 9}, "value": {"accounts": [], "paginationKey": None}}}]

    def post(url, payload, headers=None):
        r = seq.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    p.http.post = post
    waits = []
    p.sleep = waits.append
    r = p.sweep_once(24)
    assert r["calls"] == 2 and r["errors"] == 0 and r["reached_end"] and not seq
    assert 1.0 in waits                             # backoff after the 429


def test_ride_trade_error_rescues_bag(tmp_path, monkeypatch):
    """12-26: an exception inside a ride trade must not leave the bag: _rescue_bag sells on the curve while it is
    open, waits while complete without a pool, sells on the pool once it exists; never raises."""
    p, http, _r, _m = _arm(tmp_path, monkeypatch, fire=True, confirm="1")
    bal = {"t": 500, "complete": False, "pool": None, "sells": []}
    p._token_balance = lambda acct: bal["t"]
    p.curve_seen = lambda c: {"complete": bal["complete"]}
    p.account = lambda addr, c="processed": bal["pool"]

    def sell(info, tok, on_curve=False, **kw):
        bal["sells"].append(on_curve)
        if len(bal["sells"]) == 1:
            raise RuntimeError("HTTP 429")          # first sell errors -> retried
        bal["t"] = 0
        return {"ok": True}
    p._ride_sell = sell
    t = {"now": 0.0}
    p.clock = lambda: t["now"]

    def sl(s):
        t["now"] += s
    p.sleep = sl
    rec = {}
    info = {"mint": "M" * 32, "curve": "C", "acc": {"pool": "P"}}
    assert p._rescue_bag(info, rec, "T") is True
    assert bal["sells"] == [True, True] and rec["rescue"]["ok"]
    # complete, no pool for a while -> waits, then sells on the pool
    bal.update(t=500, complete=True, pool=None, sells=[None])
    n = {"reads": 0}

    def acct(addr, c="processed"):
        n["reads"] += 1
        return b"pool" if n["reads"] >= 3 else None
    p.account = acct
    rec = {}
    assert p._rescue_bag(info, rec, "T") is True and bal["sells"][-1] is False
    # never sellable -> gives up after rescue_s, no raise
    bal.update(t=500, complete=True)
    p.account = lambda addr, c="processed": None
    p.rescue_s = 10.0
    rec = {}
    assert p._rescue_bag(info, rec, "T") is False and rec["rescue"]["ok"] is False


def test_crew_gates_balances_top1_like_the_ride(tmp_path, monkeypatch):
    """12-26 Jerome 'same settings as the ride trader': GRAD_HOLDERS=bal -> crew top10 / top1 from the newest balance
    read taken BEFORE the migration (a later read can count the new pool's vault), <= GRAD_CREW_HOLD_AGE_S old;
    top1 cut GRAD_CREW_MAX_TOP1; no usable read = skip unless GRAD_CREW_HIST_FALLBACK."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    hist = {"rts": 0.2, "top10": 0.6, "top1": 0.3, "rts_state": "ready"}
    bal = {"hold_top10": 0.25, "hold_top1": 0.08, "hold_age_s": 12.0, "hold_checks": 3, "hold_holders": 20}

    class R:
        def value(self, c):
            return dict(hist)

    class H:
        def value(self, c):
            return dict(bal)
    now = {"t": 1000.0}
    p.clock = lambda: now["t"]
    p.rts, p.holders, p.holders_mode = R(), H(), "bal"
    p.crew_max_rts, p.crew_max_top10, p.crew_max_top1 = 0.35, 0.30, 0.10
    rec = {}
    assert p._crew_gates(curve, rec, 998.0) is None           # read 12 s old, migration seen 2 s ago -> before it
    assert rec["top_src"] == "balances" and rec["top10"] == 0.25 and rec["top10_hist"] == 0.6
    assert rec["top_bal_before_mig_s"] == 10.0
    bal["hold_top1"] = 0.11
    assert p._crew_gates(curve, {}, 998.0).startswith("top1 0.110 > GRAD_CREW_MAX_TOP1")
    bal.update(hold_top1=0.08, hold_top10=0.30)
    assert p._crew_gates(curve, {}, 998.0).startswith("top10 0.300 >=")
    bal["hold_top10"] = 0.25
    r = {}
    assert p._crew_gates(curve, r, 987.0) == "top10 unknown (balances: balance read after the migration)"
    p.crew_hold_age_s = 5.0
    assert "before the migration > 5" in p._crew_gates(curve, {}, 998.0)
    bal["hold_age_s"] = None
    assert "no balance read" in p._crew_gates(curve, {}, 998.0)
    p.crew_hist_fallback = True                               # history figures then: 0.6 -> top10 skip
    r = {}
    assert p._crew_gates(curve, r, 998.0).startswith("top10 0.600 >=") and r["top_src"].startswith("history")
    p.holders_mode = "log"                                    # not bal: history figures, as before
    assert p._crew_gates(curve, {}, 998.0).startswith("top10 0.600 >=")


def test_crew_trade_error_rescues_bag_and_books_it(tmp_path, monkeypatch):
    """12-26: an error inside an armed crew trade never leaves the bag: rescue sells it, the ledger books it."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire = True
    p.start_bal = p._last_bal = 10 * 10 ** 9
    bal = {"tok": 5_000_000}
    p._await_land = lambda variants, poll=0.05: {"route": "fanout", "sig": variants[0]["sig"], "slot": 52,
                                                 "err": None, "seen": 0.0}
    p._token_balance = lambda acct: bal["tok"]
    p._rent_of = lambda acct: 2_039_280
    p.sleep = lambda s: None
    p._crew_tx_delta = lambda sig, wait_s=None: {"rs": 540_000_000}.get(sig, -502_000_000)
    p.crew_sl_pct, p.crew_hold_s = 25.0, 900.0

    def boom(*a, **k):
        raise RuntimeError("HTTP 429 after retries")
    p._ride_tp_watch = boom
    p.curve_seen = lambda c: {"complete": True}
    p.account = lambda a, c=None: b"x"

    def sell(info_, tok, **k):
        bal["tok"] = 0
        return {"tries": ["rs"]}
    p._ride_sell = sell
    p._crew_landed_tries = lambda tries: list(tries)
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    t = [r for r in _rows(tmp_path, "garm_trade") if r.get("crew")][-1]
    assert "429" in t["error"] and t["rescue"]["ok"] and bal["tok"] == 0
    assert abs(t["true_net_sol"] - (-0.502 + 0.54)) < 1e-9 and not p._crew_open() and not p.crew_busy.locked()


def test_crew_dashboard_close_ends_hold(tmp_path, monkeypatch):
    """12-26: the crew hold watches the bag; two zero reads (dashboard Close / sellbag) end it, that sale is booked,
    no second sell is sent."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire = True
    p.start_bal = p._last_bal = 10 * 10 ** 9
    p._await_land = lambda variants, poll=0.05: {"route": "fanout", "sig": variants[0]["sig"], "slot": 52,
                                                 "err": None, "seen": 0.0}
    tok = {"n": 5_000_000}
    p._token_balance = lambda acct: tok["n"]
    p._rent_of = lambda acct: 2_039_280
    p.sleep = lambda s: None
    p._close_token = lambda acct, prog: {"sig": None}
    p._crew_tx_delta = lambda sig, wait_s=None: {"out": 530_000_000}.get(sig, -502_000_000)
    p.crew_sl_pct, p.crew_trail_pct, p.crew_hold_s, p.crew_poll_s, p.ride_bag_check_s = 25.0, 25.0, 900.0, 0.0, 0.0001
    reads = iter([5_000_000, 0, 0] + [0] * 50)

    def bag_read(acct):
        q = next(reads)
        if q == 0:
            tok["n"] = 0          # the outside sale emptied the wallet's bag
        return q
    p._bag_read = bag_read
    p._ride_tp_read = lambda info_, *a: {"slot": 51, "base": 10 ** 15, "quote": int(85e9), "vq": int(0.005e9)}
    p._outside_sale = lambda info_, acct, t: {"sold_by": "outside", "outside": True, "sell_sig": "out", "tries": []}
    sent = []
    p._ride_sell = lambda *a, **k: sent.append(1) or {"tries": []}
    _crew_bundle(p, curve, mint, info["acc"]["pool"])
    t = [r for r in _rows(tmp_path, "garm_trade") if r.get("crew")][-1]
    assert t["exit"] == "closed_outside" and not sent, t.get("error")
    assert [x["what"] for x in t["crew_ledger"]] == ["buy", "sell (outside)"]
    assert abs(t["true_net_sol"] - 0.028) < 1e-9


def test_rate_gate_prio_goes_before_history():
    """12-26 ~06:20: balance reads (prio) are served before plain background reads waiting at the same time."""
    import threading
    g = ga.RateGate(1000, clock=time.monotonic, sleep=time.sleep, burst=1)
    g.tokens = 0.0
    g.prio_wait = 1                       # a balance read is waiting
    got = []
    th = threading.Thread(target=lambda: got.append(g.take(hi=False)))
    th.start()
    time.sleep(0.05)
    assert not got                        # history page yields while a prio read waits
    g.take(hi=False, prio=True)
    g.prio_wait -= 1
    th.join(2)
    assert got


def test_balances_old_read_adds_bought_tokens(tmp_path, monkeypatch):
    """12-26 ~06:20: a balance read older than GRAD_HOLDERS_MAX_AGE_S (<= _FAR_S) is used with every token bought on
    the curve since its start added to top10 and top1 (upper bound)."""
    p, http, routes, mint, bal = _ride_armed(tmp_path, monkeypatch)
    hv = {"rts": 0.2, "top10": 0.12, "top1": 0.04, "rts_state": "ready", "rts_chunks": "3/3"}
    p.rts = types.SimpleNamespace(watch=lambda c, r: None, value=lambda c: dict(hv))
    st = {"hold_state": "ready", "hold_top10": 0.20, "hold_top1": 0.05, "hold_age_s": 60.0, "hold_checks": 4,
          "hold_mark": 1e6}
    p.holders = types.SimpleNamespace(value=lambda c: dict(st), want=lambda c, r: None)
    p.holders_mode, p.holders_max_age_s, p.holders_max_age_far_s = "bal", 15.0, 120.0
    p.ride_max_top10, p.ride_max_rts, p.ride_max_top1 = 0.30, 0.35, 0.10
    curve = ga.curve_of(mint)
    p.cum_buy[curve] = 1e6 + 30e6          # 30M tokens (3% of supply) bought since the read
    rec = {}
    assert p.rts_gate(curve, rec) is None
    assert rec["top_src"] == "balances+bought" and rec["top10"] == 0.23 and rec["top1"] == 0.08
    p.cum_buy[curve] = 1e6 + 60e6          # 6%: top1 0.11 > 0.10
    assert p.rts_gate(curve, {}) == "top1 0.110 > GRAD_RIDE_MAX_TOP1 0.100"
    st["hold_age_s"] = 130.0
    assert p.rts_gate(curve, {}).startswith("top10 unknown (balances stale 130s")


def test_count_buys_sums_token_drops():
    p = types.SimpleNamespace(cum_buy={}, last_tok={})
    for rt in (500e12, 490e12, 495e12, 480e12):
        ga.Arm._count_buys(p, "C", {"real_token": int(rt)})
    assert p.cum_buy["C"] == 25e6


def test_trail_armed_at_set_peak():
    """12-26 Jerome: trail arms at +40% over cost; 0 = old rule (above cost)."""
    assert not ga.trail_armed(39.9, 40.0) and ga.trail_armed(40.0, 40.0)
    assert ga.trail_armed(0.5, 0.0) and not ga.trail_armed(0.0, 0.0)


def test_ride_trail_arm_pct(tmp_path, monkeypatch):
    """Same path: arm 0 trails off the peak; an arm the peak never reaches leaves SL / hold to decide."""
    q = [26 * 10 ** 8, 40 * 10 ** 8, 38 * 10 ** 8, 33 * 10 ** 8, 33 * 10 ** 8]
    t = _ride_trail_run(tmp_path, monkeypatch, q, tmin=0.0)
    assert t["exit"] == "trail" and t["tp"]["trail_armed_peak"] is not None
    (tmp_path / "b").mkdir()
    t2 = _ride_trail_run(tmp_path / "b", monkeypatch, q, tmin=t["tp"]["best_pct"] + 1)
    assert t2["exit"] != "trail" and t2["tp"].get("trail_armed_s") is None


def test_ride_wait_ignores_migration_seen_before_our_buy(tmp_path, monkeypatch):
    """12-26 Ax5DHMF6: a failed early migrate attempt in shreds must not count as the migration of a curve we buy
    later; a later (real) shred migration replaces it."""
    assert ga.ride_mig_stale({"slot": 9, "t": 5.0}, after_slot=10)
    assert not ga.ride_mig_stale({"slot": 10, "t": 5.0}, after_slot=10)        # same slot: real, behind our buy
    assert not ga.ride_mig_stale({"slot": 11, "t": 5.0}, after_slot=10)
    assert ga.ride_mig_stale({"slot": None, "t": 4.0}, after_slot=10, after_t=5.0)
    assert not ga.ride_mig_stale({"slot": None, "t": 6.0}, after_t=5.0)
    assert not ga.ride_mig_stale(None, 10, 5.0)
    logs = []
    p, http, routes, mint = _arm_split(tmp_path, monkeypatch)
    p.log = logs.append
    curve = "C" * 44
    p.cstate[curve] = {"real_token": 1}
    p._on_shred({"k": "mig", "curve": curve, "s": 100, "n": 1, "p": "A", "ms": 3}, 1000.0)
    assert p.migs[curve]["slot"] == 100
    p._on_shred({"k": "mig", "curve": curve, "s": 90, "n": 1, "p": "A", "ms": 3}, 1001.0)   # older slot: kept 100
    assert p.migs[curve]["slot"] == 100
    p.account = lambda *a, **k: None                    # pool never appears
    p.sleep = lambda s: None
    t = {"now": 2000.0}
    p.clock = lambda: t.__setitem__("now", t["now"] + 0.25) or t["now"]
    info = {"curve": curve, "mint": mint, "acc": {"pool": "P" * 44}}
    assert p._ride_wait(info, 2000.0, 5.0, after_slot=150, after_t=1999.0) is None
    assert any("ignoring a migration seen before our buy" in x for x in logs)
    p._on_shred({"k": "mig", "curve": curve, "s": 160, "n": 2, "p": "B", "ms": 4}, 2010.0)  # the real one
    seen = p._ride_wait(info, 2000.0, 60.0, after_slot=150, after_t=1999.0)
    assert seen and seen["slot"] == 160 and seen["by"] == "shred"


def test_crew_rearms_after_3012_and_trades_the_real_migration(tmp_path, monkeypatch):
    """01-01: Jerome's 8 bundle no-bags = buys on a FAILED early migrate attempt (3012 on 'pool', pool created
    12-482 slots later). A 3012 landing frees the curve, so the next forwarded migration (the real one) is traded;
    other errors never re-arm, and the re-arm count is capped."""
    assert ga.crew_pool_missing({"InstructionError": [6, {"Custom": 3012}]})
    assert not ga.crew_pool_missing({"InstructionError": [6, {"Custom": 6040}]})
    assert not ga.crew_pool_missing({"InstructionError": [3, {"Custom": 3012}]}) and not ga.crew_pool_missing(None)
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire, p.max_loss_sol = True, 100.0
    p.start_bal = p._last_bal = 10 * 10 ** 9
    bal = {"tok": 0}
    lands = []

    def await_land(variants, poll=0.05):
        lands.append(variants[0]["sig"])
        if len(lands) == 1:      # fired on the failed attempt: pool not there
            return {"route": "fanout", "sig": variants[0]["sig"], "slot": 51, "err":
                    {"InstructionError": [6, {"Custom": 3012}]}, "seen": 0.0}
        bal["tok"] = 5_000_000
        return {"route": "fanout", "sig": variants[0]["sig"], "slot": 121, "err": None, "seen": 0.0}
    p._await_land = await_land
    p._token_balance = lambda acct: bal["tok"]
    p.latest_blockhash = lambda: str(Keypair().pubkey())
    p._close_token = lambda acct, prog: {"sig": "close"}

    def statuses(sigs):
        bal["tok"] = 0
        return [{"slot": 130, "err": None}] + [None] * (len(sigs) - 1)
    p._statuses = statuses
    p.crew_hold_s = 0.0
    p.sleep = lambda s: None
    p._crew_tx_delta = lambda sig, wait_s=None: -500_000 if sig == lands[0] else -502_000_000
    p._rent_of = lambda acct: 2_039_280

    def wait_rows(n):
        for _ in range(300):
            if len(_rows(tmp_path, "garm_trade")) >= n:
                return _rows(tmp_path, "garm_trade")
            time.sleep(0.01)
        return _rows(tmp_path, "garm_trade")
    _crew_bundle(p, curve, mint, info["acc"]["pool"], slot=50)
    t1 = wait_rows(1)[-1]
    assert t1["tokens"] == 0 and t1["rearm"] == 1 and curve not in p.crew_done and p.crew_trades == 0, t1
    _crew_bundle(p, curve, mint, info["acc"]["pool"], slot=120)          # the real migration, later
    rows = wait_rows(2)
    t2 = rows[-1]
    assert len(lands) == 2 and t2["tokens"] == 5_000_000 and t2["slot"] == 120 and t2["after_rearm"] == 1, \
        [(r.get("slot"), r.get("skip")) for r in _rows(tmp_path, "garm_crew")]
    assert curve in p.crew_done and p.crew_trades == 1
    # cap: a curve re-arms at most GRAD_CREW_REARM times; a non-3012 error never re-arms
    rec = {"curve": "X", "mint": "M"}
    p.crew_rearm = 1
    assert p._crew_rearm(rec, {"err": {"InstructionError": [6, {"Custom": 3012}]}}) and rec["rearm"] == 1
    assert not p._crew_rearm(rec, {"err": {"InstructionError": [6, {"Custom": 3012}]}}) and "limit" in rec["rearm"]
    assert not p._crew_rearm({"curve": "Y"}, {"err": {"InstructionError": [6, {"Custom": 6040}]}})
    p.crew_rearm = 0
    assert not p._crew_rearm({"curve": "Z"}, {"err": {"InstructionError": [6, {"Custom": 3012}]}})


# 01-01 crewrule cases (box replay, live bundle buys 12-26..12-27): per coin the shred-seen migrate attempts as slots
# relative to the real pool creation (* = first forward, rest forwarded as repeats r 1), whether the curve was on our WS
# watch, where the completing buy sat, and the slot the NEW rule must fire at (None = never: completion not seen).
CREWRULE_CASES = [
    # name, watched, attempts (rel, first-forward?), completion slot rel (None = not seen), buy after attempt?, fire
    ("ARbT279E", True, [(185, True)], None, False, None),
    ("4eDi7sD9", True, [(r, r in (-14, -8, -2)) for r in range(-14, 1)], 0, True, 0),
    ("FktyArJz", True, [(r, r in (-63, -57, -51, -45, -39, -33, -27, -21, -15, -9, -3)) for r in
                        [*range(-63, -56), *range(-51, 1)]], 0, False, 0),
    ("4hKBAWqB", True, [(r, r in (-27, -20, -14, -8, -2)) for r in [-27, -26, *range(-20, 1)]], 0, False, 0),
    ("AiXr5eWV", True, [(r, r in (-25, -19, -13, -7, -1)) for r in [-25, -24, -23, -22, *range(-20, 1)]], 0, True, 0),
    ("BARfMJoE", True, [(r, r in (-41, -35, -29, -23, -17, -11, -5)) for r in range(-41, 1)], 0, False, 0),
    ("68WnYsWX", True, [(r, r in (-35, -24, -18, -11, -1)) for r in
                        (-35, -24, -23, -21, -19, -18, -17, -16, -15, -14, -13, -11, -6, -1, 0)], 0, False, 0),
    ("ECAoGgrB", True, [(17, True)], None, False, None),
    ("B4pbkQGz", False, [(-1, True)], -1, False, -1),
    ("DRxutXhk", False, [(-1, True)], -1, False, -1),
]


@pytest.mark.parametrize("case", CREWRULE_CASES, ids=[c[0] for c in CREWRULE_CASES])
def test_crew_wait_rule_crewrule_cases(tmp_path, monkeypatch, case):
    """01-01 wait rule through the real path (on_shred_msg -> queue -> handle -> _crew_check): old code fired on the
    first forwarded attempt (2 of 10 caught); the rule must fire once, in the completion slot, on 8 of 10."""
    name, watched, attempts, comp, buy_after, fire = case
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    C = 1000
    if not watched:
        curve = http.new_curve()
        mint = http.mints[curve]
        info = p._prep(curve, _curve_raw(4 * 10 ** 13, 70 * 10 ** 9))
        _drain(p)
        p.cstate.pop(curve, None)
    pool = info["acc"]["pool"]
    users = ("81miJpcpAAA", "AoYJAEAr", "DnbG8GxY", "E1xCvr5j")

    def buys(slot):
        for i, u in enumerate(users):
            last = i == len(users) - 1
            p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": 10 ** 15 if last else 10 ** 12,
                                       "a1": int(15e9) if last else int(3e9), "s": slot, "n": 19 + i, "user": u}))

    def mig(slot, first):
        d = {"k": "mig", "mint": mint, "pool": pool, "s": slot, "n": 40, "ms": 40.0, "p": "6p7xenM7"}
        if not first:
            d["r"] = 1
        p.on_shred_msg(json.dumps(d))

    for rel, first in attempts:
        s_ = C + rel
        if comp is not None and rel == comp and not buy_after:
            buys(s_)
        mig(s_, first)
        if comp is not None and rel == comp and buy_after:
            buys(s_)            # the attempt's shred arrived before the completing buy's (same slot)
        for t_q, ev in _drain(p):
            p.handle(ev, t_q)
    dec = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve]
    if fire is None:
        assert dec == [] and curve not in p.crew_done and curve in p.crew_wait, dec
        w = [x for x in _rows(tmp_path, "garm_crew_wait") if x["curve"] == curve]
        assert len(w) == 1 and w[0]["ws_rem_sol"] > 10, w
        return
    assert len(dec) == 1, [(x.get("slot"), x.get("skip")) for x in dec]     # one decision per coin, never two
    r = dec[0]
    assert r["slot"] == C + fire and r["match"] and r["skip"].startswith("dry"), r
    assert curve in p.crew_done and curve not in p.crew_wait
    if watched:
        assert r["waited"]["comp_slot"] == C + comp and r["waited"]["attempts"] >= 1, r["waited"]
    else:
        assert "waited" not in r


def test_crew_wait_rule_ws_complete_and_off(tmp_path, monkeypatch):
    """A router completion (no shred buy): the WS push showing the curve complete releases the waiting coin, and the
    attempt of that slot fires. GRAD_CREW_WAIT=0 = old behaviour (first attempt decides)."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    pool = info["acc"]["pool"]
    p.on_shred_msg(json.dumps({"k": "mig", "mint": mint, "pool": pool, "s": 990, "n": 3, "ms": 5.0, "p": "X"}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert curve in p.crew_wait and not [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve]
    # slot 1000: router buy (touch, amount unknown) + the real attempt, then the WS push says complete
    p.on_shred_msg(json.dumps({"k": "touch", "curve": curve, "s": 1000, "n": 5, "p": "rtr"}))
    p.on_shred_msg(json.dumps({"k": "mig", "mint": mint, "pool": pool, "s": 1000, "n": 6, "ms": 9.0, "p": "X",
                               "r": 1}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    assert curve in p.crew_wait
    p.on_curve(1000, curve, _curve_raw(0, 85 * 10 ** 9, complete=True))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    dec = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve]
    assert len(dec) == 1 and dec[0]["slot"] == 1000 and dec[0]["waited"]["comp_how"] == "ws push complete", dec
    # off switch
    (tmp_path / "off").mkdir()
    p2, http2, _, mint2, curve2, info2 = _crew_setup(tmp_path / "off", monkeypatch)
    p2.crew_wait_on = False
    p2.on_shred_msg(json.dumps({"k": "mig", "mint": mint2, "pool": info2["acc"]["pool"], "s": 990, "n": 3,
                                "ms": 5.0, "p": "X"}))
    for t_q, ev in _drain(p2):
        p2.handle(ev, t_q)
    assert curve2 in p2.crew_done


def test_crew_max_open_slots_coin_loss_and_wallet(tmp_path, monkeypatch):
    """01-01 Jerome 'max 2 open trades': GRAD_CREW_MAX_OPEN slots, one bag per coin, the loss stop counts open bags at
    full cost, the trade cap counts slots being opened, the wallet check counts a tester buy not booked yet."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    assert p.crew_max_open == 1 and p.crew_busy.n == 1
    p.set_crew_max_open(2)
    p.start_bal = p._last_bal = 10 * 10 ** 9
    p.crew_ride_reserve = False
    p.crew_sol, p.crew_max_loss_sol, p.crew_max_trades = 0.5, 1.0, 10
    ra, rb, rc = {"mint": "A"}, {"mint": "B"}, {"mint": "C"}
    assert p._crew_block(ra, 0.505) is None and p.crew_busy.open == 1 and "A" in p.crew_bags
    assert p._crew_block({"mint": "A"}, 0.505) == "tester already holds a bag on this coin"
    p.max_loss_sol = 100.0
    p._last_bal = int(0.9e9)      # A's buy (0.505) is not in _last_bal yet: B must not pass on 0.9 SOL
    why = p._crew_block(dict(rb), 0.505)
    assert why.startswith("wallet 0.9000 SOL - 0.5050 in a tester buy not booked yet"), why
    p._last_bal = 10 * 10 ** 9
    assert p._crew_block(rb, 0.505) is None and p.crew_busy.open == 2
    assert p._crew_block(rc, 0.505) == "tester busy (2 of 2 tester bags open)" and "C" not in p.crew_bags
    p._crew_release(rb, counted=False)
    assert p.crew_busy.open == 1 and "B" not in p.crew_bags and p._crew_reserved == 1
    p.crew_net_sol = -0.6         # realised -0.6 and A open (0.5 at risk): a second bag could take it past -1.0
    assert p._crew_block({"mint": "D"}, 0.505).startswith("crew max loss 1.000 SOL with 1 bag(s) open")
    p.crew_net_sol = -0.4
    p.crew_trades = 9             # 9 counted + A being opened = 10 = the cap
    assert p._crew_block({"mint": "D"}, 0.505).startswith("crew max trades 10 reached")
    p._crew_release(ra, counted=False)
    assert p.crew_busy.open == 0 and not p.crew_bags and p._crew_reserved == 0 and p._crew_pend_lam == 0
    # default 1 slot behaves as before
    p.set_crew_max_open(1)
    p.crew_trades, p.crew_net_sol = 0, 0.0
    assert p._crew_block({"mint": "E"}, 0.505) is None
    assert p._crew_block({"mint": "F"}, 0.505) == "tester busy (1 of 1 tester bags open)"


def test_crew_two_bags_at_once_each_own_ledger(tmp_path, monkeypatch):
    """Two tester bags open together (GRAD_CREW_MAX_OPEN 2): a third coin is skipped busy, each bag books only its
    own txs, the counters and _last_bal add up, every slot and coin is freed at the end."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch, fire=True, confirm="1")
    p.crew_fire = True
    p.set_crew_max_open(2)
    p.max_loss_sol = 100.0
    p.start_bal = p._last_bal = 20 * 10 ** 9
    p.crew_ride_reserve = False
    gate = threading.Event()
    toks, buys = {}, {}
    land_slot = {"n": 0}

    def await_land(variants, poll=0.05):
        land_slot["n"] += 1
        return {"route": "fanout", "sig": variants[0]["sig"], "slot": 51, "err": None, "seen": 0.0}
    p._await_land = await_land
    p._token_balance = lambda acct: toks.setdefault(acct, 5_000_000)
    p.latest_blockhash = lambda: str(Keypair().pubkey())
    p._close_token = lambda acct, prog: {"sig": "close-" + acct[:6]}

    tl = threading.local()

    def statuses(sigs):                          # only this thread's bag is sold by its sell
        if getattr(tl, "acct", None):
            toks[tl.acct] = 0
        return [{"slot": 60, "err": None}] + [None] * (len(sigs) - 1)
    p._statuses = statuses
    orig_sell = p._ride_sell

    def ride_sell(info_, tok_acct, **k):
        tl.acct = tok_acct
        return orig_sell(info_, tok_acct, **k)
    p._ride_sell = ride_sell
    p.crew_hold_s = 300.0
    p.sleep = lambda s: gate.wait(120) if s >= 100 else None
    orig_variant = p._crew_variant

    def variant(info_):
        v, meta = orig_variant(info_)
        buys[v["sig"]] = info_["mint"]
        return v, meta
    p._crew_variant = variant
    p._crew_tx_delta = lambda sig, wait_s=None: (-502_000_000 if sig in buys else 2_039_280
                                                 if str(sig).startswith("close") else 600_000_000)
    p._rent_of = lambda acct: 2_039_280
    curves = [(curve, mint, info)]
    for _ in range(2):
        c = http.new_curve()
        raw = _curve_raw(4 * 10 ** 13, 70 * 10 ** 9)
        p.on_curve(9, c, raw)
        i_ = p._prep(c, raw)
        _drain(p)
        curves.append((c, http.mints[c], i_))
    for n, (c, m, i_) in enumerate(curves):
        _crew_bundle(p, c, m, i_["acc"]["pool"], slot=50 + 10 * n)
    for _ in range(300):
        if p.crew_busy.open == 2 and len(buys) == 2:
            break
        time.sleep(0.01)
    rc = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curves[2][0]][-1]
    assert rc["skip"] == "tester busy (2 of 2 tester bags open)", rc.get("skip")
    assert p.crew_busy.open == 2 and len(p.crew_bags) == 2 and p.trade_open(), [
        (t.get("exit"), t.get("error"), t.get("late_fill")) for t in _rows(tmp_path, "garm_trade")]
    gate.set()
    for _ in range(500):
        if len(_rows(tmp_path, "garm_trade")) >= 2 and not p._crew_open():
            break
        time.sleep(0.01)
    tr = _rows(tmp_path, "garm_trade")
    assert len(tr) == 2 and {t["mint"] for t in tr} == {curves[0][1], curves[1][1]}
    for t in tr:
        assert [x["what"] for x in t["crew_ledger"]] == ["buy", "sell", "close"], t.get("error")
        assert sum(1 for x in t["crew_ledger"] if x["sig"] in buys) == 1
        assert abs(t["true_net_sol"] - (-0.502 + 0.6 + 0.00203928)) < 1e-9
    assert p.crew_trades == 2 and abs(p.crew_net_sol - 2 * (-0.502 + 0.6 + 0.00203928)) < 1e-9
    assert p._last_bal == 20 * 10 ** 9 + 2 * (-502_000_000 + 600_000_000 + 2_039_280)
    assert p.crew_busy.open == 0 and not p.crew_bags and p._crew_reserved == 0 and p._crew_pend_lam == 0


def test_crew_coin_flip_borderline(tmp_path, monkeypatch):
    """01-02 Jerome: 'if the coin is within 10% of our filters, flip a coin'; flip on every new genuine attempt;
    10% of each limit; several borderline misses still flip, anything past borderline (or unknown) skips.
    Off by default (reasons unchanged)."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    assert p.crew_flip_pct == 0.0 and p.crew_flip_odds == 0.5
    hv = {"rts": 0.384, "top10": 0.137, "top1": 0.016, "rts_state": "ready", "rts_chunks": "3/3"}
    p.rts = types.SimpleNamespace(watch=lambda c, r: None, value=lambda c: dict(hv))
    p.holders = None
    p.crew_max_rts, p.crew_max_top10, p.crew_max_top1 = 0.35, 0.30, 0.10
    # off: exactly the old reasons
    assert p._crew_gates("C1", {}) == "rts 0.384 > GRAD_CREW_MAX_RTS 0.350"
    hv.update(rts=0.31, top10=0.31, top1=0.062)
    assert p._crew_gates("C1", {}) == "top10 0.310 >= GRAD_CREW_MAX_TOP10 0.300"
    hv.update(top10=0.2, top1=0.105)
    assert p._crew_gates("C1", {}) == "top1 0.105 > GRAD_CREW_MAX_TOP1 0.100"
    assert not p.crew_flips
    p.crew_flip_pct = 10.0
    draws = iter([0.2, 0.9, 0.7, 0.1])
    p.rng = types.SimpleNamespace(random=lambda: next(draws))
    # 85jVHF5L (rts 0.310 top10 0.310 top1 0.062): borderline on top10 -> flip yes (0.2)
    hv.update(rts=0.31, top10=0.31, top1=0.062)
    rec = {}
    assert p._crew_gates("A", rec) is None and rec["flip"]["yes"] and rec["flip"]["band"] == [["top10", 0.31, 0.3]]
    # the next attempt on the same coin flips again (0.9 -> no)
    rec2 = {}
    why = p._crew_gates("A", rec2)
    assert why == "borderline (top10 0.310 >= GRAD_CREW_MAX_TOP10 0.300, within 10%), coin flip said no", why
    assert rec2["flip"] == {"yes": False, "band": [["top10", 0.31, 0.3]], "odds": 0.5, "margin_pct": 10.0,
                            "n_on_coin": 2}
    # borderline on all three -> still a flip (0.7 -> no)
    hv.update(rts=0.38, top10=0.32, top1=0.108)
    assert p._crew_gates("D", {}).startswith("borderline (rts 0.380 > GRAD_CREW_MAX_RTS 0.350; top10 0.320 >= "
                                             "GRAD_CREW_MAX_TOP10 0.300; top1 0.108 >")
    # one miss past borderline -> plain skip, no draw
    hv.update(rts=0.38, top10=0.34, top1=0.05)
    assert p._crew_gates("E", {}) == "rts 0.380 > GRAD_CREW_MAX_RTS 0.350" and "E" not in p.crew_flips
    hv.update(rts=0.39, top10=0.2)
    assert p._crew_gates("E", {}) == "rts 0.390 > GRAD_CREW_MAX_RTS 0.350" and "E" not in p.crew_flips
    hv.update(rts=0.2, top1=0.111)
    assert p._crew_gates("E", {}) == "top1 0.111 > GRAD_CREW_MAX_TOP1 0.100"
    # unknown stays a skip (before or after a borderline miss)
    hv.update(rts=None, top10=0.2, top1=0.05)
    assert p._crew_gates("F", {}).startswith("rts unknown")
    hv.update(rts=0.36, top10=None)
    assert p._crew_gates("F", {}) == "rts 0.360 > GRAD_CREW_MAX_RTS 0.350" and "F" not in p.crew_flips
    # inside every cut: buys, no flip
    hv.update(rts=0.2, top10=0.2, top1=0.05)
    rec = {}
    assert p._crew_gates("G", rec) is None and "flip" not in rec and "G" not in p.crew_flips
    # edges: exactly cut x 1.1 is borderline (0.1 -> yes)
    hv.update(rts=0.385)
    assert p._crew_gates("H", {}) is None


def test_crew_coin_flip_rows(tmp_path, monkeypatch):
    """01-02: the flip reaches the decision row (band + result), a 'no' is a plain skip reason."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    hv = {"rts": 0.384, "top10": 0.137, "top1": 0.016, "rts_state": "ready", "rts_chunks": "3/3"}
    p.rts = types.SimpleNamespace(watch=lambda c, r: None, value=lambda c: dict(hv))
    p.holders = None
    p.crew_max_rts, p.crew_max_top10, p.crew_max_top1 = 0.35, 0.30, 0.10
    p.crew_flip_pct = 10.0
    p.rng = types.SimpleNamespace(random=lambda: 0.9)
    _crew_bundle(p, curve, mint, info["acc"]["pool"], slot=50)
    dec = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve]
    assert len(dec) == 1 and dec[0]["skip"].endswith("coin flip said no") and dec[0]["flip"]["yes"] is False, dec
    # a yes goes on to the next checks (dry here)
    p.crew_done.discard(curve)
    p.rng = types.SimpleNamespace(random=lambda: 0.1)
    _crew_bundle(p, curve, mint, info["acc"]["pool"], slot=80)
    dec = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve]
    assert dec[-1]["flip"]["yes"] and dec[-1]["skip"].startswith("dry") and dec[-1]["flip"]["n_on_coin"] == 2, dec[-1]


def test_crew_coin_flip_no_then_real_migration(tmp_path, monkeypatch):
    """01-02 Jerome ('absolutely, go again'): a flip 'no' on an attempt that made no pool frees the coin; the real
    migration is checked again and flipped again. Pool created on the skipped attempt = final. A real attempt that
    arrived while the 'no' was being checked is handed back."""
    p, http, routes, mint, curve, info = _crew_setup(tmp_path, monkeypatch)
    pool = info["acc"]["pool"]
    hv = {"rts": 0.384, "top10": 0.137, "top1": 0.016, "rts_state": "ready", "rts_chunks": "3/3"}
    p.rts = types.SimpleNamespace(watch=lambda c, r: None, value=lambda c: dict(hv))
    p.holders = None
    p.crew_max_rts, p.crew_max_top10, p.crew_max_top1 = 0.35, 0.30, 0.10
    p.crew_flip_pct, p.crew_flip_check_s = 10.0, 0.0
    sigs = {"v": []}
    real_rpc = p.rpc
    p.rpc = lambda method, params=None, *a, **k: sigs["v"] if method == "getSignaturesForAddress" else \
        real_rpc(method, params, *a, **k)
    draws = iter([0.9, 0.9, 0.1])
    p.rng = types.SimpleNamespace(random=lambda: next(draws))

    def wait_row(n):
        for _ in range(300):
            r = _rows(tmp_path, "garm_crew_flip_check")
            if len(r) >= n:
                return r
            time.sleep(0.01)
        return _rows(tmp_path, "garm_crew_flip_check")
    # 1. no at slot 50, no pool -> freed
    _crew_bundle(p, curve, mint, pool, slot=50)
    fc = wait_row(1)
    assert fc[-1]["result"].startswith("no pool yet") and curve not in p.crew_done, fc
    # 2. next attempt (slot 90): still borderline -> new flip, 'no' again; pool created at 95 by a later attempt that
    # arrives while the check runs -> handed back and flipped again (yes)
    gate = threading.Event()
    p.sleep = lambda sec: gate.wait(5)
    _crew_bundle(p, curve, mint, pool, slot=90)
    p.on_shred_msg(json.dumps({"k": "cb", "curve": curve, "kind": "tok", "a0": 10 ** 15, "a1": int(15e9), "s": 95,
                               "n": 2, "user": "E1xCvr5j"}))
    p.on_shred_msg(json.dumps({"k": "mig", "mint": mint, "pool": pool, "s": 95, "n": 3, "ms": 5.0, "p": "X", "r": 1}))
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    sigs["v"] = [{"slot": 95, "err": None}, {"slot": 96, "err": None}]
    gate.set()
    fc = wait_row(2)
    assert fc[-1]["result"].startswith("pool created later (slot 95)") and fc[-1]["refire_slot"] == 95, fc[-1]
    for t_q, ev in _drain(p):
        p.handle(ev, t_q)
    dec = [x for x in _rows(tmp_path, "garm_crew") if x["curve"] == curve]
    assert [x["slot"] for x in dec] == [50, 90, 95] and dec[-1].get("flip", {}).get("yes") and dec[-1]["flip"]["n_on_coin"] == 3, \
        [(x["slot"], x.get("skip")) for x in dec]
    # 3. pool created ON the skipped attempt -> final
    p2_curve = "ZZ"
    p.crew_flip_check_s = 0.0
    sigs["v"] = [{"slot": 200, "err": None}]
    p.crew_done.add(p2_curve)
    p.crew_flip_pend[p2_curve] = {"slot": 200, "later": [], "t": 0}
    p._crew_flip_recheck(p2_curve, {"s": 200, "pool": "P", "mint": "M"})
    assert _rows(tmp_path, "garm_crew_flip_check")[-1]["result"].startswith("migrated on the skipped attempt") \
        and p2_curve in p.crew_done
