"""Vault mode (shortbook/vault.py + vault sizing in shortbook/live.py). Offline only: fake chain and fake Bybit."""
import pytest
from shortbook.config import Config
from shortbook.live import LiveBook, LiveError, LIVE_CONFIRM
from shortbook.store import Store
from shortbook import vault as V

REAL = {"SB_VAULT_CONFIRM": V.VAULT_CONFIRM, "VAULT_REPORTER_KEY": "0x" + "11" * 32, "VAULT_OPERATOR_KEY": "0x" + "22" * 32}
VAULT = "0x" + "ab" * 20
DEPOSIT = "0x" + "cd" * 20
U = V.USDC


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeChain:
    """Holds the vault's accounting the way MZFStrategyVault does (one depositor, price 1, no fees)."""
    def __init__(self, clock, idle=0, nav=0, out=0, inn=0, queued=0, qhead=0, qlen=0):
        self.clock = clock
        self.v = dict(accountedIdle=idle, offchainNav=nav, inTransitOut=out, inTransitIn=inn, navAsOf=0,
                      queued=queued, queueHead=qhead, queueLength=qlen, maxNavAge=900)
        self.sent = []

    def state(self):
        v = self.v
        free = max(0, v["accountedIdle"] - v["queued"])
        st = {"accountedIdle": v["accountedIdle"], "offchainNav": v["offchainNav"], "inTransitOut": v["inTransitOut"],
              "inTransitIn": v["inTransitIn"], "navAsOf": v["navAsOf"], "queuedAssets": v["queued"], "freeIdle": free,
              "queueHead": v["queueHead"], "queueLength": v["queueLength"], "maxNavAge": v["maxNavAge"],
              "totalAssets": v["accountedIdle"] + v["offchainNav"] + v["inTransitOut"] + v["inTransitIn"]}
        st["usd"] = {k: st[k] / U for k in ("accountedIdle", "offchainNav", "inTransitOut", "inTransitIn", "totalAssets",
                                            "queuedAssets", "freeIdle")}
        return st

    def block_ts(self):
        return int(self.clock()) + 5

    def can(self, name, *args, frm):
        return name == "settle" and self.v["queued"] and self.v["accountedIdle"] >= self.v["queued"]

    def send(self, key, name, *args):
        self.sent.append((key, name, args))
        v = self.v
        if name == "reportNav":
            nav, landed, inbound, asof = args
            assert landed <= v["inTransitOut"] and asof > v["navAsOf"]
            v["inTransitOut"] -= landed
            v["inTransitIn"] += inbound
            v["offchainNav"], v["navAsOf"] = nav, asof
        elif name == "settle":
            v["accountedIdle"] -= v["queued"]
            v["queued"] = 0
            v["queueHead"] = v["queueLength"]
        elif name == "sendToVenue":
            venue, amt = args
            assert venue == DEPOSIT and amt <= max(0, v["accountedIdle"] - v["queued"])
            v["accountedIdle"] -= amt
            v["inTransitOut"] += amt
        return f"0xtx{len(self.sent)}"


class FakeBybit:
    def __init__(self, equity=1000.0, fund=None, shorts=(), usdc=0.0, usdt=0.0):
        self.eq, self.fund = equity, dict(fund or {})
        self._shorts, self.usdc, self.usdt = list(shorts), usdc, usdt
        self.deps, self.calls = [], []

    def equity(self):
        return self.eq

    def fund_balances(self):
        return dict(self.fund)

    def shorts(self):
        return list(self._shorts)

    def deposits(self, coin="USDC"):
        return list(self.deps)

    def transferable(self, coin):
        return self.usdc if coin == "USDC" else self.usdt

    def buy_usdc(self, usdt):
        self.calls.append(("buy_usdc", usdt))
        self.usdt -= usdt
        self.usdc += usdt / 1.001

    def to_fund(self, coin, amount):
        self.calls.append(("to_fund", coin, amount))

    def transfer(self, frm, to, coin, amount):
        self.calls.append(("transfer", frm, to, coin, amount))

    def withdraw(self, amount, address, chain):
        self.calls.append(("withdraw", amount, address, chain))
        return "W1"


def cfg(**kw):
    base = dict(db_path=":memory:", vault=1, vault_address=VAULT, vault_deposit_address=DEPOSIT, live=1)
    base.update(kw)
    return Config(**base)


def sync(clock, chain, bybit, env=REAL, wd=True, **kw):
    s = Store(":memory:")
    vs = V.VaultSync(cfg(**kw), s, env=env, chain=chain, bybit=bybit, bybit_wd=bybit if wd else None, now=clock)
    return vs, s


