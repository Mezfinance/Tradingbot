import importlib.util
import json
import os
import random

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("gradfilter", os.path.join(HERE, "..", "research", "gradfilter",
                                                                          "gradfilter.py"))
gf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gf)

MINT, CURVE, POOL = "Mint1111", "Curve111", "Pool1111"


def tb(owner, mint, amt, dec=6):
    return {"owner": owner, "mint": mint, "uiTokenAmount": {"amount": str(int(round(amt * 10 ** dec))),
                                                            "decimals": dec, "uiAmount": None}}


def curve_tx(bt, slot, trader, sol, tok_before, tok_after, trader_before, trader_after, create=False):
    pre = [] if create else [tb(CURVE, MINT, tok_before)]
    if trader_before is not None:
        pre.append(tb(trader, MINT, trader_before))
    post = [tb(CURVE, MINT, tok_after)]
    if trader_after is not None:
        post.append(tb(trader, MINT, trader_after))
    return {"blockTime": bt, "slot": slot,
            "transaction": {"signatures": ["s%d" % slot], "message": {
                "accountKeys": [{"pubkey": trader}, {"pubkey": CURVE}], "instructions": []}},
            "meta": {"err": None, "preBalances": [10 ** 10, 10 ** 9], "postBalances": [10 ** 10, int(10 ** 9 + sol * 1e9)],
                     "preTokenBalances": pre, "postTokenBalances": post}}


def test_curve_trade_buy_sell_and_create():
    t = gf.curve_trade(curve_tx(1, 1, "W1", 1.0, 5e8, 4.9e8, 0, 1e7), CURVE, MINT)
    assert t[0] == "W1" and abs(t[1] - 1.0) < 1e-9 and abs(t[2] - 1e7) < 1
    t = gf.curve_trade(curve_tx(1, 1, "W1", -0.5, 4.9e8, 4.95e8, 1e7, 5e6), CURVE, MINT)
    assert t[2] < 0 and t[1] < 0
    t = gf.curve_trade(curve_tx(1, 1, "Dev", 0.5, None, 1e9 - 2e7, None, 2e7, create=True), CURVE, MINT)
    assert t[0] == "Dev" and abs(t[2] - 2e7) < 1


def test_migration_row():
    data = gf.b58encode(gf.MIGRATE_V2 + b"\0" * 4)
    acc = ["G", "W", MINT, gf.WSOL, CURVE, "a", "b", "user", "sys", "amm", POOL]
    tx = {"slot": 9, "blockTime": 100,
          "transaction": {"signatures": ["sig"], "message": {"accountKeys": [{"pubkey": "Cranker"}],
                                                             "instructions": [{"programId": gf.PUMP, "accounts": acc,
                                                                               "data": data}]}},
          "meta": {"err": None, "postTokenBalances": [tb(POOL, MINT, 2.069e8), tb(POOL, gf.WSOL, 67.4, 9)]}}
    r = gf.migration_row(tx)
    assert r["pool"] == POOL and r["curve"] == CURVE and abs(r["seed_sol"] - 67.4) < 1e-6
    assert r["cranker"] == "Cranker"


def synth_pool(i, rng, pump):
    bt0 = 1_700_000_000 + i * 600
    trades, wallets = [], ["Dev"] + ["W%d" % k for k in range(30)]
    ata = 1e9 - 2e7
    trades.append([bt0, 1000, 0, 0.6, 2e7, ata])
    t = bt0
    while gf.REAL_END - gf.real_sol_from_ata(ata) > 0.01:
        t += rng.randint(1, 20)
        left = gf.REAL_END - gf.real_sol_from_ata(ata)
        sol = min(left, rng.uniform(0.2, 3.0))
        vt = ata + gf.ATA_TO_VT
        vq = gf.K / vt
        tok = vt - gf.K / (vq + sol)
        ata -= tok
        trades.append([t, 1000 + len(trades), rng.randint(1, 30), sol, tok, ata])
    mig = t + 1
    q, b = 67.4, 2.069e8
    k = 1.25 if pump else 0.6
    marks = {}
    for m in gf.MARKS:
        f = 1 + (k - 1) * min(m, 60) / 60
        marks[str(m)] = [mig + m, 5000 + m, q * f, b / f]
    return {"pool": "P%d" % i, "mint": "M%d" % i, "curve": "C", "mig_sig": "s", "mig_slot": 5000, "mig_bt": mig,
            "seed_sol": q, "seed_tok": b, "creator": "Dev", "created_bt": bt0, "reached_start": True,
            "wallets": wallets, "trades": trades, "early": [[mig, 5000, "x", 0.5, q + 0.5, b * q / (q + 0.5)]],
            "marks": marks, "boost": 17.6, "curve_flags": [0, 0]}


