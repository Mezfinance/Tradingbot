"""hmsurv outcome-helius: daily closes from vault balances (fake Helius), pull -> 0, report reads Helius first."""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "handmade"))
import hmsurv  # noqa: E402

DAY = 86400
WSOL = "So11111111111111111111111111111111111111112"


def tx(t, pool, mint, tv, sv, tok, sol):
    return {"blockTime": t, "meta": {"err": None, "postTokenBalances": [
        {"accountIndex": 0, "owner": pool, "mint": mint, "uiTokenAmount": {"amount": str(int(tok * 1e6)), "decimals": 6}},
        {"accountIndex": 1, "owner": pool, "mint": WSOL, "uiTokenAmount": {"amount": str(int(sol * 1e9)), "decimals": 9}}]},
        "transaction": {"message": {"accountKeys": [tv, sv]}}}


class FakeH:
    def __init__(self, txs):
        self.txs = sorted(txs, key=lambda x: -x["blockTime"])
        self.calls = self.credits = self.r429 = 0
        self.debug = False

    def tx_at(self, pool, lte=None, desc=True, limit=5):
        self.calls += 1
        self.credits += 10
        xs = [x for x in self.txs if lte is None or x["blockTime"] <= lte]
        return (xs if desc else xs[::-1])[:limit]


def pool_acct(vaults):
    """Stand-in for the getAccountInfo read of the pool account: {pool: (token vault, quote vault, kind, mint)}."""
    return lambda hx, h, pool: vaults.get(pool)


def test_hel_daily_and_pull(monkeypatch):
    monkeypatch.setattr(hmsurv, "pool_account_vaults", pool_acct({}))  # account gone: export vaults used
    hx = hmsurv._hx()
    t0 = 1_760_000_000 // DAY * DAY + 3600
    p = {"pool": "P1", "token_mint": "M1", "token_vault": "TV", "sol_vault": "SV", "t0": t0}
    txs = []
    for k in range(0, 20):  # hourly-ish trades for 20 days, price doubles each day until day 5, pulled day 6
        for j in range(3):
            t = t0 + k * DAY + j * 3600
            if k < 6:
                g = 2 ** (min(k, 5) / 2)
                txs.append(tx(t, "P1", "M1", "TV", "SV", 1e6 / g, 50 * g))
            else:
                txs.append(tx(t, "P1", "M1", "TV", "SV", 1e6, 0.001))
    h = FakeH(txs)
    rec = hmsurv.hel_daily(hx, h, p, t0 + 30 * DAY, {})
    cs = rec["c"]
    assert rec["status"] == "ok"
    assert cs[0][0] == t0 // DAY * DAY
    r = [x[4] / cs[0][4] for x in cs]
    assert abs(r[1] - 2) < 0.01 and abs(r[5] - 32) < 0.1
    assert cs[-1][4] == 0 and len(cs) == 7


def test_report_prefers_helius(tmp_path):
    d = tmp_path
    t0 = 1_760_000_000
    pools = [{"pool": f"P{i}", "token_mint": "M", "t0": t0 + i * 600, "sol_at_decide": 30, "peak_sol": 40,
              "feat": {}} for i in range(4)]
    with gzip.open(d / "pools.jsonl.gz", "wt") as f:
        for p in pools:
            f.write(json.dumps(p) + "\n")
    with open(d / "chain.jsonl", "w") as f:
        for p in pools:
            f.write(json.dumps({"pool": p["pool"], "t_read": t0 + 20 * DAY, "state": "alive", "sol_now": 40}) + "\n")
    d0 = t0 // DAY * DAY
    gt = [[d0 + k * DAY, 1, 1, 1, 1.0, 9] for k in range(12)]
    hl = [[d0 + k * DAY, 1, 1, 1, float(1 + k), 0] for k in range(12)]
    with open(d / "outcomes.jsonl", "w") as f:
        for p in pools:
            f.write(json.dumps({"pool": p["pool"], "status": "ok", "c": gt}) + "\n")
    with open(d / "outcomes_hel.jsonl", "w") as f:
        f.write(json.dumps({"pool": "P0", "status": "ok", "c": hl}) + "\n")
    hmsurv.main(["report", "--dir", str(d)])
    out = open(d / "report.txt").read() if os.path.exists(d / "report.txt") else ""
    assert "daily closes: Helius 1 pools, GeckoTerminal 3 (of 4 GT)" in out