# ---------------------------------------------------------------- pieces
def test_selectors_match_the_contract_signatures():
    eu = pytest.importorskip("eth_utils")
    sigs = {"reportNav": "reportNav(uint256,uint256,uint256,uint64)", "sendToVenue": "sendToVenue(address,uint256)",
            "settle": "settle(uint256)", "accountedIdle": "accountedIdle()", "offchainNav": "offchainNav()",
            "inTransitOut": "inTransitOut()", "inTransitIn": "inTransitIn()", "navAsOf": "navAsOf()",
            "totalAssets": "totalAssets()", "queuedAssets": "queuedAssets()", "freeIdle": "freeIdle()",
            "queueHead": "queueHead()", "queueLength": "queueLength()", "maxNavAge": "maxNavAge()"}
    assert set(sigs) == set(V.SEL)
    for k, sig in sigs.items():
        assert eu.keccak(text=sig).hex().removeprefix("0x")[:8] == V.SEL[k], k


def test_enc_and_units():
    assert V.enc(1) == "0" * 63 + "1"
    assert V.enc(DEPOSIT, 5) == "0" * 24 + "cd" * 20 + "0" * 63 + "5"
    with pytest.raises(ValueError):
        V.enc(-1)
    assert V.to_units(1.2345678) == 1_234_567 and V.to_units(-3) == 0


def test_close_cost_and_conservative_nav():
    # $1,000 short marked at 1.00, ask 1.01, turnover $10M: spread $10, fee 0.055%, impact 0.1*sqrt(1e-4) = 0.1%
    c = V.close_cost(1000, 1.0, 1.01, 10_000_000, 0.00055, 0.10)
    assert abs(c - (10 + 1000 * (0.00055 + 0.001))) < 1e-9
    assert V.close_cost(1000, 1.0, 0.99, 0, 0.0, 0.10) == 50.0          # no turnover: impact capped at 5%, ask below mark ignored
    nav, cost = V.conservative_nav(5000, 200, [dict(size=1000, mark=1.0, ask=1.01, turnover24=10_000_000)], 0.00055, 0.10)
    assert abs(cost - c) < 1e-9 and abs(nav - (5200 - c)) < 1e-9


def test_sizing_nav_goes_stale():
    s = Store(":memory:")
    assert V.sizing_nav(s, 600, now=1000) is None
    s.put("vault_last", {"ts": 1000, "sizing_nav": 123.0})
    assert V.sizing_nav(s, 600, now=1500) == 123.0
    assert V.sizing_nav(s, 600, now=1700) is None


# ---------------------------------------------------------------- passes
def test_dry_pass_sends_nothing_and_computes_sizing():
    c = Clock()
    ch = FakeChain(c, idle=50_000 * U, nav=0, out=0)
    bb = FakeBybit(equity=100_000.0, fund={"USDC": 0.0})
    vs, s = sync(c, ch, bb, env={})
    out = vs.sync()
    assert vs.mode == "dry" and ch.sent == [] and bb.calls == []
    assert out["report"]["nav"] == 100_000.0 and out["sizing_nav"] == 150_000.0
    assert any("would send $50,000.00" in n for n in out["notes"])
    assert s.get("vault_last")["sizing_nav"] == 150_000.0


def test_skips_without_address_or_keys():
    c = Clock()
    s = Store(":memory:")
    vs = V.VaultSync(Config(db_path=":memory:", vault=1), s, env={}, now=c)
    assert vs.sync()["skipped"] and V.sizing_nav(s, 600, now=c.t) is None


def test_real_pass_reports_then_sends_free_idle_and_books_landing():
    c = Clock()
    ch = FakeChain(c, idle=10_000 * U)
    bb = FakeBybit(equity=0.0)
    vs, s = sync(c, ch, bb)
    out = vs.sync()
    names = [x[1] for x in ch.sent]
    assert names == ["reportNav", "sendToVenue"]
    assert ch.sent[1][2] == (DEPOSIT, 10_000 * U) and ch.v["inTransitOut"] == 10_000 * U
    assert out["sent_to_venue"] == 10_000.0 and out["sizing_nav"] == 10_000.0
    assert [m["status"] for m in vs.moves()] == ["sent"]
    # Bybit credits it to the funding wallet; the next pass marks it landed and sweeps it into trading
    c.t += 300
    bb.fund = {"USDC": 10_000.0}
    bb.deps = [{"txID": "0xTX2", "status": 3}]
    out = vs.sync()
    rep = ch.sent[2]
    assert rep[1] == "reportNav" and rep[2][0] == 10_000 * U and rep[2][1] == 10_000 * U   # nav, landedOut
    assert ch.v["inTransitOut"] == 0 and vs.moves()[0]["status"] == "landed"
    assert ("transfer", "FUND", "UNIFIED", "USDC", 10_000.0) in bb.calls
    assert out["sizing_nav"] == 10_000.0