def test_features_outcome_and_report(tmp_path, capsys):
    rng = random.Random(1)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(120):
            fh.write(json.dumps(synth_pool(i, rng, i % 3 == 0)) + "\n")
    p = synth_pool(0, rng, True)
    f = gf.features(p, 1.0)
    assert f and f["uniq_buyers"] >= 1 and 0 <= f["top10"] <= 1 and f["age_s"] > 0
    o = gf.outcome(p, 1.0, 60, 20, 125, 0.004)
    assert o["ride_pct"] > 0 and not o["sl_hit"]
    pp = dict(p, reached_start=False)                 # page cap hit: totals dropped, recent windows kept
    fp = gf.features(pp, 1.0)
    assert fp["n_trades"] is None and fp["uniq_buyers"] is None and fp.get("age_s") is None
    assert fp["tr_60"] is not None or pp["trades"][0][0] > 0
    o2 = gf.outcome(synth_pool(1, rng, False), 1.0, 60, 20, 125, 0.004)
    assert o2["sl_hit"] and o2["ride_pct"] < -15
    gf.main(["report", "--dir", str(d), "--shuffles", "3", "--min-n", "10"])
    out = capsys.readouterr().out
    assert "== BASE" in out and "== RULES" in out and "SHUFFLED" in out


class FakeRPC:
    """Curve history in 2 desc pages, pool asc page, point reads, accounts."""

    def __init__(self, *a, **k):
        self.credits, self.calls, self.cap = 0, 0, 10 ** 9
        bt0 = 1000
        ata, txs, prev = 1e9 - 2e7, [curve_tx(bt0, 1, "Dev", 0.6, None, 1e9 - 2e7, None, 2e7, create=True)], {}
        t = bt0
        for k in range(150):
            if gf.REAL_END - gf.real_sol_from_ata(ata) <= 0.001:
                break
            t += 2
            vt = ata + gf.ATA_TO_VT
            left = gf.REAL_END - gf.real_sol_from_ata(ata)
            sol = min(left, 1.3)
            tok = vt - gf.K / (gf.K / vt + sol)
            w = "W%d" % (k % 7)
            txs.append(curve_tx(t, 2 + k, w, sol, ata, ata - tok, prev.get(w, 0), prev.get(w, 0) + tok))
            prev[w] = prev.get(w, 0) + tok
            ata -= tok
        self.mig_bt = t + 1
        self.curve_desc = list(reversed(txs))
        self.pool_txs = []
        q, b = 67.4, 2.069e8
        for s in range(0, 200, 2):
            q2 = q * (1 + 0.002 * (1 if s < 60 else -3))
            b2 = q * b / q2
            self.pool_txs.append({"blockTime": self.mig_bt + s, "slot": 9000 + s,
                                  "transaction": {"signatures": ["p%d" % s], "message": {"accountKeys": [{"pubkey": "X"}]}},
                                  "meta": {"err": None, "preTokenBalances": [tb(POOL, MINT, b), tb(POOL, gf.WSOL, q, 9)],
                                           "postTokenBalances": [tb(POOL, MINT, b2), tb(POOL, gf.WSOL, q2, 9)]}})
            q, b = q2, b2

    def gtfa(self, address, opts):
        self.credits += 10
        if address == CURVE:
            i = int(opts.get("paginationToken") or 0)
            page = self.curve_desc[i:i + 100]
            return {"data": page, "paginationToken": str(i + 100) if i + 100 < len(self.curve_desc) else None}
        if opts.get("sortOrder") == "asc":
            return {"data": self.pool_txs[:20], "paginationToken": "x"}
        lte = opts["filters"]["blockTime"]["lte"]
        return {"data": [t for t in reversed(self.pool_txs) if t["blockTime"] <= lte][:25]}

    def accounts(self, addrs):
        raw = bytearray(300)
        raw[245:261] = int(17.6e9).to_bytes(16, "little", signed=True)
        return {POOL: bytes(raw), CURVE: bytes(100)}


def test_fetch_pool_fake_rpc(tmp_path):
    rpc = FakeRPC()

    class A:
        curve_pages = 40
    ev = {"curve": CURVE, "mint": MINT, "pool": POOL, "bt": rpc.mig_bt, "sig": "m", "slot": 9000, "seed_sol": 67.4,
          "seed_tok": 2.069e8}
    rec = gf.fetch_pool(rpc, ev, A)
    assert rec["reached_start"] and rec["creator"] == "Dev" and rec["curve_pages"] == 1 + (len(rpc.curve_desc) > 100)
    assert abs(rec["boost"] - 17.6) < 1e-6 and all(rec["marks"][str(m)] for m in gf.MARKS)
    f = gf.features(rec, 1.0)
    assert f["dev_buy_sol"] > 0 and f["holders"] >= 7
    o = gf.outcome(rec, 1.0, 60, 20, 125, 0.004)
    assert o is not None and o["best_pct"] >= o["ride_pct"]