def test_same_or_missing_vault_never_prices_1(monkeypatch):
    """12-16 probe: every pool read px 1.0 (same / unresolved account on both sides): such vaults are rejected and
    the pool's own token + quote balances are used instead; lookup-table accounts resolve via loadedAddresses."""
    hx = hmsurv._hx()
    t0 = 1_760_000_000 // DAY * DAY + 3600
    p = {"pool": "P2", "token_mint": WSOL, "token_vault": "SV", "sol_vault": "SV", "t0": t0}
    txs = []
    for k in range(4):
        x = tx(t0 + k * DAY, "P2", "M2", "TV", "SV", 1e6 / (k + 1), 50 * (k + 1))
        x["transaction"]["message"]["accountKeys"] = ["PAYER"]  # vaults only in the lookup table
        x["meta"]["loadedAddresses"] = {"writable": ["TV", "SV"], "readonly": []}
        for i, b in enumerate(x["meta"]["postTokenBalances"]):
            b["accountIndex"] = i + 1
        txs.append(x)
    monkeypatch.setattr(hmsurv, "pool_account_vaults", pool_acct({}))
    assert hmsurv.hel_daily(hx, FakeH(txs), p, t0 + 5 * DAY, {})["status"] == "novault"  # never prices SV/SV
    monkeypatch.setattr(hmsurv, "pool_account_vaults", pool_acct({"P2": ("TV", "SV", "SOL", "M2")}))
    rec = hmsurv.hel_daily(hx, FakeH(txs), p, t0 + 5 * DAY, {})
    assert rec["vsrc"] == "pool account"
    r = [x[4] / rec["c"][0][4] for x in rec["c"]]
    assert abs(r[1] - 4) < 0.01 and abs(r[3] - 16) < 0.05, r