def test_credit_seen_only_by_the_deposit_read_keeps_nav_low():
    """Landed is read after the balances: if Bybit credits between the reads the report is low, never double."""
    c = Clock()
    ch = FakeChain(c, out=5_000 * U)
    bb = FakeBybit(equity=0.0, fund={"USDC": 0.0})        # balances read before the credit
    vs, s = sync(c, ch, bb)
    s.x("INSERT INTO vault_moves (kind, ref, amount, status, ts) VALUES ('out', '0xabc', 5000, 'sent', 0)")
    bb.deps = [{"txID": "0xABC", "status": 3}]            # deposit record already shows it
    out = vs.sync()
    assert out["report"]["nav"] == 0 and out["report"]["landed_out"] == 5000
    assert ch.state()["usd"]["totalAssets"] == 0.0         # under-reported by 5k for one pass; next pass sees it


def test_queued_exit_pulls_free_usdc_converts_usdt_and_settles_later():
    c = Clock()
    ch = FakeChain(c, idle=0, nav=20_000 * U, queued=3_000 * U, qhead=0, qlen=1)
    bb = FakeBybit(equity=20_000.0, usdc=1_000.0, usdt=5_000.0)
    vs, s = sync(c, ch, bb)
    out = vs.sync()
    kinds = [x[0] for x in bb.calls]
    assert kinds[:3] == ["buy_usdc", "to_fund", "withdraw"]
    amt = bb.calls[2][1]
    assert amt == 3_001.0 and bb.calls[2][2:] == (VAULT, "BASE")
    rep = ch.sent[0][2]
    assert rep[2] == 3_001 * U and rep[0] == V.to_units(20_000 - 3_001 - 1.0)   # inbound off the NAV, plus the fee
    assert ch.v["inTransitIn"] == 3_001 * U
    assert "settle" not in [x[1] for x in ch.sent]           # cash not landed yet
    # next pass: no second withdrawal while the first is in transit
    c.t += 300
    bb.calls.clear()
    vs.sync()
    assert not any(k[0] == "withdraw" for k in bb.calls)
    # it lands and is claimed: settle runs
    ch.v["accountedIdle"], ch.v["inTransitIn"] = 3_001 * U, 0
    c.t += 300
    vs.sync()
    assert "settle" in [x[1] for x in ch.sent] and ch.v["queued"] == 0
    assert [m["status"] for m in vs.moves("kind='in'")] == ["landed"]


def test_pull_failure_still_reports():
    c = Clock()
    ch = FakeChain(c, nav=1_000 * U, queued=500 * U, qlen=1)
    bb = FakeBybit(equity=1_000.0)
    vs, s = sync(c, ch, bb, wd=False)
    out = vs.sync()
    assert [x[1] for x in ch.sent] == ["reportNav"] and any("pull failed" in n for n in out["notes"])


def test_real_without_reporter_key_raises():
    c = Clock()
    vs, s = sync(c, FakeChain(c), FakeBybit(), env={"SB_VAULT_CONFIRM": V.VAULT_CONFIRM})
    with pytest.raises(LiveError):
        vs.sync()


# ---------------------------------------------------------------- live mirror sizing in vault mode
class FakeVenue:
    def __init__(self, px=2.0):
        self.px, self.opens = px, []

    def equity(self):
        raise AssertionError("vault mode must not size off exchange equity")

    def open_short(self, symbol, usd, link):
        self.opens.append((symbol, usd))
        return {"status": "Filled", "qty": usd / self.px, "units": usd / self.px, "px": self.px, "fee": 0.0}


def paper(store, pid, base, entry_ts, perps):
    import json
    store.x("INSERT INTO listings (id, venue, base, symbol, status, data) VALUES (?, 'upbit', ?, ?, 'entered', ?)",
            (pid, base, "KRW-" + base, json.dumps({"perps": perps})))
    store.x("INSERT INTO positions (id, listing_id, group_name, base, venue, symbol, mult, size_usd, entry_px, entry_ts,"
            " due_ts, fees_usd, status) VALUES (?, ?, 'B upbit', ?, 'bybit', ?, 1, 100000, 1, ?, ?, 0, 'open')",
            (pid, pid, base, base + "USDT", entry_ts, entry_ts + 7 * 86400))


