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
        return [x for x in self.txs if lte is None or x["blockTime"] <= lte][:limit]


def test_hel_daily_and_pull():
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
    assert "daily closes: Helius 1 pools, GeckoTerminal 3" in out


def test_same_or_missing_vault_never_prices_1():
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
    rec = hmsurv.hel_daily(hx, FakeH(txs), p, t0 + 5 * DAY, {})
    r = [x[4] / rec["c"][0][4] for x in rec["c"]]
    assert abs(r[1] - 4) < 0.01 and abs(r[3] - 16) < 0.05, r
