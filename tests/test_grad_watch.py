import json
import os
import subprocess
import sys
import textwrap

from tradingbot import grad_watch as gw


def _keys():
    k = ["payer"] + ["acct%d" % i for i in range(30)]
    return k


def _mig_ix(v=1):
    keys = _keys()
    accts = list(range(1, 27))
    if v == 1:
        data = gw.MIGRATE
        names = {2: "MINTpump", 9: "POOL", 15: "LP", 17: "BVAULT", 18: "QVAULT"}
    else:
        data = gw.MIGRATE_V2
        names = {2: "MINTpump", 3: gw.WSOL, 10: "POOL", 15: "LP", 17: "BVAULT", 18: "QVAULT"}
    for i, n in names.items():
        keys[accts[i]] = n
    return keys, (gw.PUMP, accts, data)


def _swap(disc_hex, a1, a2, keys):
    keys = list(keys)
    keys[1] = "POOL"
    return (gw.PUMP_AMM, [1, 2, 3, 4, 5], bytes.fromhex(disc_hex) + a1.to_bytes(8, "little") + a2.to_bytes(8, "little")), keys


def test_decode_migrate_v1_v2_and_ignore_others():
    for v in (1, 2):
        keys, (p, accts, data) = _mig_ix(v)
        m = gw.decode_migrate(p, accts, data, keys)
        assert m["v"] == v and m["pool"] == "POOL" and m["mint"] == "MINTpump" and m["quote_mint"] == gw.WSOL
        assert m["base_vault"] == "BVAULT" and m["quote_vault"] == "QVAULT" and m["lp_mint"] == "LP"
    keys, (p, accts, data) = _mig_ix(1)
    assert gw.decode_migrate(p, accts, b"\x00" * 8, keys) is None
    assert gw.decode_migrate(gw.PUMP_AMM, accts, data, keys) is None
    assert gw.decode_migrate(p, accts[:5], data, keys) == "unreadable"


def test_watch_follows_queue_and_closes():
    out, logs = [], []
    t = [1000.0]
    w = gw.GradWatch(out.append, clock=lambda: t[0], log=logs.append)
    keys, ix = _mig_ix(1)
    w.on_tx(100, keys, [ix], "auth")
    t[0] += 0.05
    sw, skeys = _swap("c62e1552b4d9e870", 10**9, 1, keys)          # buy_exact_quote_in 1 SOL
    w.on_tx(100, skeys, [sw], "sniper1")
    sw2, skeys2 = _swap("33e685a4017f83ad", 5 * 10**6, 0, keys)     # sell
    w.on_tx(102, skeys2, [sw2], "sniper1")
    for s in range(103, 107):
        w.on_tx(s, ["x"], [], "x")
    # background drain
    while not w.q.empty():
        k, item = w.q.get()
        (out.append if k == "event" else logs.append)(item)
    ev = [e for e in out if e.get("kind") == "migration"][0]
    assert ev["slot"] == 100 and ev["payer"] == "auth" and ev["ms_left_in_slot"] is not None
    assert [f[:4] for f in ev["follow"]] == [[0, 2, "buy", "quote_in"], [2, 1, "sell", "base_in"]]
    assert w._t_us and w.n["migrations"] == 1


def test_replay_positions():
    ev = {"follow": [[0, 2, "buy", "quote_in", 5 * 10**9, 0, "a", 1], [0, 3, "buy", "quote_in", 5 * 10**9, 0, "b", 2],
                     [1, 1, "buy", "quote_in", 5 * 10**9, 0, "c", 3], [4, 1, "sell", "base_in", 10**15, 0, "d", 4]]}
    seed_sol, seed_tok = 67 * 10**9, 2 * 10**14
    mig = gw.replay(ev, seed_sol, seed_tok, "mig", 1.0, 0)
    half = gw.replay(ev, seed_sol, seed_tok, "half", 1.0, 0)
    c1 = gw.replay(ev, seed_sol, seed_tok, "c1", 1.0, 0)
    assert mig > half > c1 > 0          # buys after us lift the price; the C+4 sell is after our exit
    # a buy whose own min_base_out fails on the replayed reserves is skipped
    ev2 = {"follow": [[0, 2, "buy", "quote_in", 5 * 10**9, 10**18, "a", 1]]}
    assert abs(gw.replay(ev2, seed_sol, seed_tok, "mig", 1.0, 0)) < 1e-9