def test_live_vault_sizing_bybit_only_no_dollar_cap_oi_cap_and_stale_guard():
    c = Clock()
    s = Store(":memory:")
    by, gate = FakeVenue(), FakeVenue()
    lb = LiveBook(cfg(), s, venues={"bybit": by, "gate": gate}, env={"SB_LIVE_CONFIRM": LIVE_CONFIRM}, now=c, arm=True)
    assert lb.vault_mode and sorted(lb.venues) == ["bybit"]
    c.t += 10
    paper(s, 1, "AAA", c.t - 5, {"bybit": {"symbol": "AAAUSDT", "price": 2.0, "oi_usd": 50_000_000}})
    lb.sync()                                               # no vault pass yet: no NAV, nothing opened
    assert by.opens == [] and lb.rows() == []
    s.put("vault_last", {"ts": c.t, "sizing_nav": 300_000.0})
    lb.sync()
    assert by.opens == [("AAAUSDT", 30_000.0)]              # 10% of $300k, no $150 cap
    paper(s, 2, "BBB", c.t - 5, {"bybit": {"symbol": "BBBUSDT", "price": 2.0, "oi_usd": 1_000_000}})
    paper(s, 3, "CCC", c.t - 5, {"gate": {"symbol": "CCC_USDT", "price": 2.0, "oi_usd": 9e9}})
    lb.sync()
    assert by.opens[-1] == ("BBBUSDT", 20_000.0)             # 2% of $1M Bybit OI
    rows = {r["base"]: r for r in lb.rows()}
    assert rows["CCC"]["status"] == "skipped" and gate.opens == []
    c.t += 2 * 300 + 1                                      # vault pass older than two report intervals
    paper(s, 4, "DDD", c.t - 5, {"bybit": {"symbol": "DDDUSDT", "price": 2.0, "oi_usd": 50_000_000}})
    lb.sync()
    assert "DDD" not in {r["base"] for r in lb.rows()} and not lb.halted()


def test_live_vault_small_nav_opens_nothing_without_halting():
    c = Clock()
    s = Store(":memory:")
    by = FakeVenue()
    lb = LiveBook(cfg(), s, venues={"bybit": by}, env={"SB_LIVE_CONFIRM": LIVE_CONFIRM}, now=c, arm=True)
    s.put("vault_last", {"ts": c.t, "sizing_nav": 0.0})
    c.t += 1
    paper(s, 1, "AAA", c.t - 1, {"bybit": {"symbol": "AAAUSDT", "price": 2.0, "oi_usd": 5e7}})
    lb.sync()
    assert by.opens == [] and not lb.halted()


def test_extra_books_never_run_the_vault():
    from shortbook.config import book_env
    e = book_env({"SB_VAULT": "1", "SB_VAULT_CONFIRM": V.VAULT_CONFIRM}, "r3")
    assert e["SB_VAULT"] == "0" and "SB_VAULT_CONFIRM" not in e


def test_chain_reads_and_signed_send_over_json_rpc():
    pytest.importorskip("eth_account")
    import json, httpx
    calls = []

    def handler(req):
        d = json.loads(req.content)
        calls.append(d)
        m, p = d["method"], d["params"]
        res = {"eth_call": "0x" + f"{7 * U:064x}", "eth_getTransactionCount": "0x3",
               "eth_getBlockByNumber": {"baseFeePerGas": "0x10", "timestamp": "0x64"},
               "eth_maxPriorityFeePerGas": "0x1", "eth_estimateGas": "0x5208", "eth_sendRawTransaction": "0xhash",
               "eth_getTransactionReceipt": {"status": "0x1"}}[m]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": d["id"], "result": res})

    ch = V.Chain("http://rpc", VAULT, 8453, client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    st = ch.state()
    assert st["usd"]["totalAssets"] == 7.0 and ch.block_ts() == 100
    key = "0x" + "11" * 32
    assert ch.send(key, "reportNav", 5 * U, 0, 0, 99) == "0xhash"
    raw = [c for c in calls if c["method"] == "eth_sendRawTransaction"][0]["params"][0]
    from eth_account import Account
    from eth_account.typed_transactions import TypedTransaction
    from hexbytes import HexBytes
    tx = TypedTransaction.from_bytes(HexBytes(raw)).as_dict()
    assert tx["chainId"] == 8453 and tx["nonce"] == 3 and bytes(tx["to"]).hex() == "ab" * 20
    assert bytes(tx["data"]).hex().startswith(V.SEL["reportNav"])
    assert tx["gas"] == int(0x5208 * 1.3) + 10_000 and tx["maxFeePerGas"] == 2 * 16 + 1
    assert Account.recover_transaction(raw) == V.address_of(key)