def test_fetch_refetches_cut_off_history(tmp_path, monkeypatch):
    rpc = FakeRPC()
    d = tmp_path / "gf"
    d.mkdir()
    ev = {"curve": CURVE, "mint": MINT, "pool": POOL, "bt": rpc.mig_bt, "sig": "m", "slot": 9000, "seed_sol": 67.4,
          "seed_tok": 2.069e8, "quote": gf.WSOL}
    (d / "events.jsonl").write_text(json.dumps(ev) + "\n")
    (d / "pools.jsonl").write_text(json.dumps({"pool": POOL, "reached_start": False, "curve_pages": 40}) + "\n")
    monkeypatch.setattr(gf, "RPC", lambda *a, **k: rpc)
    gf.main(["fetch", "--dir", str(d), "--partial-only", "--rps", "1000"])
    rows = [json.loads(x) for x in (d / "pools.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and rows[-1]["reached_start"]
    assert gf.latest_rows(rows)[POOL]["reached_start"]
    gf.main(["fetch", "--dir", str(d), "--rps", "1000"])          # nothing left to fetch
    assert len((d / "pools.jsonl").read_text().splitlines()) == 2


def test_windows_complete_vs_early(tmp_path, capsys):
    rng = random.Random(3)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(60):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    p = synth_pool(0, rng, True)
    # early tokens at a point with more SOL left buy MORE tokens than the last-S tokens
    i = next(k for k, r in enumerate(p["trades"]) if gf.REAL_END - gf.real_sol_from_ata(r[5]) <= 5)
    left = gf.REAL_END - gf.real_sol_from_ata(p["trades"][i][5])
    if left > 1.5:
        assert gf.early_tokens(p["trades"][i][5], 1.0) > gf.curve_tokens(1.0)
    # asking for more than is left buys exactly the remainder
    assert abs(gf.early_tokens(p["trades"][i][5], 100.0) - (p["trades"][i][5] + gf.ATA_TO_VT - gf.VT_END)) < 1
    gf.main(["windows", "--dir", str(d), "--windows", "1,3,5"])
    out = capsys.readouterr().out
    assert "== X = 5 SOL" in out and "COMPLETE" in out and "EARLY" in out and "rts <=" in out
    n1 = int(out.split("== X = 1 SOL: reachable ")[1].split()[0])
    n5 = int(out.split("== X = 5 SOL: reachable ")[1].split()[0])
    assert n5 >= n1


def test_sizing(tmp_path, capsys):
    rng = random.Random(5)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(300):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["sizing", "--dir", str(d), "--grid", "1:5:1", "--rts", "1"])
    out = capsys.readouterr().out
    assert "SOL/day peaks at cap" in out and "REGRESSION" in out and "Sharpe peaks" in out
    a, b, se = gf._ols([1, 2, 3, 4], [2, 4, 6, 8])
    assert abs(a) < 1e-9 and abs(b - 2) < 1e-9


def test_exits(tmp_path, capsys):
    rng = random.Random(7)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(300):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["exits", "--dir", str(d), "--caps", "3", "--rts", "1", "--holds", "30,60,300", "--trails", "0,20",
             "--show", "30/15/0/20,45/15/0/10"])
    out = capsys.readouterr().out
    assert "== CAP 3.0" in out and "top" in out and "hold x SL" in out
    assert "SHOW  hold   30 SL  15 TP off trail  20" in out and "45/15/0/10: not in the grid" in out
    # rule mechanics: SL trips at the first read under cost x 0.8, TP at the first read over cost x 1.2
    path = [(0, 1.0), (5, 0.75), (10, 1.5)]
    assert gf.exit_rule(path, 1.0, 0.0, 60, 20, 0, 0) == (-0.25, "sl")
    assert gf.exit_rule(path, 1.0, 0.0, 60, 0, 20, 0) == (0.5, "tp")
    assert gf.exit_rule(path, 1.0, 0.0, 60, 0, 0, 0) == (0.5, "hold")
    assert gf.exit_rule([(0, 1.0), (5, 1.4), (10, 1.1)], 1.0, 0.0, 60, 0, 0, 20)[1] == "trail"
    # SL delay: a dip at +5 s is ignored with the SL armed from +6 s, then the bag rides to the hold
    assert gf.exit_rule(path, 1.0, 0.0, 60, 20, 0, 0, 6) == (0.5, "hold")
    assert gf.exit_rule(path, 1.0, 0.0, 60, 20, 0, 0, 5) == (-0.25, "sl")
    gf.main(["exits", "--dir", str(d), "--caps", "3", "--rts", "1", "--holds", "30", "--trails", "0,10",
             "--sl-delays", "0,2,5,10", "--delay-at", "30/10"])
    out = capsys.readouterr().out
    assert "SL DELAY (hold 30, trail 10" in out and "D 10s" in out


def test_slgap(tmp_path, capsys):
    path = [(0, 100, 1.0, True), (2, 101, 0.8, True), (2, 101, 0.7, True), (3, 102, 0.4, True), (9, 105, 0.3, True),
            (60, 300, 1.1, False)]
    f = gf.sl_fills(path, 1.0, 60, 15, [0, 1, 2, 3])
    assert f["read"] == 0.8 and f["lag0"] == 0.7 and f["lag1"] == 0.4 and f["lag3"] == 0.4 and f["next"] == 0.7
    assert gf.sl_fills(path, 1.0, 1, 15, [1]) is None
    rng = random.Random(9)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(200):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["slgap", "--dir", str(d), "--caps", "3", "--rts", "1", "--hold", "30", "--sl", "15"])
    out = capsys.readouterr().out
    assert "WHOLE BOOK" in out and "end slot +2" in out


def test_drawdown(tmp_path, capsys):
    assert gf.max_dd([1, -2, -1, 3, -0.5]) == (3, 2, -3)
    rng = random.Random(11)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(200):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["drawdown", "--dir", str(d), "--grid", "1:3:1", "--rts", "1", "--hold", "30", "--sl", "15",
             "--trail", "10", "--sims", "50"])
    out = capsys.readouterr().out
    assert "DRAWDOWN" in out and "WALLET" in out and "  3.0 " in out
    gf.main(["drawdown", "--dir", str(d), "--grid", "1:3:1", "--rts", "1", "--hold", "30", "--sl", "15",
             "--trail", "10", "--sims", "50", "--max-top10", "0.01"])
    out = capsys.readouterr().out
    assert "TOP10 GATE" in out