def test_check_migration_tx():
    ev = {"slot": 100, "mint": "MINTpump", "quote_mint": gw.WSOL, "base_vault": "BV", "quote_vault": "QV"}
    tx = {"slot": 100, "transaction": {"signatures": ["sig"], "message": {"accountKeys": ["auth", gw.PUMP, "BV", "QV"]}},
          "meta": {"postTokenBalances": [{"accountIndex": 2, "mint": "MINTpump", "uiTokenAmount": {"amount": "206900000000000"}},
                                         {"accountIndex": 3, "mint": gw.WSOL, "uiTokenAmount": {"amount": "67400000000"}}]}}
    r = gw.check_migration_tx(tx, ev)
    assert r["ok"] and r["seed_sol"] == 67400000000 and r["seed_tok"] == 206900000000000
    tx["slot"] = 101
    r = gw.check_migration_tx(tx, ev)
    assert r["ok"] is False and r["cls"] == "early_attempt" and r["layout_ok"] is True
    tx["slot"] = 97
    assert gw.check_migration_tx(tx, ev)["cls"] == "late_repeat"
    tx["slot"] = -100
    assert gw.check_migration_tx(tx, ev)["cls"] == "pool_older"
    tx["slot"], tx["_capped"] = 100, True
    assert gw.check_migration_tx(tx, ev)["cls"] == "pool_older"
    tx["_capped"] = False
    tx["transaction"]["message"]["accountKeys"][1] = "OTHER"
    r = gw.check_migration_tx(tx, ev)
    assert r["cls"] == "no_pump_found" and r["layout_ok"] is None
    assert gw.check_migration_tx(None, ev)["cls"] == "no_pool"


def test_repeat_migrate_attempts_fold_into_first_event():
    got = []
    w = gw.GradWatch(lambda r: None, log=lambda s: None, on_migrate=got.append)
    w.slot_first = {10: 0.0, 12: 0.8}
    w._migration({"pool": "P", "mint": "M"}, 10, 0.0, "A")
    w._migration({"pool": "P", "mint": "M"}, 12, 0.8, "B")
    assert len(got) == 1 and w.n["migrations"] == 1 and w.n["migrate_repeats"] == 1
    assert [a[0] for a in w.open["P"]["attempts"]] == [0, 2] and w.open["P"]["attempts"][1][2] == "B"


def test_summary_runs(tmp_path):
    p = tmp_path / "g.jsonl"
    ev = {"kind": "migration", "v": 1, "pool": "POOL", "slot": 100, "seen_ts": 1.0, "ms_into_slot": 50.0,
          "ms_left_in_slot": 300.0, "follow": [[0, 2, "buy", "quote_in", 5 * 10**9, 0, "a", 1]]}
    ver = {"kind": "verify", "pool": "POOL", "ok": True, "seed_sol": 67 * 10**9, "seed_tok": 2 * 10**14}
    p.write_text(json.dumps(ev) + "\n" + json.dumps(ver) + "\n")
    out = gw.summarize(str(p), sols=(1.0,))
    assert any("behind migration" in line for line in out)