def test_pulled_on_day0_reads_dead_not_dust_path(monkeypatch):
    """12-16 debug: a pool pulled hours after creation, with stray txs later, read 4e-09 SOL / 0.006 tokens as its
    day-0 'reference' and priced a dust path. The opening reserves are the reference now: day 0 closes 0, t_dead set,
    and the pool-account vaults win over swapped / dust export columns."""
    hx = hmsurv._hx()
    t0 = 1_760_000_000 // DAY * DAY + 3600
    p = {"pool": "P3", "token_mint": "M3", "token_vault": "SV", "sol_vault": "TV", "t0": t0}  # export swapped
    txs = [tx(t0 + 60 * j, "P3", "M3", "TV", "SV", 1e6, 40 + j) for j in range(5)]
    txs += [tx(t0 + 3 * 3600 + 60 * j, "P3", "M3", "TV", "SV", 0.006, 4e-9) for j in range(4)]  # after the pull
    txs += [tx(t0 + 11 * DAY, "P3", "M3", "TV", "SV", 0.22, 2.5e-5)]  # stray tx days later
    monkeypatch.setattr(hmsurv, "pool_account_vaults", pool_acct({"P3": ("TV", "SV", "SOL", "M3")}))
    lines = []
    rec = hmsurv.hel_daily(hx, FakeH(txs), p, t0 + 20 * DAY, {}, log=lines.append)
    assert rec["status"] == "ok" and rec["c"] == [[t0 // DAY * DAY, 0.0, 0.0, 0.0, 0.0, 0]]
    assert rec["t_dead"] == t0 + 3 * 3600 + 180 and rec["q0"] == 44
    assert any("vaults from pool account" in ln for ln in lines) and any("DEAD" in ln for ln in lines)


def test_pool_account_vaults_layout(monkeypatch):
    """Pumpswap pool account: base mint 43, quote mint 75, base vault 139, quote vault 171; WSOL side = quote."""
    import base64
    import io
    hx = hmsurv._hx()
    keys = {o: bytes([o % 251 + 1]) * 32 for o in (11, 43, 75, 107, 139, 171)}
    alph = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = 0
    for ch in WSOL:
        n = n * 58 + alph.index(ch)
    wsol = n.to_bytes(32, "big")
    raw = bytearray(211)
    for o, b in keys.items():
        raw[o:o + 32] = b
    raw[75:107] = wsol  # quote = WSOL

    class H:
        url, lock, credits, calls = "https://x.invalid/", __import__("threading").Lock(), 0, 0

    def fake_open(req, timeout=0):
        return io.BytesIO(json.dumps({"result": {"value": {"owner": hmsurv.PUMPSWAP,
                                                            "data": [base64.b64encode(bytes(raw)).decode()]}}}).encode())
    monkeypatch.setattr(hmsurv.urllib.request, "urlopen", fake_open)
    tv, qv, kind, mint = hmsurv.pool_account_vaults(hx, H(), "POOL")
    assert (tv, qv, kind) == (hmsurv.b58(keys[139]), hmsurv.b58(keys[171]), "SOL") and mint == hmsurv.b58(keys[43])
    raw[43:75], raw[75:107] = wsol, keys[43]  # base = WSOL: token side swaps
    tv, qv, kind, mint = hmsurv.pool_account_vaults(hx, H(), "POOL")
    assert (tv, qv) == (hmsurv.b58(keys[171]), hmsurv.b58(keys[139])) and mint == hmsurv.b58(keys[43])


def test_survive_helius_reserve_check(tmp_path, monkeypatch):
    """Chain stage says both pools survived 24 h (death = last signature days later); the reserve read at
    creation + 24 h finds P5 drained (dead) and P6 alive; apply_surv drops P5 from the survivor set."""
    d = tmp_path
    t0 = 1_760_000_000
    pools = [{"pool": f"P{i}", "token_mint": f"M{i}", "t0": t0, "sol_at_decide": 30, "peak_sol": 60, "feat": {}}
             for i in (5, 6)]
    with gzip.open(d / "pools.jsonl.gz", "wt") as f:
        for p in pools:
            f.write(json.dumps(p) + "\n")
    with open(d / "chain.jsonl", "w") as f:
        f.write(json.dumps({"pool": "P5", "t_read": t0 + 20 * DAY, "state": "withdrawn", "death_ts": t0 + 5 * DAY}) + "\n")
        f.write(json.dumps({"pool": "P6", "t_read": t0 + 20 * DAY, "state": "alive"}) + "\n")
    txs = {"P5": [tx(t0 + 60, "P5", "M5", "T5", "S5", 1e6, 30), tx(t0 + 3600, "P5", "M5", "T5", "S5", 0.01, 4e-9),
                  tx(t0 + 5 * DAY, "P5", "M5", "T5", "S5", 0.2, 2e-5)],
           "P6": [tx(t0 + 60, "P6", "M6", "T6", "S6", 1e6, 30), tx(t0 + 20 * 3600, "P6", "M6", "T6", "S6", 5e5, 70)]}

    class H(FakeH):
        def __init__(self, rps, cap):
            super().__init__([])
            import threading
            self.lock = threading.Lock()

        def tx_at(self, pool, lte=None, desc=True, limit=5):
            self.txs = sorted(txs[pool], key=lambda x: -x["blockTime"])
            return FakeH.tx_at(self, pool, lte, desc, limit)
    hx = hmsurv._hx()
    monkeypatch.setattr(hx, "Hel", H)
    monkeypatch.setattr(hmsurv, "pool_account_vaults",
                        pool_acct({"P5": ("T5", "S5", "SOL", "M5"), "P6": ("T6", "S6", "SOL", "M6")}))
    hmsurv.main(["survive-helius", "--dir", str(d), "--workers", "1"])
    recs = {r["pool"]: r for r in hmsurv.read_jsonl(os.path.join(d, "surv_hel.jsonl"))}
    assert recs["P5"]["alive"] is False and recs["P5"]["t_tx"] == t0 + 3600 and recs["P6"]["alive"] is True
    chain = {r["pool"]: r for r in hmsurv.read_jsonl(os.path.join(d, "chain.jsonl"))}
    assert hmsurv.apply_surv(chain, str(d)) == 1
    assert [p["pool"] for p in hmsurv.survivors(pools, chain, 24)] == ["P6"]


def test_survive_check_flags_gt_volume(tmp_path, capsys):
    d = tmp_path
    t0 = 1_760_000_000
    with gzip.open(d / "pools.jsonl.gz", "wt") as f:
        for i in (1, 2):
            f.write(json.dumps({"pool": f"Q{i}", "t0": t0}) + "\n")
    with open(d / "surv_hel.jsonl", "w") as f:
        f.write(json.dumps({"pool": "Q1", "status": "ok", "alive": False, "q": 1e-9, "ref": 40, "t_tx": t0 + 7200}) + "\n")
        f.write(json.dumps({"pool": "Q2", "status": "ok", "alive": False, "q": 0.5, "ref": 40, "t_tx": t0 + 3600}) + "\n")
    d0 = t0 // DAY * DAY
    with open(d / "outcomes.jsonl", "w") as f:
        f.write(json.dumps({"pool": "Q2", "status": "ok", "c": [[d0 + k * DAY, 1, 1, 1, 1, 5000] for k in range(5)]}) + "\n")
    hmsurv.main(["survive-check", "--dir", str(d)])
    out = capsys.readouterr().out
    assert "1 still show" in out and "Q2" in out and "ok/dead 2" in out


def test_survive_curve_and_report(tmp_path, monkeypatch, capsys):
    """Three pools: A pulled at ~50 min, B pulled at ~5 h, C alive all week and doubling by day 1. Survival by age,
    pull timing and the buy-at-age payoff come out of the reads; a dead pool stops after its dead read."""
    d = tmp_path
    t0 = 1_760_000_000
    names = ["A", "B", "C"]
    with gzip.open(d / "pools.jsonl.gz", "wt") as f:
        for n in names:
            f.write(json.dumps({"pool": n, "t0": t0, "sol_at_decide": 30, "peak_sol": 30}) + "\n")
        f.write(json.dumps({"pool": "D", "t0": t0, "status": "done", "pulled_ts": t0 + 100}) + "\n")
    mk = lambda n, t, tok, sol: tx(t0 + t, n, "M" + n, "T" + n, "S" + n, tok, sol)
    txs = {"A": [mk("A", 2, 1e6, 30), mk("A", 600, 9e5, 33), mk("A", 3000, 1e3, 0.01)],
           "B": [mk("B", 2, 1e6, 30), mk("B", 3 * 3600, 8e5, 37), mk("B", 5 * 3600, 2e3, 0.02)],
           "C": [mk("C", 2, 1e6, 30)] + [mk("C", k * 1800, 1e6 / (1 + k / 48) ** .5, 30 * (1 + k / 48) ** .5)
                                         for k in range(1, 400)]}

    class H(FakeH):
        def __init__(self, rps, cap):
            super().__init__([])
            import threading
            self.lock = threading.Lock()

        def tx_at(self, pool, lte=None, desc=True, limit=5):
            self.txs = sorted(txs[pool], key=lambda x: -x["blockTime"])
            return FakeH.tx_at(self, pool, lte, desc, limit)
    hx = hmsurv._hx()
    monkeypatch.setattr(hx, "Hel", H)
    monkeypatch.setattr(hmsurv, "pool_account_vaults",
                        pool_acct({n: ("T" + n, "S" + n, "SOL", "M" + n) for n in names}))
    hmsurv.main(["survive-curve", "--dir", str(d), "--workers", "1"])
    recs = {r["pool"]: r for r in hmsurv.read_jsonl(os.path.join(d, "surv_curve.jsonl"))}
    assert recs["A"]["dead_age"] == 60 and recs["A"]["reads"][-1][0] == 60
    assert recs["B"]["dead_age"] == 360 and recs["C"]["dead_age"] is None
    assert recs["D"]["src"] == "scorer" and recs["D"]["dead_age"] == 2  # no Helius call for scorer pulls
    c = {x[0]: x[2] for x in recs["C"]["reads"]}
    assert abs(c[1440] / c[0] - 2) < 0.05
    capsys.readouterr()
    hmsurv.main(["curve-report", "--dir", str(d)])
    out = capsys.readouterr().out
    assert "random sample" in out and "WHEN PULLS HAPPEN" in out and "BUY EVERY POOL ALIVE" in out
    assert "WHO IS ALIVE AT 24 H (random sample: 1 pools)" in out and "RANDOM SAMPLE ONLY" in out
    row = next(ln for ln in out.split("exit at 7 d, any liquidity")[1].splitlines() if ln.strip().startswith("6 h"))
    assert row.split()[2] == "1" and "+527.2%" in row  # C alone alive at 6 h: 6.4x by day 7, fee 2%
    line = next(ln for ln in out.splitlines() if ln.strip().startswith("2 h ") and "%" in ln)
    assert "50.00%" in line  # D dead by 2 min, A by 1 h; B and C alive at 2 h
    assert "pulled by 120 s:       1  100.0%" in out


def test_outcome_helius_fetches_only_read_alive(tmp_path, monkeypatch, capsys):
    """12-16: outcome-helius set out to fetch 6,253 pools (~1.5M credits) for ~219 real survivors: pools the
    reserve check never read (no record / novault / error) stayed chain survivors. Now only pools read alive."""
    d = tmp_path
    t0 = 1_760_000_000
    names = ["A1", "A2", "D1", "NV", "ER", "NR"]
    pools = [{"pool": n, "token_mint": "M" + n, "token_vault": "T", "sol_vault": "S", "t0": t0} for n in names]
    with gzip.open(d / "pools.jsonl.gz", "wt") as f:
        for p in pools:
            f.write(json.dumps(p) + "\n")
    with open(d / "chain.jsonl", "w") as f:
        for n in names:
            f.write(json.dumps({"pool": n, "t_read": t0 + 20 * DAY, "state": "alive"}) + "\n")
    with open(d / "surv_hel.jsonl", "w") as f:
        f.write(json.dumps({"pool": "A1", "status": "ok", "alive": True}) + "\n")
        f.write(json.dumps({"pool": "A2", "status": "ok", "alive": True}) + "\n")
        f.write(json.dumps({"pool": "D1", "status": "ok", "alive": False, "t_tx": t0 + 3600}) + "\n")
        f.write(json.dumps({"pool": "NV", "status": "novault"}) + "\n")
        f.write(json.dumps({"pool": "ER", "status": "error"}) + "\n")
    seen = []
    hx = hmsurv._hx()

    class H(FakeH):
        def __init__(self, rps, cap):
            super().__init__([])
    monkeypatch.setattr(hx, "Hel", H)
    monkeypatch.setattr(hx, "sol_usd_daily", lambda: {})
    monkeypatch.setattr(hmsurv, "hel_daily", lambda hx, h, p, now, sol, log=None: seen.append(p["pool"]) or
                        {"status": "empty", "c": []})
    hmsurv.main(["outcome-helius", "--dir", str(d), "--workers", "1"])
    out = capsys.readouterr().out
    assert sorted(seen) == ["A1", "A2"]
    assert "read alive at 24 h by survive-helius 2" in out and "credit cap 100,000" in out
    seen.clear()
    os.remove(d / "outcomes_hel.jsonl")
    hmsurv.main(["outcome-helius", "--dir", str(d), "--workers", "1", "--all-survivors"])
    assert sorted(seen) == ["A1", "A2", "ER", "NR", "NV"]


def test_curve_pages_back_and_unseen_counts_dead(tmp_path, monkeypatch, capsys):
    """12-16: 66 of 71 'alive at 24 h' had no readable tx at the later ages (the 5 newest txs all failed). The
    reader now pages back; ages still unread count dead unless the pool is confirmed alive."""
    d = tmp_path
    t0 = 1_760_000_000
    with gzip.open(d / "pools.jsonl.gz", "wt") as f:
        for n in ("E", "F"):
            f.write(json.dumps({"pool": n, "t0": t0, "sol_at_decide": 30, "peak_sol": 30}) + "\n")
    mk = lambda n, t, tok, sol: tx(t0 + t, n, "M" + n, "T" + n, "S" + n, tok, sol)

    def bad(n, t):
        x = mk(n, t, 1e6, 30)
        x["meta"]["err"] = {"InstructionError": 1}
        return x
    # E: good txs to 50 min, then 8 failed txs around 2 h: paging finds the 50 min read again (alive, quiet)
    # F: good txs to 50 min, then 60 failed txs: deeper than 4 extra pages -> unread from 2 h on
    txs = {"E": [mk("E", 2, 1e6, 30), mk("E", 3000, 1e6, 31)] + [bad("E", 7000 + i) for i in range(8)],
           "F": [mk("F", 2, 1e6, 30), mk("F", 3000, 1e6, 31)] + [bad("F", 7000 + i) for i in range(60)]}

    class H(FakeH):
        def __init__(self, rps, cap):
            super().__init__([])
            import threading
            self.lock = threading.Lock()

        def tx_at(self, pool, lte=None, desc=True, limit=5):
            self.txs = sorted(txs[pool], key=lambda x: -x["blockTime"])
            return FakeH.tx_at(self, pool, lte, desc, limit)
    hx = hmsurv._hx()
    monkeypatch.setattr(hx, "Hel", H)
    monkeypatch.setattr(hmsurv, "pool_account_vaults",
                        pool_acct({n: ("T" + n, "S" + n, "SOL", "M" + n) for n in ("E", "F")}))
    hmsurv.main(["survive-curve", "--dir", str(d), "--workers", "1"])
    recs = {r["pool"]: r for r in hmsurv.read_jsonl(os.path.join(d, "surv_curve.jsonl"))}
    assert recs["E"]["unread"] == [] and recs["E"]["reads"][-1][0] == 10080
    assert recs["F"]["unread"][0] == 120 and recs["F"]["dead_age"] is None
    with open(d / "chain.jsonl", "w") as f:
        for n in ("E", "F"):
            f.write(json.dumps({"pool": n, "state": "drained", "death_ts": t0 + 9 * DAY}) + "\n")
    capsys.readouterr()
    hmsurv.main(["curve-report", "--dir", str(d)])
    out = capsys.readouterr().out
    assert "1 random-sample pools have ages with no readable tx; 1 of them" in out
    line = next(ln for ln in out.splitlines() if ln.strip().startswith("2 h ") and "%" in ln)
    assert "50.00%" in line  # F dead from 2 h on
    hmsurv.main(["curve-report", "--dir", str(d), "--unseen", "alive"])
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.strip().startswith("2 h ") and "%" in ln)
    assert "100.00%" in line


def test_report_unverified_dead_and_dump(tmp_path, capsys):
    """12-16: the report's '1 day 11.61%' counted pools the reserve check never read; they now count dead before
    24 h when surv_hel.jsonl exists. --dump prints one pool's closes, source and same-mint siblings."""
    d = tmp_path
    t0 = 1_760_000_000
    pools = [{"pool": f"P{i}", "token_mint": "MSAME" if i < 2 else f"M{i}", "t0": t0 + i * 600, "sol_at_decide": 30,
              "peak_sol": 30, "feat": {}} for i in range(4)]
    with gzip.open(d / "pools.jsonl.gz", "wt") as f:
        for p in pools:
            f.write(json.dumps(p) + "\n")
    with open(d / "chain.jsonl", "w") as f:
        for p in pools:
            f.write(json.dumps({"pool": p["pool"], "t_read": t0 + 20 * DAY, "state": "alive", "sol_now": 40}) + "\n")
    with open(d / "surv_hel.jsonl", "w") as f:
        f.write(json.dumps({"pool": "P0", "status": "ok", "alive": True}) + "\n")
        f.write(json.dumps({"pool": "P1", "status": "ok", "alive": True}) + "\n")
        f.write(json.dumps({"pool": "P2", "status": "novault"}) + "\n")
    d0 = t0 // DAY * DAY
    with open(d / "outcomes.jsonl", "w") as f:
        for p in pools:
            f.write(json.dumps({"pool": p["pool"], "status": "ok",
                                "c": [[d0 + k * DAY, 1, 1, 1, float(1 + k), 9] for k in range(12)]}) + "\n")
    hmsurv.main(["report", "--dir", str(d)])
    out = capsys.readouterr().out
    assert "1 day 50.00% (2/4)" in out and "2 chain survivors the reserve check never read alive" in out
    assert "share a token mint" in out
    hmsurv.main(["report", "--dir", str(d), "--dump", "P1"])
    out = capsys.readouterr().out
    assert "DUMP P1" in out and "other pools with this mint: 1 ['P0']" in out and "GeckoTerminal" in out


def _pool_raw(lp_mint_bytes, lp_supply):
    raw = bytearray(240)
    raw[43:75] = bytes([7]) * 32                                  # base mint
    raw[75:107] = hmsurv_b58dec(WSOL)                             # quote = WSOL
    raw[107:139] = lp_mint_bytes
    raw[203:211] = int(lp_supply).to_bytes(8, "little")
    import base64
    return base64.b64encode(bytes(raw)).decode()


def hmsurv_b58dec(s):
    alpha = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = 0
    for c in s:
        n = n * 58 + alpha.index(c)
    return n.to_bytes(32, "big")


def test_lpburn_and_report(tmp_path, capsys):
    m1, m2, m3 = bytes([1]) * 32, bytes([2]) * 32, bytes([3]) * 32
    raws = {"P1": _pool_raw(m1, 1000), "P2": _pool_raw(m2, 1000), "P3": _pool_raw(m3, 0)}
    sup = {hmsurv.b58(m1): 0, hmsurv.b58(m2): 1000, hmsurv.b58(m3): 0}

    def rpc(method, params):
        if params[1]["encoding"] == "base64":
            return {"value": [{"owner": hmsurv.PUMPSWAP, "data": [raws[p], "base64"]} if p in raws else None
                              for p in params[0]]}
        return {"value": [{"data": {"parsed": {"info": {"supply": str(sup[m])}}}} for m in params[0]]}
    got = hmsurv.lp_read(rpc, [("P1", None), ("P2", None), ("P3", None), ("P4", None)])
    assert got["P1"]["burned"] == 1.0 and got["P2"]["burned"] == 0.0
    assert got["P3"]["burned"] is None and got["P4"]["state"] == "closed"
    d = tmp_path
    with gzip.open(d / "pools.jsonl.gz", "wt") as fh:
        for p in ("P1", "P2", "P3", "P4"):
            fh.write(json.dumps({"pool": p, "t0": 1000, "sol_at_decide": 30}) + "\n")
    (d / "lpburn.jsonl").write_text("\n".join(json.dumps(r) for r in got.values()) + "\n")
    (d / "chain.jsonl").write_text(json.dumps({"pool": "P1", "state": "alive", "t_read": 9e9}) + "\n")
    (d / "surv_hel.jsonl").write_text(json.dumps({"pool": "P1", "status": "ok", "alive": True}) + "\n")
    hmsurv.main(["lp-report", "--dir", str(d)])
    out = capsys.readouterr().out
    line = [ln for ln in out.splitlines() if ln.startswith("burned >= 95%")][0]
    assert " 1 " in line and "100.0%" in line