def test_copycat(tmp_path, capsys):
    assert gf.norm_name(" SanTana! ") == "santana"
    rng = random.Random(13)
    d = tmp_path / "gf"
    d.mkdir()
    pools = [synth_pool(i, rng, i % 2 == 0) for i in range(200)]
    with open(d / "pools.jsonl", "w") as fh, open(d / "events.jsonl", "w") as fe, open(d / "names.jsonl", "w") as fn:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
            fe.write(json.dumps({"pool": p["pool"], "mint": p["mint"], "slot": 1, "bt": p["mig_bt"], "quote": gf.WSOL,
                                 "seed_sol": 80.0, "seed_tok": 2.0e8}) + "\n")
            nm = "SANTANA" if int(p["mint"][1:]) % 10 == 0 else "coin%s" % p["mint"]
            fn.write(json.dumps({"mint": p["mint"], "name": nm, "symbol": nm[:6]}) + "\n")
        # a twin of every 'santana' mint graduating 5 min later (not fetched)
        for p in pools[::10]:
            fe.write(json.dumps({"pool": "X" + p["pool"], "mint": "X" + p["mint"], "slot": 1, "bt": p["mig_bt"] + 300,
                                 "quote": gf.WSOL, "seed_sol": 80.0, "seed_tok": 2.0e8}) + "\n")
            fn.write(json.dumps({"mint": "X" + p["mint"], "name": "santana", "symbol": "SANTA"}) + "\n")
        # twins graduate 5 min AFTER ours: created 1 h before ours -> live twin; nothing in the past windows
    with open(d / "created.jsonl", "w") as fc:
        for p in pools[::10]:
            fc.write(json.dumps({"mint": "X" + p["mint"], "created_bt": p["mig_bt"] - 3600}) + "\n")
    gf.main(["copycat", "--dir", str(d), "--caps", "3", "--rts", "1", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail", "10", "--copy-windows", "1,10"])
    out = capsys.readouterr().out
    assert "COPYCAT" in out and "past-only 10 min:" in out and "santana" in out
    i1 = out.index("past-only 1 min:")
    assert "copycat                n   0" in out[i1:out.index("past 1 min OR live")]
    assert "later copy" in out and "first of its name" in out
    il = out.index("live twin (open")
    assert "copycat                n   0" not in out[il:out.index("past-only 1 min:")]


def test_rtscost(tmp_path, capsys):
    import sys
    sys.path.insert(0, os.path.join(HERE, "..", "research", "gradfilter"))
    import rtscost
    rng = random.Random(9)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(200):
            p = synth_pool(i, rng, i % 2 == 0)
            p["curve_pages"] = 3 if i % 10 else 400          # every 10th pool very busy (4,000 credits)
            fh.write(json.dumps(p) + "\n")
    rtscost.main(["--dir", str(d), "--rts", "1", "--caps", "1000,0", "--starts", "3"])
    out = capsys.readouterr().out
    assert "RTS HISTORY COST from 200" in out and "trade set" in out
    lines = [ln.split() for ln in out.splitlines() if ln.strip().startswith("3 ")]
    capped = next(ln for ln in lines if ln[1] == "1000")
    none = next(ln for ln in lines if ln[1] == "none")
    assert capped[6] == "10%" and none[6] == "0%"
    assert float(capped[3]) < float(none[3])


def test_rugsign(tmp_path, capsys):
    rng = random.Random(17)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(200):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["rugsign", "--dir", str(d), "--caps", "3.2", "--rts", "1", "--hold", "30", "--sl", "30", "--sl-delay",
             "2", "--trail", "10", "--sims", "50", "--rug-pct", "5"])
    out = capsys.readouterr().out
    assert "RUGSIGN" in out and "== CAP 3.2 SOL" in out and "holders <= 10" in out and "pick on h1" in out


def test_rugsign_check_case(tmp_path, capsys, monkeypatch):
    rng = random.Random(17)
    d = tmp_path / "gf"
    d.mkdir()
    pools = [synth_pool(i, rng, i % 2 == 0) for i in range(120)]
    with open(d / "pools.jsonl", "w") as fh:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
    p0 = pools[3]
    (d / "ride.jsonl").write_text(json.dumps({"kind": "garm_ride", "mint": "MINTX", "curve": "CURVEX",
                                              "true_net_sol": -1.8}) + "\n")
    monkeypatch.setattr(gf, "fetch_curve", lambda rpc, c, m, bt, pg: (
        [[r[0], r[1], p0["wallets"][r[2]], r[3], r[4], r[5]] for r in p0["trades"]], True, None, None, 1))

    class R:
        def __init__(self, *a):
            self.credits = 0
    monkeypatch.setattr(gf, "RPC", R)
    gf.main(["rugsign", "--dir", str(d), "--caps", "3.2", "--rts", "1", "--hold", "30", "--sl", "30", "--trail", "10",
             "--sims", "20", "--check", str(d / "ride.jsonl")])
    out = capsys.readouterr().out
    assert "CHECK CASE: MINTX" in out and "check case at this cap" in out and ("BLOCK" in out or " pass" in out)


def test_trails(tmp_path, capsys):
    path = [(0, 1.0), (2, 1.2), (4, 1.05), (6, 1.3)]
    assert gf._exit_walk(path, 1.0, 30, 15, 10, 2) == (2, "trail")
    assert gf._exit_walk(path, 1.0, 30, 15, 0, 2) == (3, "hold")
    rng = random.Random(17)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(200):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["trails", "--dir", str(d), "--caps", "4", "--rts", "1", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail-list", "5,10,0", "--top10-also", "0.01"])
    out = capsys.readouterr().out
    assert "TRAILS" in out and "no top10 gate" in out and "top10 < 0.01" in out
    assert "fill NEXT read" in out
    assert gf._exit_walk([(0, 1.0), (2, 1.25), (4, 0.5)], 1.0, 30, 15, 15, 2, 20) == (1, "tp")
    gf.main(["trails", "--dir", str(d), "--caps", "4", "--rts", "1", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail", "15", "--tp-list", "15,20,0", "--top10-also", "0"])
    out = capsys.readouterr().out
    assert "trail 15, TP swept" in out and "exits sl/tp/trail/hold" in out


def test_completer(tmp_path, capsys):
    rng = random.Random(5)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(120):
            p = synth_pool(i, rng, i % 2 == 0)
            comp = p["wallets"][p["trades"][-1][2]]
            mig, q, b = p["mig_bt"], p["seed_sol"], p["seed_tok"]
            p["early"] = [[mig + 1, 5001, comp[:12], -0.8 if i % 3 == 0 else 0.4, q, b],
                          [mig + 2, 5002, "NewGuy%d" % i, 2.5, q, b],
                          [mig + 5, 5010, "W1", -1.2, q, b],
                          [mig + 40, 5100, "x", 0.1, q, b]]
            fh.write(json.dumps(p) + "\n")
    gf.main(["completer", "--dir", str(d), "--caps", "3.2", "--rts", "1", "--hold", "30", "--sl", "30",
             "--sl-delay", "2", "--trail", "10", "--dump"])
    out = capsys.readouterr().out
    assert "COMPLETER" in out and "by WHO COMPLETED" in out and "completer SOLD" in out
    assert "new (not on curve)" in out and "LOSERS" in out
    f = gf.comp_feats(p, 30)
    assert f["covered"] and f["new_in"] == 2.5 and f["holder_out"] >= 1.2


def test_speed(tmp_path, capsys):
    rng = random.Random(7)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(120):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["speed", "--dir", str(d), "--caps", "4", "--rts", "1", "--hold", "30", "--sl", "30",
             "--sl-delay", "2", "--trail", "10", "--max-top10", "0.5"])
    out = capsys.readouterr().out
    assert "SPEED" in out and "LIVE REACHABLE" in out and "top10 unknown only" in out and "by s from <= 40" in out


def test_filters(tmp_path, capsys):
    rng = random.Random(23)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(240):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    assert gf._skip({"x": 3}, ("x", "<=", 3)) and not gf._skip({"x": None}, ("x", ">=", 0))
    gf.main(["filters", "--dir", str(d), "--caps", "4", "--rts", "1", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail", "15", "--max-top10", "0.5", "--filt-sims", "5", "--size-caps", "6"])
    out = capsys.readouterr().out
    assert "FILTERS" in out
    if "too few trades" not in out:
        assert "BASE" in out and "PICK ON ONE HALF" in out and "SIZE UP" in out


def test_rtssweep(tmp_path, capsys):
    rng = random.Random(29)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(240):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["rtssweep", "--dir", str(d), "--caps", "6,4", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail", "15", "--max-top10", "0.5"])
    out = capsys.readouterr().out
    assert "RTS SWEEP" in out and "== cap 6.0" in out and "== cap 4.0" in out
    assert "rts unknown" in out and "bands on their own" in out


def test_clusters(tmp_path, capsys):
    rng = random.Random(31)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(240):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["clusters", "--dir", str(d), "--caps", "6", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail", "15", "--max-top10", "0.5", "--rts", "1", "--filt-sims", "20"])
    out = capsys.readouterr().out
    assert "CLUSTERS:" in out


def test_cluster_feats():
    # 3 holders first-buying in the same slot with equal bags, 1 transfer seller
    ata0 = 793_100_000.0
    p = {"reached_start": True, "trades": [
        [0, 10, 0, 1.0, 5e6, ata0], [1, 11, 1, 1.0, 5e6, ata0], [1, 11, 2, 1.0, 5e6, ata0], [1, 11, 3, 1.0, 5e6, ata0],
        [2, 12, 4, -0.5, -3e6, ata0], [3, 13, 5, 80.0, 1e8, 1e6]]}
    f = gf.cluster_feats(p, 6.0)
    assert f["cl_slot_n_xl"] == 3 and f["cl_size_n"] >= 4 and f["xfer_n"] == 1
    assert abs(f["xfer_sold_share"] - 0.003) < 1e-9 and f["neg_top_n"] == 1


def _ata_for_left(left):
    # invert real_sol_from_ata: left = REAL_END - (K / (ata + ATA_TO_VT) - VQ0)
    return gf.K / (gf.REAL_END - left + gf.VQ0) - gf.ATA_TO_VT


def test_reach_class():
    a14, a4, a0 = _ata_for_left(14.0), _ata_for_left(4.0), _ata_for_left(0.0)
    # DOGEMAS shape: 14 left, then within slot 302 down to 4 left and complete, migration same slot
    p = {"mig_slot": 302, "trades": [[0, 300, 0, 1.0, 1e6, a14], [1, 302, 1, 10.0, 1e7, a4], [1, 302, 2, 4.0, 1e6, a0]]}
    c = gf.reach_class(p, 6.0)
    assert c[2] == 0 and c[3] is True and c[4] == 1
    # entry state visible at end of slot 301, completion at 304
    p = {"mig_slot": 305, "trades": [[0, 300, 0, 1.0, 1e6, a14], [1, 301, 1, 10.0, 1e7, a4], [2, 304, 2, 4.0, 1e6, a0]]}
    c = gf.reach_class(p, 6.0)
    assert c[2] == 3 and c[3] is False and abs(c[5] - 4.0) < 1e-6


def test_reach(tmp_path, capsys):
    rng = random.Random(31)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(240):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["reach", "--dir", str(d), "--caps", "6,4", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail", "15", "--max-top10", "0.5", "--rts", "1"])
    out = capsys.readouterr().out
    assert "REACH:" in out and "REACHABLE (gap >= 1)" in out


def test_retune(tmp_path, capsys):
    rng = random.Random(32)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(240):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["retune", "--dir", str(d), "--caps", "6,4", "--hold", "30", "--sl", "15", "--sl-delay", "2",
             "--trail", "15", "--max-top10", "0.5", "--rts", "1", "--cap-list", "4,6"])
    out = capsys.readouterr().out
    for k in ("RETUNE", "baseline at the live settings", "REACHABLE (new)", "old same-slot", "trail sweep",
              "TP sweep at trail 15", "SL sweep", "rts sweep", "top10 sweep", "CAP SWEEP"):
        assert k in out, k


def test_bundled(tmp_path, capsys):
    rng = random.Random(41)
    d = tmp_path / "gf"
    d.mkdir()
    pools = []
    for i in range(200):
        p = synth_pool(i, rng, i % 2 == 0)
        if i % 3 != 2:                                 # bundled: completing trade in the migration slot
            p["trades"][-1][1] = p["mig_slot"]
            if i % 3 == 0:
                p["wallets"][p["trades"][-1][2]] = "81miJpcpXYZ"
        p["early"].append([p["mig_bt"] + 1, p["mig_slot"] + 1, "y", 0.2, p["seed_sol"] + 0.7,
                           p["seed_tok"] * p["seed_sol"] / (p["seed_sol"] + 0.7)])
        pools.append(p)
    with open(d / "pools.jsonl", "w") as fh:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
    b = gf.bund_info(pools[0], ["81miJpcp"], [2.986])
    assert b["bundled"] and b["crew"] and b["rts_pre"] is not None and 0 <= b["top10_pre"] <= 1
    assert not gf.bund_info(pools[2], ["81miJpcp"], [2.986])["bundled"]
    path, src, _t0 = gf.post_mig_path(pools[0], 1.0, 125)
    assert src == "early" and -0.05 < path[0][1] - 1.0 < 0       # bought then valued at once: fee + impact only
    gf.main(["bundled", "--dir", str(d), "--bund-rts", "1,0.30"])
    out = capsys.readouterr().out
    for k in ("BUNDLED:", "TESTER CELL", "MAIN CELL", "crew", "other bundles", "NOT bundled (control)", "size sweep", "hold sweep",
              "trail sweep", "SL sweep", "entry lag", "plain hold", "every bundled trade", "SL from +2s"):
        assert k in out, k


def test_rival(tmp_path, capsys):
    rng = random.Random(43)
    d = tmp_path / "gf"
    d.mkdir()
    pools = []
    for i in range(200):
        p = synth_pool(i, rng, i % 2 == 0)
        if i % 4 == 0:                                 # rival completes
            p["wallets"][p["trades"][-1][2]] = gf.RIVAL
            p["early"].append([p["mig_bt"] + 3, p["mig_slot"] + 2, gf.RIVAL[:12], -1.5, p["seed_sol"] - 1.5,
                               p["seed_tok"]])
        elif i % 4 == 1:                               # bundle
            p["trades"][-1][1] = p["mig_slot"]
        pools.append(p)
    with open(d / "pools.jsonl", "w") as fh:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
    inf = gf.rival_info(pools[0], gf.RIVAL)
    assert inf["comp"] and inf["pool_sell"] == 1.5
    assert not gf.rival_info(pools[2], gf.RIVAL)["comp"]
    assert gf._auc([3, 4, 5], [0, 1, 2]) == 1.0 and gf._auc([1], [1]) == 0.5
    gf.main(["rival", "--dir", str(d), "--caps", "6,4", "--rts", "1", "--shuffles", "3"])
    out = capsys.readouterr().out
    for k in ("PRESENCE", "TAKEN by someone else first", "38nr completed", "bundle (completed in mig slot)",
              "LEFT for us", "BEHIND THE RIVAL", "FEATURES at entry", "every trade"):
        assert k in out, k
    gf.main(["rival", "--dir", str(d), "--caps", "6", "--rts", "1", "--shuffles", "2", "--rival-target", "rival",
             "--rival-dump", "0"])
    assert "PICK = 38nr completed" in capsys.readouterr().out


def test_top1(tmp_path, capsys):
    rng = random.Random(77)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(240):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    gf.main(["top1", "--dir", str(d), "--caps", "6,3", "--hold", "120", "--sl", "30", "--sl-delay", "2",
             "--max-top10", "0.5", "--rts", "1", "--top10-list", "0.3,0.35,0.4,0.45,0.5,0", "--shuffles-t1", "50",
             "--corner", "0.05"])
    out = capsys.readouterr().out
    for k in ("TOP1 RULE", "== CAP 6.0", "== CAP 3.0", "BASE (no top1 rule)", "top1 < 0.05 KEPT", "skipped >= 0.40",
              "BEST-OF-CUTS control", "top10 sweep", "top10 < 0.35", "CORNER top1 >= 0.05", "base set by top1"):
        assert k in out, k


def test_cover(tmp_path, capsys):
    rng = random.Random(78)
    d = tmp_path / "gf"
    d.mkdir()
    pools = [synth_pool(i, rng, i % 2 == 0) for i in range(240)]
    # drop the credited tokens of the first trade on 30 pools: a tx where several wallets bought, one credited
    lossy = 0
    for p in pools[:60:2]:
        if p.get("trades") and p.get("reached_start"):
            p["trades"][0][4] *= 0.3
            lossy += 1
    with open(d / "pools.jsonl", "w") as fh:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
    c = gf.cover_at(pools[0], 3.0) if pools[0].get("reached_start") else None
    if c:
        assert c["cov"] < 1.0 and c["top10_adj"] >= c["top10"]
    gf.main(["cover", "--dir", str(d), "--caps", "6,3", "--hold", "120", "--sl", "30", "--sl-delay", "2",
             "--max-top10", "0.5", "--rts", "1"])
    out = capsys.readouterr().out
    for k in ("COVERAGE", "ALL pools with full history", "== CAP 6.0", "BASE (as live today)", "A: top10_adj",
              "B: skip coverage < 0.90", "rts-passing trades with coverage"):
        assert k in out, k


def test_curve_trades_every_wallet():
    """12-23: a launch tx where three wallets buy: curve_trade (live / default) credits only the biggest,
    curve_trades (fetch --all-legs) credits all three with SOL split by tokens."""
    tx = curve_tx(1, 1, "Dev", 3.0, None, 1e9 - 7.5e8, None, 3.75e8, create=True)
    tx["meta"]["postTokenBalances"] += [tb("W2", MINT, 2.5e8), tb("W3", MINT, 1.25e8)]
    one = gf.curve_trade(tx, CURVE, MINT)
    assert one[0] == "Dev" and abs(one[2] - 3.75e8) < 1 and abs(one[1] - 3.0) < 1e-9
    legs = gf.curve_trades(tx, CURVE, MINT)
    assert [l[0] for l in legs] == ["Dev", "W2", "W3"]
    assert abs(sum(l[2] for l in legs) - 7.5e8) < 1
    assert abs(sum(l[1] for l in legs) - 3.0) < 1e-6 and abs(legs[1][1] - 1.0) < 1e-6
    # single-wallet tx: same as curve_trade
    t = curve_tx(1, 1, "W1", 1.0, 5e8, 4.9e8, 0, 1e7)
    l1 = gf.curve_trades(t, CURVE, MINT)
    assert len(l1) == 1 and l1[0][0] == "W1" and abs(l1[0][1] - 1.0) < 1e-9
    # mixed tx: one buys 2e7, one sells 1e7 -> net curve -1e7
    t = curve_tx(1, 1, "W1", 0.1, 5e8, 4.9e8, 0, 2e7)
    t["meta"]["preTokenBalances"].append(tb("W4", MINT, 1e7))
    legs = {l[0]: l for l in gf.curve_trades(t, CURVE, MINT)}
    assert legs["W1"][2] > 0 and legs["W4"][2] < 0 and legs["W4"][1] < 0


def test_rtscheap(tmp_path, capsys):
    rng = random.Random(79)
    d = tmp_path / "gf"
    d.mkdir()
    pools = [synth_pool(i, rng, i % 2 == 0) for i in range(200)]
    with open(d / "pools.jsonl", "w") as fh:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
    c = gf.cheap_at(pools[0], 3.0, 5)
    assert c["n_h"] == 5 and 0 <= c["rts_h"] <= 1 and c["top10_h"] <= c["top10"] + 1e-12
    assert abs(gf.cheap_at(pools[0], 3.0, 40)["top10_h"] - c["top10"]) < 1e-12
    assert abs(gf._spearman([1, 2, 3, 4], [10, 20, 30, 40]) - 1) < 1e-9
    gf.main(["rtscheap", "--dir", str(d), "--caps", "3", "--hold", "120", "--sl", "30", "--sl-delay", "2",
             "--rts", "0.35", "--max-top10", "1", "--max-top1", "1", "--busy-trades", "20"])
    out = capsys.readouterr().out
    for k in ("RTS CHEAP vs FULL", "== CAP 3.0", "(1) busy bands", "(2) gap", "spearman", "differ in 0 / 0",
              "(3) rts only", "best agreement", "(4) full gates", "FULL gate pass", "cheap only", "no backtest coin has"):
        assert k in out, k


def _th_tx(slot, bals, mint, keys):
    """bals: {acc: (owner, pre, post)} -> jsonParsed-like tx."""
    pre, post = [], []
    for acc, (o, a, b) in bals.items():
        i = keys.index(acc)
        pre.append({"accountIndex": i, "mint": mint, "owner": o, "uiTokenAmount": {"amount": str(int(a * 1e6)), "decimals": 6}})
        post.append({"accountIndex": i, "mint": mint, "owner": o, "uiTokenAmount": {"amount": str(int(b * 1e6)), "decimals": 6}})
    return {"slot": slot, "blockTime": slot, "meta": {"err": None, "preTokenBalances": pre, "postTokenBalances": post},
            "transaction": {"message": {"accountKeys": keys}}}


def test_truehold(tmp_path, capsys, monkeypatch):
    import importlib
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(gf.__file__)))
    th = importlib.import_module("truehold")
    rng = random.Random(81)
    d = tmp_path / "gf"
    d.mkdir()
    pools = [synth_pool(i, rng, i % 2 == 0) for i in range(200)]
    with open(d / "pools.jsonl", "w") as fh:
        for p in pools:
            fh.write(json.dumps(p) + "\n")
    monkeypatch.setattr(_sys, "argv", ["truehold", "plan", "--src", str(d), "--cap", "3", "--rts", "1"])
    th.main()
    out = capsys.readouterr().out
    assert "candidates" in out and "CREDIT ESTIMATE" in out
    # desc walk: newest first; a multi-buyer tx credits both buyers; a missed transfer shows as a gap
    mint, curve = "M", "C"
    keys = ["ca", "a1", "a2", "a3"]
    st = {"entry_slot": 100, "acc": {}, "n_tx": 0, "n_trade_tx": 0, "gaps": 0}
    th.absorb(st, _th_tx(90, {"ca": (curve, 900, 800), "a1": ("w1", 60, 110)}, mint, keys), mint, curve)
    th.absorb(st, _th_tx(50, {"ca": (curve, 1000, 900), "a1": ("w1", 0, 40), "a2": ("w2", 0, 60)}, mint, keys), mint, curve)
    th.absorb(st, _th_tx(120, {"a3": ("w3", 0, 5)}, mint, keys), mint, curve)     # after the entry: ignored
    h = dict(th.holders(st["acc"], curve))
    assert h == {"w1": 110, "w2": 60} and st["n_trade_tx"] == 2
    assert st["gaps"] == 1          # w1 had 60 before slot 90 but 40 after slot 50: a tx in between was missed
    # report from a hand-written result file
    cs = th.candidates(types_ns(src=str(d), cap=3.0, rts=1.0, fixed=0.004))
    assert cs
    out_dir = tmp_path / "th"
    out_dir.mkdir()
    for c in cs:
        rec = {"credits": 50, "n_tx": 10, "n_trade_tx": 8, "gaps": 0, "verified": 3, "verify_changed": 0,
               "curve_bal": c["curve_ata"], "curve_bal_saved": c["curve_ata"], "sold": 5e8, "tracked": 5e8,
               "top10": min(1.0, (c["f"].get("top10") or 0) + 0.05), "top1": c["f"].get("top1") or 0}
        (out_dir / (c["p"]["pool"] + ".json")).write_text(json.dumps(rec))
    monkeypatch.setattr(_sys, "argv", ["truehold", "report", "--src", str(d), "--out", str(out_dir), "--cap", "3",
                                       "--rts", "1"])
    th.main()
    out = capsys.readouterr().out
    for k in ("OLD vs NEW per coin", "RESULTS hold120 SL30", "RESULTS hold900 SL25 trail25", "*live*", "OLD ", "NEW "):
        assert k in out, k


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


def test_coinsigns(tmp_path, capsys):
    import importlib
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(gf.__file__)))
    cs = importlib.import_module("coinsigns")
    rng = random.Random(82)
    d = tmp_path / "gf"
    d.mkdir()
    with open(d / "pools.jsonl", "w") as fh:
        for i in range(200):
            fh.write(json.dumps(synth_pool(i, rng, i % 2 == 0)) + "\n")
    ride = tmp_path / "ride.jsonl"
    ride.write_text(json.dumps({"kind": "garm_ride_skip", "mint": "4FtqMINT", "curve": "CURVEX", "rem_sol": 1.96,
                                "rts": 0.361, "top10": 0.22, "top1": 0.03}) + "\n")
    rd = tmp_path / "rts"
    rd.mkdir()
    pos = {"w%d" % k: 3e6 * (k + 1) for k in range(40)}
    pos.update({"x1": -4e6, "x2": -1e5})
    w = {k: (3 if k.startswith("w1") else 1) for k in pos}
    (rd / "CURVEX.json").write_text(json.dumps({"curve": "CURVEX", "mint": "4FtqMINT", "pos": pos, "w": w,
                                                "trades": 300, "state": "ready"}))
    cs.main(["4Ftq", "--ride", str(ride), "--rts-dir", str(rd), "--src", str(d), "--caps", "3"])
    out = capsys.readouterr().out
    for k in ("COIN 4Ftq", "xfer_n 2", "neg_top_n 1", "STUDY SET", "ADDED by loosening", "COIN SIGNS"):
        assert k in out, k