def test_patch_on_simulated_runner(tmp_path):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    d = tmp_path / "prev2"
    d.mkdir()
    (d / "grad_watch.py").write_text(open(os.path.join(here, "tradingbot", "grad_watch.py")).read())
    (d / "localshred_consumer.py").write_text(textwrap.dedent("""
        class Consumer:
            def __init__(self, gate, tier=1, on_fire=None, **k):
                self.seen = []
            def on_tx(self, slot, account_keys, instructions, fee_payer=None):
                self.seen.append(slot)
    """))
    (d / "run_localshred.py").write_text(textwrap.dedent("""
        import argparse
        import json
        import os
        import localshred_consumer as lc
        def main():
            ap = argparse.ArgumentParser()
            ap.add_argument("--tier", type=float, default=1)
            args = ap.parse_args()
            gate = None
            on_fire = None
            consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,
                                   x=1)
            consumer.on_tx(5, ["a"], [], "a")
            print("seen", consumer.seen)
        main()
    """))
    sh = os.path.join(here, "deploy", "box-patches", "grad_patch.sh")
    env = dict(os.environ, PY=sys.executable)
    r = subprocess.run(["sh", sh, str(d / "run_localshred.py")], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "patched" in r.stdout
    r2 = subprocess.run(["sh", sh, str(d / "run_localshred.py")], capture_output=True, text=True, env=env)
    assert "already patched" in r2.stdout
    env2 = dict(os.environ, HELIUS_API_KEY="")
    r3 = subprocess.run([sys.executable, "run_localshred.py", "--grad", "1"], cwd=str(d), capture_output=True,
                        text=True, env=env2)
    assert r3.returncode == 0, r3.stderr
    assert "[grad] ON" in r3.stdout and "seen [5]" in r3.stdout


def test_tx_fees_and_follow_fees():
    keys = ["payer", gw.COMPUTE_BUDGET, gw.SYSTEM, "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "other"]
    ixs = [(gw.COMPUTE_BUDGET, [], bytes([2]) + (150000).to_bytes(4, "little")),
           (gw.COMPUTE_BUDGET, [], bytes([3]) + (2_000_000).to_bytes(8, "little")),
           (gw.SYSTEM, [0, 3], (2).to_bytes(4, "little") + (1_000_000).to_bytes(8, "little")),
           (gw.SYSTEM, [0, 4], (2).to_bytes(4, "little") + (5).to_bytes(8, "little"))]
    assert gw.tx_fees(keys, ixs) == [2_000_000, 150000, 1_000_000]
    w = gw.GradWatch(lambda r: None, clock=lambda: 1.0)
    mkeys, ix = _mig_ix(1)
    w.on_tx(100, mkeys, [ix], "auth")
    sw, skeys = _swap("c62e1552b4d9e870", 10**9, 1, mkeys)
    w.on_tx(100, skeys, [ixs[1], sw], "s")
    ev = w.open["POOL"]
    assert ev["follow"][0][8:] == [2_000_000, None, 0] and ev["fees"] == [0, None, 0]


def test_fetch_tx_picks_the_migration_among_same_slot_sigs(monkeypatch):
    import io
    import json as _j
    sigs = [{"signature": "later", "slot": 101}, {"signature": "mig", "slot": 100},
            {"signature": "snipe", "slot": 100}]          # list newest first; same-slot order not guaranteed
    txs = {"snipe": {"slot": 100, "transaction": {"message": {"accountKeys": ["P", gw.PUMP_AMM]}}},
           "mig": {"slot": 100, "transaction": {"message": {"accountKeys": ["M", gw.PUMP]}}},
           "later": {"slot": 101, "transaction": {"message": {"accountKeys": ["L"]}}}}
    calls = []

    def fake_open(req, timeout=None):
        body = _j.loads(req.data)
        calls.append(body["method"])
        res = sigs if body["method"] == "getSignaturesForAddress" else txs[body["params"][0]]
        return io.BytesIO(_j.dumps({"result": res}).encode())
    monkeypatch.setattr(gw.urllib.request, "urlopen", fake_open)
    tx = gw.make_fetch_tx("https://x")("POOL")
    assert gw.PUMP in tx["transaction"]["message"]["accountKeys"]
    assert tx["_slot_sigs"] == 2 and tx["_created"] is False


def test_fetch_tx_finds_pool_creation_past_v3_curve_buys(monkeypatch):
    """12-19 DJkYXKvn: a pump v3 curve buy listed the pool address 11 min before the migration; the migration is
    the tx that creates the pool account (lamports 0 -> > 0), tried first at the observed slot."""
    import io
    import json as _j
    sigs = [{"signature": "mig", "slot": 3165}, {"signature": "v3buy", "slot": 118}]   # newest first
    txs = {"v3buy": {"slot": 118, "meta": {"preBalances": [5, 0], "postBalances": [4, 0]},
                     "transaction": {"message": {"accountKeys": ["U", "POOL", gw.PUMP]}}},
           "mig": {"slot": 3165, "meta": {"preBalances": [9, 0], "postBalances": [8, 3]},
                   "transaction": {"message": {"accountKeys": ["C", "POOL", gw.PUMP]}}}}
    got = []

    def fake_open(req, timeout=None):
        body = _j.loads(req.data)
        if body["method"] == "getSignaturesForAddress":
            res = sigs
        else:
            got.append(body["params"][0])
            res = txs[body["params"][0]]
        return io.BytesIO(_j.dumps({"result": res}).encode())
    monkeypatch.setattr(gw.urllib.request, "urlopen", fake_open)
    f = gw.make_fetch_tx("https://x")
    tx = f("POOL", 3165)
    assert tx["slot"] == 3165 and tx["_created"] is True and got == ["mig"]
    got.clear()
    tx2 = f("POOL")                       # no slot: oldest first, still finds the creation
    assert tx2["slot"] == 3165 and got == ["v3buy", "mig"]
    ev = {"slot": 3165, "base_vault": "B", "quote_vault": "Q", "mint": "M", "quote_mint": "W"}
    assert gw.check_migration_tx(tx, ev)["cls"] in ("ok", "layout_bad")
    tx2["_created"] = False
    assert gw.check_migration_tx(tx2, ev)["cls"] == "create_unseen"


def test_slow_hook_and_gc_in_summary_line():
    logs = []
    w = gw.GradWatch(lambda r: None, log=logs.append, clock=lambda: 0.0)
    w._slow.append((30599, True, 29.8, 4))
    w._gc_ms.append(29.8)
    w._gc_max = (29.8, 2)
    w._t_us = [1.0, 30599.0]
    w._maybe_summary(10**6)
    line = w.q.get_nowait()[1]
    assert "slow>5ms 1 (gc inside 1, worst 30599/True/29.8/4)" in line and "max 29.8 ms gen 2" in line


def test_curve_buy_decode_and_forward(monkeypatch):
    """12-17 shred trigger: top-level pump curve buys are forwarded to grad_arm over UDP."""
    from tradingbot import grad_watch as gw
    keys = ["K%d" % i for i in range(30)]
    data = bytes.fromhex("b817ee6167c5d33d") + (5).to_bytes(8, "little") + (7).to_bytes(8, "little") + b"\x01"
    accts = list(range(27))
    b = gw.decode_curve_buy(accts, data, keys)
    assert b == {"curve": "K10", "mint": "K1", "user": "K13", "kind": "tok", "a0": 5, "a1": 7}
    assert gw.decode_curve_buy(accts[:5], data, keys) == "unreadable"
    assert gw.decode_curve_buy(accts, b"\x00" * 24, keys) is None
    sent = []

    class Sock:
        def sendto(self, d, addr):
            sent.append((json.loads(d), addr))
    w = gw.GradWatch(write=lambda r: None, log=lambda x: None)
    w._fwd = Sock()
    w._on_tx(100, keys, [(gw.PUMP, accts, data)], "K13")
    assert sent and sent[0][0]["k"] == "cb" and sent[0][0]["curve"] == "K10" and sent[0][0]["s"] == 100
    assert w.n["curve_buys"] == 1


def test_cpi_touch_forward(monkeypatch, tmp_path):
    """12-17: a tx listing a watched curve without a top-level pump instruction (router CPI) is forwarded as 'touch'."""
    from tradingbot import grad_watch as gw
    wf = tmp_path / "w.txt"
    wf.write_text("CURVE1\nCURVE2\n")
    monkeypatch.setattr(gw, "WATCH_FILE", str(wf))
    sent = []

    class Sock:
        def sendto(self, d, addr):
            sent.append(json.loads(d))
    w = gw.GradWatch(write=lambda r: None, log=lambda x: None)
    w._fwd = Sock()
    w._on_tx(100, ["PAYER", "ROUTER", "CURVE1", "X"], [("ROUTER", [0, 2, 3], b"\x01")], "PAYER")
    assert w._watched == frozenset({"CURVE1", "CURVE2"})
    assert sent == [{"k": "touch", "curve": "CURVE1", "s": 100, "w": sent[0]["w"], "n": 1, "ms": 0.0,
                     "p": "PAYER", "progs": ["ROUTER"]}]
    # top-level pump instruction in the tx: decoded path only, no touch
    sent.clear()
    w._on_tx(100, ["PAYER", gw.PUMP, "CURVE1"], [(gw.PUMP, [0, 2], b"\x00" * 8)], "PAYER")
    assert sent == [] and w.n["touches"] == 1
    # unwatched keys: nothing
    w._on_tx(101, ["PAYER", "ROUTER", "OTHER"], [("ROUTER", [0, 2], b"")], "PAYER")
    assert sent == []


def test_repeat_attempts_are_forwarded_marked(monkeypatch):
    """01-01: every repeat migrate attempt inside the window is forwarded too (r 1), so grad_arm's wait rule can fire
    on the one after the completing buy; the first stays unmarked; GRAD_FWD_REPEATS=0 = old (first only)."""
    sent = []

    class Sock:
        def sendto(self, d, addr):
            sent.append(json.loads(d))
    w = gw.GradWatch(lambda r: None, log=lambda s: None)
    w._fwd = Sock()
    w.slot_first = {10: 0.0, 11: 0.4, 12: 0.8}
    w.slot_n[11] = 3
    for s_, t_, p_ in ((10, 0.0, "A"), (11, 0.5, "B"), (12, 0.9, "C")):
        w._migration({"pool": "P", "mint": "M"}, s_, t_, p_)
    assert [(m["s"], m.get("r"), m["p"]) for m in sent] == [(10, None, "A"), (11, 1, "B"), (12, 1, "C")]
    assert sent[1]["pool"] == "P" and sent[1]["mint"] == "M" and sent[1]["n"] == 3 and sent[1]["ms"] == 100.0
    assert w.n["migrate_repeats"] == 2 and w.n["migrate_repeats_fwd"] == 2
    monkeypatch.setattr(gw, "FWD_REPEATS", False)
    sent.clear()
    w._migration({"pool": "P", "mint": "M"}, 12, 1.0, "D")
    assert sent == []
