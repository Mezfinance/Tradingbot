"""grad_rts: live round_trip_share from paged curve history (12-19)."""
from __future__ import annotations

import importlib.util
import os
import types

from tradingbot import grad_rts as grts
from tradingbot import grad_arm as ga

CURVE, MINT = "Curve1111111111111111111111111111111111111", "Mint11111111111111111111111111111111111pump"


def _tx(slot, sig, wallet, buy, ata_before, size=1_000_000.0):
    """jsonParsed-shaped curve trade: a buy moves `size` tokens curve -> wallet and SOL in; a sell the reverse."""
    d = -size if buy else size
    sol = 1_000_000 if buy else -1_000_000
    return {"slot": slot, "blockTime": 1_700_000_000 + slot,
            "transaction": {"signatures": [sig], "message": {"accountKeys": [{"pubkey": wallet}, {"pubkey": CURVE}],
                                                             "instructions": []}},
            "meta": {"err": None, "preBalances": [10 ** 10, 10 ** 9], "postBalances": [10 ** 10 - sol, 10 ** 9 + sol],
                     "innerInstructions": [],
                     "preTokenBalances": [
                         {"owner": CURVE, "mint": MINT, "uiTokenAmount": {"amount": str(int(ata_before * 1e6)), "decimals": 6}},
                         {"owner": wallet, "mint": MINT, "uiTokenAmount": {"amount": str(int(5e6 * 1e6)), "decimals": 6}}],
                     "postTokenBalances": [
                         {"owner": CURVE, "mint": MINT, "uiTokenAmount": {"amount": str(int((ata_before + d) * 1e6)), "decimals": 6}},
                         {"owner": wallet, "mint": MINT, "uiTokenAmount": {"amount": str(int((5e6 - d) * 1e6)), "decimals": 6}}]}}


def _history():
    # wallets A..F; A, B round-trip, C buys twice, D sells only (bought before? no: sell only), E/F buy
    plan = [("A", 1), ("B", 1), ("C", 1), ("A", 0), ("D", 0), ("E", 1), ("B", 0), ("C", 1), ("F", 1), ("A", 1)]
    txs, ata = [], 700e6
    for i, (w, b) in enumerate(plan):
        txs.append(_tx(100 + i * 10, "sig%d" % i, "W" + w * 30, b, ata))
        ata += -1e6 if b else 1e6
    return txs


class FakeRPC:
    def __init__(self, txs, now):
        self.txs, self.now, self.calls = txs, now, []

    def post(self, url, payload):
        m, params = payload["method"], payload["params"]
        self.calls.append(m)
        if m == "getSlot":
            return {"result": self.now}
        o = params[1]
        f = (o.get("filters") or {}).get("slot") or {}
        rows = [t for t in self.txs if t["slot"] >= f.get("gte", -1) and t["slot"] < f.get("lt", 10 ** 12)
                and t["slot"] <= self.now]
        start = int(o.get("paginationToken") or 0)
        lim = o.get("limit", 1000)
        page = rows[start:start + lim]
        tok = str(start + lim) if start + lim < len(rows) else None
        if o.get("transactionDetails") == "signatures":
            page = [{"slot": t["slot"], "signature": t["transaction"]["signatures"][0]} for t in page]
        return {"result": {"data": page, "paginationToken": tok}}


def _tracker(tmp_path, rpc, **kw):
    return grts.Tracker(rpc.post, "https://rpc", lambda c: MINT, log=lambda *a: None, path=str(tmp_path),
                        sleep=lambda s: None, **kw)


def _drain(t, tail=True):
    """Run every queued step; tail=True then lets each ready curve's tail catch up once (as the live tail loop
    does within a few seconds), so rts counts (12-26: rts is unknown 'tail' until then)."""
    while t.heap:
        _, _, curve, step = __import__("heapq").heappop(t.heap)
        t.step(t.h[curve], step)
    if tail:
        for h in list(t.h.values()):
            if h.state == "ready":
                t.tail(h)


def _study_rts(txs):
    spec = importlib.util.spec_from_file_location(
        "gradfilter", os.path.join(os.path.dirname(__file__), "..", "research", "gradfilter", "gradfilter.py"))
    gf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gf)
    rows = []
    for tx in txs:
        t = gf.curve_trade(tx, CURVE, MINT)
        if t:
            rows.append([tx["blockTime"], tx["slot"]] + list(t))
    buys = {r[2] for r in rows if r[3] > 0}
    sells = {r[2] for r in rows if r[3] < 0}
    return len(buys & sells) / len({r[2] for r in rows})


def test_history_in_chunks_matches_study_definition(tmp_path):
    txs = _history()
    rpc = FakeRPC(txs, now=1000)
    t = _tracker(tmp_path, rpc, chunks=3, limit=2)
    t.watch(CURVE, 4.0)
    _drain(t)
    v = t.value(CURVE)
    assert v["rts_state"] == "ready"
    assert v["rts_trades"] == 10 and v["rts_wallets"] == 6 and v["rts_both"] == 2
    assert abs(v["rts"] - _study_rts(txs)) < 1e-3 and abs(v["rts"] - 2 / 6) < 1e-3


def test_not_ready_until_all_chunks_and_tail_adds_new_trades(tmp_path):
    txs = _history()
    rpc = FakeRPC(txs[:6], now=160)
    t = _tracker(tmp_path, rpc, chunks=2, limit=1)
    t.watch(CURVE, 2.0)
    _, _, c, step = __import__("heapq").heappop(t.heap)
    t.step(t.h[c], step)            # init only
    assert t.value(CURVE)["rts"] is None and t.value(CURVE)["rts_state"] == "hist"
    _drain(t)
    assert t.value(CURVE)["rts_trades"] == 6
    rpc.txs, rpc.now = txs, 1000     # 4 more trades after start_slot 160
    t.tail(t.h[CURVE])
    t.tail(t.h[CURVE])               # second read must not double count
    v = t.value(CURVE)
    assert v["rts_trades"] == 10 and abs(v["rts"] - 2 / 6) < 1e-3 and v["rts_age_s"] is not None


def test_checkpoint_resume(tmp_path):
    txs = _history()
    rpc = FakeRPC(txs, now=1000)
    t = _tracker(tmp_path, rpc, chunks=2, limit=1)
    t.watch(CURVE, 1.0)
    for _ in range(4):
        _, _, c, step = __import__("heapq").heappop(t.heap)
        t.step(t.h[c], step)
    t2 = _tracker(tmp_path, rpc, chunks=2, limit=1)   # restart: same dir
    t2.watch(CURVE, 1.0)
    assert t2.h[CURVE].state == "hist" and t2.h[CURVE].trades > 0
    _drain(t2)
    v = t2.value(CURVE)
    assert v["rts_trades"] == 10 and v["rts_state"] == "ready"


def test_errored_history_is_retried(tmp_path):
    """12-19 SCLAUDE: one failed call left the history in 'error' for the whole run (skip 'rts unknown (history
    error'). Now the next WS push >= RETRY_S later resumes it; steps queued before the retry are dropped."""
    txs = _history()
    rpc = FakeRPC(txs, now=1000)
    boom = {"n": grts.MAX_RETRIES}
    post = rpc.post

    def flaky(url, payload):
        if payload["method"] != "getSlot" and boom["n"]:
            boom["n"] -= 1
            raise OSError("timed out")
        return post(url, payload)
    clock = [100.0]
    t = grts.Tracker(flaky, "https://rpc", lambda c: MINT, log=lambda *a: None, path=str(tmp_path),
                     sleep=lambda s: None, clock=lambda: clock[0], chunks=2, limit=1)
    t.watch(CURVE, 2.0)
    _, _, c, step = __import__("heapq").heappop(t.heap)
    t.run_step(t.h[c], step)
    assert t.value(CURVE)["rts_state"] == "error"
    t.watch(CURVE, 1.9)                  # same second: no retry yet
    assert not t.heap
    clock[0] += grts.RETRY_S
    t.watch(CURVE, 1.8)
    assert t.h[CURVE].retries == 1 and t.heap
    while t.heap:
        _, _, c, step = __import__("heapq").heappop(t.heap)
        t.run_step(t.h[c], step)
    t.tail(t.h[CURVE])
    v = t.value(CURVE)
    assert v["rts_state"] == "ready" and v["rts_trades"] == 10 and abs(v["rts"] - 2 / 6) < 1e-3


def test_concurrent_saves_do_not_collide(tmp_path):
    """12-19 SCLAUDE: parallel chunk workers saving one curve raced on a shared .tmp -> FileNotFoundError."""
    import threading
    rpc = FakeRPC(_history(), now=1000)
    t = _tracker(tmp_path, rpc)
    h = grts.Hist(CURVE, MINT)
    errs = []

    def go():
        for _ in range(200):
            try:
                t.save(h)
            except Exception as e:   # noqa: BLE001
                errs.append(e)
    th = [threading.Thread(target=go) for _ in range(6)]
    [x.start() for x in th]
    [x.join() for x in th]
    assert not errs and os.path.exists(os.path.join(str(tmp_path), CURVE + ".json"))
    assert not [f for f in os.listdir(str(tmp_path)) if f.endswith(".tmp")]


def test_rts_gate():
    class R:
        def __init__(self, v):
            self.v = v

        def value(self, c):
            return dict(self.v)
    p = types.SimpleNamespace(rts=R({"rts": 0.42, "rts_state": "ready"}), ride_max_rts=0.0, rts_unknown="skip")
    rec = {}
    assert ga.Arm.rts_gate(p, CURVE, rec) is None and rec["rts"] == 0.42     # off: log only
    p.ride_max_rts = 0.30
    assert "rts 0.420 > GRAD_RIDE_MAX_RTS 0.300" == ga.Arm.rts_gate(p, CURVE, {})
    p.rts = R({"rts": 0.25, "rts_state": "ready"})
    assert ga.Arm.rts_gate(p, CURVE, {}) is None
    p.rts = R({"rts": None, "rts_state": "hist", "rts_chunks": "2/6"})
    assert ga.Arm.rts_gate(p, CURVE, {}).startswith("rts unknown")
    p.rts_unknown = "fire"
    assert ga.Arm.rts_gate(p, CURVE, {}) is None


def test_window_covers_cap():
    assert 9.5 < ga.window_sol(24) < 10.5
    assert ga.window_sol(ga.near_byte29_for(11.0)) >= 11.0


def test_curve_credit_cap_and_day_budget(tmp_path):
    txs = _history()
    rpc = FakeRPC(txs, now=1000)
    # 12-19: the count + estimate refuse a curve the cap can't finish BEFORE any full page (9tjdTi51 capped at
    # 3,010 credits mid-load): est = count 10 + (10 pages + 1 partial per chunk) x 10 + 10 = 130
    t = _tracker(tmp_path / "a", rpc, chunks=1, limit=1, max_credits=129)
    t.watch(CURVE, 1.0)
    _drain(t)
    v = t.value(CURVE)
    assert v["rts_state"] == "capped" and v["rts"] is None and v["rts_pages"] == 0 and v["rts_credits"] == 10
    assert v["rts_txs"] == 10                                                 # counted first (10 credits)
    ta = _tracker(tmp_path / "a2", FakeRPC(txs, now=1000), chunks=1, limit=1, max_credits=130)
    ta.watch(CURVE, 1.0)
    _drain(ta)
    va = ta.value(CURVE)
    assert va["rts_state"] == "ready" and va["rts_credits"] <= 130
    # a full page of 250 bills 30 credits: the cap pays for 250 txs per 30, not 10 per credit
    tb = _tracker(tmp_path / "a3", FakeRPC(txs, now=1000), chunks=1, limit=250, max_credits=3000)
    assert (3000 * tb.limit) // (10 * -(-tb.limit // 100)) == 25000
    busy = [dict(tx, slot=tx["slot"] + k * 1000) for k in range(3) for tx in txs]   # 30 txs > 1 credit x 10
    rpc3 = FakeRPC(busy, now=10 ** 6)
    t3 = _tracker(tmp_path / "c", rpc3, chunks=1, limit=1, max_credits=1)
    t3.watch(CURVE, 1.0)
    _drain(t3)
    v3 = t3.value(CURVE)
    assert v3["rts_state"] == "capped" and v3["rts_pages"] == 0 and v3["rts_credits"] == 10 and t3.h[CURVE].chunks == []
    rpc2 = FakeRPC(txs, now=1000)
    t2 = _tracker(tmp_path / "b", rpc2, chunks=1, limit=1, max_credits=0, day_credits=40, clock=lambda: 86400 * 5.5)
    t2.watch(CURVE, 1.0)
    _drain(t2)
    v2 = t2.value(CURVE)
    assert v2["rts_state"] == "budget" and v2["rts"] is None and t2.day_used >= 40


def test_tail_only_after_a_push(tmp_path):
    txs = _history()
    rpc = FakeRPC(txs[:6], now=160)
    stop = __import__("threading").Event()
    t = _tracker(tmp_path, rpc, chunks=1, limit=100, tail_sol=3.0)
    t.sleep = lambda s: stop.set()          # one tail_loop pass
    t.watch(CURVE, 2.0)
    _drain(t)
    t.dirty[CURVE] = False
    rpc.txs, rpc.now = txs, 1000
    n = len(rpc.calls)
    t.tail_loop(stop)
    assert len(rpc.calls) == n                      # no push since the last read: no call
    t.watch(CURVE, 1.9)                             # WS push: the curve changed
    stop.clear()
    t.tail_loop(stop)
    assert len(rpc.calls) > n and t.value(CURVE)["rts_trades"] == 10



def test_top10_holders_match_study_definition(tmp_path):
    txs = _history()
    t = _tracker(tmp_path, FakeRPC(txs, now=1000), chunks=3, limit=2)
    t.watch(CURVE, 4.0)
    _drain(t)
    v = t.value(CURVE)
    # net tokens: A +1M, B 0, C +2M, D -1M, E +1M, F +1M -> holders (> 1 token) A C E F
    assert v["holders"] == 4
    assert abs(v["top10"] - 5e6 / grts.SUPPLY) < 1e-6 and abs(v["top1"] - 2e6 / grts.SUPPLY) < 1e-6
    t2 = _tracker(tmp_path / "b", FakeRPC(txs, now=1000), chunks=3, limit=2)   # checkpoint keeps pos
    t2.watch(CURVE, 4.0)
    assert grts.holders_of({"x": 5.0}, ready=False)["top10"] is None


def test_top10_gate():
    class R:
        def __init__(self, v):
            self.v = v

        def value(self, c):
            return dict(self.v)
    p = types.SimpleNamespace(rts=R({"rts": 0.2, "top10": 0.55, "rts_state": "ready"}), ride_max_rts=0.30,
                              rts_unknown="skip", ride_max_top10=0.0)
    rec = {}
    assert ga.Arm.rts_gate(p, CURVE, rec) is None and rec["top10"] == 0.55      # off: log only
    p.ride_max_top10 = 0.5
    assert ga.Arm.rts_gate(p, CURVE, {}) == "top10 0.550 >= GRAD_RIDE_MAX_TOP10 0.500"
    p.rts = R({"rts": 0.2, "top10": 0.49, "rts_state": "ready"})
    assert ga.Arm.rts_gate(p, CURVE, {}) is None
    p.rts = R({"rts": None, "top10": None, "rts_state": "hist", "rts_chunks": "1/6"})
    assert ga.Arm.rts_gate(p, CURVE, {}).startswith("top10 unknown")


def test_old_checkpoint_without_pos_reloads():
    h = grts.Hist.from_json({"curve": CURVE, "mint": MINT, "state": "ready", "w": {"a": 1}, "trades": 3})
    assert h.state == "new" and h.trades == 0


def test_queued_steps_follow_the_curve_sol_left(tmp_path):
    """12-21: a curve queued at 20 SOL out was still 'new' at the cap: its init kept the 20 SOL key behind
    closer curves' pages. A later push with less SOL left re-keys its queued steps (no duplicates)."""
    rpc = FakeRPC(_history(), now=160)
    t = _tracker(tmp_path, rpc)
    t.watch("far", 20.0)
    for i in range(5):
        t.watch("near%d" % i, 8.0)
    t.watch("far", 4.0)                              # the far curve is now the closest to completion
    assert len(t.heap) == 6
    assert sorted(e[2] for e in t.heap if e[2] == "far") == ["far"]
    assert __import__("heapq").heappop(t.heap)[2] == "far"


def test_rate_limited_call_backs_off_longer_and_counts_kinds(tmp_path):
    """12-26 free plan: a 429 (HttpStatusError) gets RATE_RETRIES tries with growing waits; kinds are counted."""
    from tradingbot import creation_probe as cp
    waits, n = [], [0]

    def post(url, payload):
        n[0] += 1
        if n[0] <= 4:
            raise cp.HttpStatusError(429, b"Too Many Requests")
        return {"result": {"data": []}}
    t = grts.Tracker(post, "https://rpc", lambda c: MINT, log=lambda *a: None, path=str(tmp_path),
                     sleep=waits.append)
    assert t.call("getSlot", []) == {"data": []}
    assert t.err_kinds["http_429"] == 4 and waits[0] == 2.0 and waits[-1] == 16.0
    n[0] = -100                                         # never succeeds: fails after RATE_RETRIES
    try:
        t.call("getSlot", [])
        raise AssertionError("should fail")
    except RuntimeError as e:
        assert "HTTP 429" in str(e)
    assert len(waits) == 4 + grts.RATE_RETRIES - 1


def test_plain_error_keeps_short_retries(tmp_path):
    waits = []
    t = grts.Tracker(lambda u, p: {"error": {"code": -32000, "message": "boom"}}, "https://rpc", lambda c: MINT,
                     log=lambda *a: None, path=str(tmp_path), sleep=waits.append)
    try:
        t.call("getSlot", [])
    except RuntimeError:
        pass
    assert waits == [1.0, 2.0, 4.0] and t.err_kinds["rpc_-32000"] == grts.MAX_RETRIES


def test_count_ignores_repeated_pages_and_failed_sigs(tmp_path):
    """12-26: a page token that serves the same page again, or failed signatures, must not inflate the count."""
    txs = _history()

    class Repeat(FakeRPC):
        def post(self, url, payload):
            o = payload["params"][1] if len(payload["params"]) > 1 else {}
            if o.get("transactionDetails") == "signatures":
                self.calls.append("sigs")
                page = [{"slot": t["slot"], "signature": t["transaction"]["signatures"][0], "err": None} for t in self.txs]
                page.append({"slot": 999, "signature": "bad", "err": {"InstructionError": [0, "x"]}})
                return {"result": {"data": page, "paginationToken": "again"}}
            return super().post(url, payload)

    rpc = Repeat(txs, now=1000)
    t = _tracker(tmp_path, rpc, chunks=1, limit=1, max_credits=200)   # allow = 200 x 1 / 10 = 20 txs
    t.watch(CURVE, 1.0)
    _drain(t)
    h = t.h[CURVE]
    assert h.txs == 10 and h.state == "ready"
    assert h.count_info == {"raw": 22, "dup": 10, "failed": 2, "pages": 2}
    assert rpc.calls.count("sigs") == 2


# -- 12-26 holder check for capped curves ----------------------------------------------------------------------
def _htx(owner, d, on_curve=True, err=None):
    keys = [{"pubkey": owner}] + ([{"pubkey": CURVE}] if on_curve else [{"pubkey": "Other" + "1" * 38}])
    return {"transaction": {"signatures": ["s"], "message": {"accountKeys": keys, "instructions": []}},
            "meta": {"err": err, "preBalances": [], "postBalances": [],
                     "preTokenBalances": [{"owner": owner, "mint": MINT, "uiTokenAmount": {"amount": "5000000", "decimals": 0}}],
                     "postTokenBalances": [{"owner": owner, "mint": MINT,
                                            "uiTokenAmount": {"amount": str(5000000 + d), "decimals": 0}}]}}


def test_holder_bits():
    o = "Own" + "1" * 40
    assert grts.holder_bits([_htx(o, 100)], o, MINT, CURVE) == 1
    assert grts.holder_bits([_htx(o, 100), _htx(o, -50)], o, MINT, CURVE) == 3
    assert grts.holder_bits([_htx(o, 100, on_curve=False)], o, MINT, CURVE) == 4
    assert grts.holder_bits([_htx(o, -100, err={"x": 1})], o, MINT, CURVE) == 0


def test_top_holders_groups_owners_and_drops_curve():
    lg = [{"address": "acCurve", "amount": "500000000", "decimals": 0},
          {"address": "a1", "amount": "60000000", "decimals": 0},
          {"address": "a2", "amount": "40000000", "decimals": 0},
          {"address": "a3", "amount": "30000000", "decimals": 0}]
    th = grts.top_holders(lg, {"acCurve": CURVE, "a1": "W1", "a2": "W1", "a3": "W2"}, CURVE)
    assert th["n"] == 2 and th["top1"] == 0.1 and th["top10"] == 0.13 and th["accts"]["W1"] == ["a1", "a2"]


class HolderRPC:
    """Fake tracker.call for Holders.measure: largest accounts, owners, per-account token history (2 pages max)."""

    def __init__(self, hist):
        self.hist, self.calls = hist, []
        self.credits, self.h, self.mint_fn, self.clock = 0, {}, (lambda c: MINT), (lambda: 1000.0)

    def over_day(self):
        return False

    def value(self, curve):
        return {"rts_state": "capped", "rts": None, "top10": None, "top1": None}

    def call(self, method, params, credits_fn=lambda r: 1):
        self.calls.append((method, params[0]))
        if method == "getTokenLargestAccounts":
            r = {"value": [{"address": "acC", "amount": "600000000", "decimals": 0},
                           {"address": "aA", "amount": "50000000", "decimals": 0},
                           {"address": "aB", "amount": "30000000", "decimals": 0},
                           {"address": "aT", "amount": "20000000", "decimals": 0}]}
        elif method == "getMultipleAccounts":
            own = {"acC": CURVE, "aA": "WA", "aB": "WB", "aT": "WT"}
            r = {"value": [{"data": {"parsed": {"info": {"owner": own[a]}}}} for a in params[0]]}
        else:
            pages = self.hist[params[0]]
            i = int(params[1].get("paginationToken") or 0)
            r = {"data": pages[i], "paginationToken": str(i + 1) if i + 1 < len(pages) else None}
        self.credits += credits_fn(r)
        return r


def test_holders_measure_rts_for_the_same_wallets():
    hist = {"aA": [[_htx("WA", -10)], [_htx("WA", 100)]],      # sold on page 1, bought on page 2 -> both
            "aB": [[_htx("WB", 100)]],                           # bought only
            "aT": [[_htx("WT", 100, on_curve=False)]]}           # transfer only: not in the rts denominator
    rpc = HolderRPC(hist)
    rows = []
    h = grts.Holders(rpc, log=lambda *a: None, write=rows.append, clock=rpc.clock)
    rpc.h[CURVE] = types.SimpleNamespace(state="capped", mint=MINT)
    h.want(CURVE, 3.0)
    assert h.value(CURVE)["hold_state"] == "queued"
    h.check(CURVE)
    v = h.value(CURVE)
    assert v["hold_state"] == "ready" and v["hold_top1"] == 0.05 and v["hold_top10"] == 0.1
    assert v["hold_rts"] == 0.5 and v["hold_traded"] == 2 and v["hold_transfer_only"] == 1
    assert rows and rows[0]["kind"] == "garm_holders" and rows[0]["why"] == "capped"
    n = len(rpc.calls)
    # refresh: due only near the cap and after refresh_s; WA (both) is not read again
    h.want(CURVE, 3.0)
    assert h.value(CURVE)["hold_state"] == "ready"           # not due yet (same clock)
    rpc.clock = lambda: 2000.0
    h.clock = rpc.clock
    h.want(CURVE, 3.0)
    h.check(CURVE)
    read = [a for m, a in rpc.calls[n:] if m == "getTransactionsForAddress"]
    assert "aA" not in read and "aB" in read


def test_holders_want_skips_uncapped_unless_compare_near_cap():
    rpc = HolderRPC({})
    h = grts.Holders(rpc, log=lambda *a: None, near_sol=4.0, compare=False, clock=rpc.clock)
    rpc.h[CURVE] = types.SimpleNamespace(state="ready", mint=MINT)
    h.want(CURVE, 3.0)
    assert h.value(CURVE)["hold_state"] == "none"
    h.compare = True
    h.want(CURVE, 6.0)
    assert h.value(CURVE)["hold_state"] == "none"
    h.want(CURVE, 3.0)
    assert h.value(CURVE)["hold_state"] == "queued"


def test_holders_bal_mode_balances_only_every_curve():
    """12-26 Jerome: top10 / top1 from real balances on every gated curve (no per-holder history), curve excluded,
    refresh near the cap, no reads for capped curves, a failed read raises (never top10 0)."""
    rpc = HolderRPC({})
    t = {"now": 1000.0}
    rpc.clock = lambda: t["now"]
    rpc.active = lambda c: True
    rows = []
    h = grts.Holders(rpc, log=lambda *a: None, write=rows.append, mode="bal", near_sol=5.0, start_sol=7.0,
                     refresh_s=5.0, far_s=30.0, max_checks=10, compare=False, clock=rpc.clock)
    rpc.h[CURVE] = types.SimpleNamespace(state="capped", mint=MINT)
    h.want(CURVE, 3.0)
    assert h.value(CURVE)["hold_state"] == "none"           # capped: skips on rts anyway
    rpc.h[CURVE].state = "ready"
    h.want(CURVE, 8.0)
    assert h.value(CURVE)["hold_state"] == "none"           # above start
    h.want(CURVE, 6.0)
    assert h.value(CURVE)["hold_state"] == "queued"
    h.heap.clear()
    h.check(CURVE)
    v = h.value(CURVE)
    assert v["hold_top10"] == 0.1 and v["hold_top1"] == 0.05 and v["hold_holders"] == 3
    assert [m for m, _ in rpc.calls] == ["getTokenLargestAccounts", "getMultipleAccounts"]
    assert len(rows) == 1 and rows[0]["kind"] == "garm_holders"
    t["now"] += 6
    h.want(CURVE, 6.0)
    assert h.value(CURVE)["hold_state"] == "ready"          # far: 30 s
    h.want(CURVE, 4.0)
    assert h.r[CURVE]["state"] == "queued"                  # near: 5 s
    h.heap.clear()
    h.check(CURVE)
    assert len(rows) == 1                                   # refreshes are quiet
    t["now"] += 6
    h.tick()                                                # quiet curve: ticker re-queues at its last remainder
    assert h.r[CURVE]["state"] == "queued"
    h.heap.clear()
    rpc.call = lambda m, p, f=None: {"value": []}
    h.check(CURVE)
    assert h.r[CURVE]["state"] == "error" and "empty" in h.r[CURVE]["err"]


def test_holders_bal_marks_idle_and_owner_cache():
    """12-26 ~06:20 (NISEAI skipped 'balances loading'): a read keeps the bought-tokens mark at its start; re-reads
    only after a buy (near every refresh_s, far every far_s) or when idle_s passed; owners are read once."""
    rpc = HolderRPC({})
    t = {"now": 1000.0}
    rpc.clock = lambda: t["now"]
    rpc.active = lambda c: True
    bought = {"v": 0.0}
    h = grts.Holders(rpc, log=lambda *a: None, write=None, mode="bal", near_sol=5.0, start_sol=20.0,
                     refresh_s=2.0, far_s=10.0, idle_s=30.0, max_checks=50, compare=False, clock=rpc.clock,
                     mark_fn=lambda c: bought["v"])
    rpc.h[CURVE] = types.SimpleNamespace(state="new", mint=MINT)    # history still loading: read anyway
    h.want(CURVE, 18.0)
    assert h.r[CURVE]["state"] == "queued"
    h.heap.clear()
    bought["v"] = 5e6
    h.check(CURVE)
    assert h.value(CURVE)["hold_mark"] == 5e6 and h.bought_since(CURVE) == 0
    n_calls = len(rpc.calls)
    t["now"] += 12
    h.want(CURVE, 18.0)
    assert h.r[CURVE]["state"] == "ready"           # far, nothing bought: wait for idle_s
    bought["v"] = 6e6
    h.want(CURVE, 15.0)
    assert h.r[CURVE]["state"] == "queued"           # far, bought, >= far_s
    h.heap.clear()
    h.check(CURVE)
    assert [m for m, _ in rpc.calls[n_calls:]] == ["getTokenLargestAccounts"]   # owners cached
    t["now"] += 2.5
    h.want(CURVE, 4.0)
    assert h.r[CURVE]["state"] == "ready"            # near, nothing bought
    bought["v"] = 9e6
    h.want(CURVE, 4.0)
    assert h.r[CURVE]["state"] == "queued"           # near, bought, >= 2 s
    h.heap.clear()
    h.check(CURVE)
    t["now"] += 31
    h.want(CURVE, 4.0)
    assert h.r[CURVE]["state"] == "queued"           # idle_s


def test_ready_rts_unknown_until_tail_catches_up(tmp_path):
    """12-26: history chunks end where the load began; trades after that come only from the tail. A ready history
    whose tail hasn't caught up in this run reads 'tail' (rts None), and the trades it would miss are counted
    once the tail runs. A checkpoint loaded ready from an earlier run is 'tail' too."""
    txs = _history()
    rpc = FakeRPC(txs[:6], now=160)           # load begins at slot 160: first 6 trades in history
    t = _tracker(tmp_path, rpc, chunks=2, limit=2)
    t.watch(CURVE, 12.0)
    _drain(t, tail=False)
    v = t.value(CURVE)
    assert v["rts_state"] == "tail" and v["rts"] is None and v["rts_stale"] is not None and v["rts_fresh"] is False
    assert v["top10"] is None
    rpc.txs, rpc.now = txs, 1000               # 4 more trades land after the load began
    t.watch(CURVE, 3.0)
    t.tail(t.h[CURVE])
    v2 = t.value(CURVE)
    assert v2["rts_state"] == "ready" and v2["rts_fresh"] and v2["rts_trades"] == 10 and abs(v2["rts"] - 2 / 6) < 1e-3
    assert v["rts_stale"] != v2["rts"]          # the stale figure really was different
    t2 = _tracker(tmp_path, rpc, chunks=2, limit=2)   # restart: ready checkpoint, no tail yet in this run
    t2.watch(CURVE, 3.0)
    assert t2.value(CURVE)["rts_state"] == "tail" and t2.value(CURVE)["rts"] is None
    assert not t2.heap


def test_stale_generation_page_not_counted_twice(tmp_path):
    """12-26: a page in flight when a retry re-queued its chunk is dropped (the retry's copy reads it once)."""
    rpc = FakeRPC(_history(), now=1000)
    t = _tracker(tmp_path, rpc, chunks=1, limit=3)
    t.watch(CURVE, 2.0)
    _, _, c, step = __import__("heapq").heappop(t.heap)
    t.step(t.h[c], step)                        # init -> chunk steps queued (gen 1)
    _, _, c, old = __import__("heapq").heappop(t.heap)
    with t.lock:
        t._queue(CURVE, t.h[CURVE])             # a retry: gen 2 copy queued
    t.step(t.h[c], old)                          # the gen-1 page returns late: dropped
    assert t.h[CURVE].trades == 0
    _drain(t)
    assert t.h[CURVE].trades == 10


def test_history_pace_and_error_methods(tmp_path):
    """12-26: GRAD_RTS_RPS spaces history calls (not getSlot); errors are counted per method."""
    clock, slept = [0.0], []

    def sleep(s):
        slept.append(round(s, 3))
        clock[0] += s
    rpc = FakeRPC(_history(), now=1000)
    t = grts.Tracker(rpc.post, "https://rpc", lambda c: MINT, log=lambda *a: None, path=str(tmp_path),
                     sleep=sleep, clock=lambda: clock[0], chunks=1, limit=100)
    t.hist_rps = 2.0
    for _ in range(3):
        t.gtfa(CURVE, {"transactionDetails": "signatures"})
    t.call("getSlot", [])
    assert slept == [0.5, 0.5]
    bad = grts.Tracker(lambda u, p: {"error": {"code": 429, "message": "rate limited"}}, "https://rpc",
                       lambda c: MINT, log=lambda *a: None, path=str(tmp_path), sleep=lambda s: None)
    try:
        bad.gtfa(CURVE, {"transactionDetails": "signatures"})
    except RuntimeError:
        pass
    assert bad.err_methods["getTransactionsForAddress rpc_429"] == grts.RATE_RETRIES


def test_holders_bal_read_cap_lifted_near_gate():
    """12-31 (F7ZMmoVd 'balances stale 1845s' at 1.48 SOL left after 300 idle reads far out): the per-curve read
    cap stops far reads only; within near_sol (cap + 1) the gate still gets fresh reads."""
    rpc = HolderRPC({})
    t = {"now": 1000.0}
    rpc.clock = lambda: t["now"]
    rpc.active = lambda c: True
    h = grts.Holders(rpc, log=lambda *a: None, write=None, mode="bal", near_sol=5.0, start_sol=20.0,
                     refresh_s=2.0, far_s=10.0, idle_s=30.0, max_checks=1, compare=False, clock=rpc.clock,
                     mark_fn=lambda c: 0.0)
    rpc.h[CURVE] = types.SimpleNamespace(state="ready", mint=MINT)
    h.want(CURVE, 18.0)
    h.heap.clear()
    h.check(CURVE)
    t["now"] += 31
    h.want(CURVE, 18.0)
    assert h.r[CURVE]["state"] == "ready"            # far: cap reached, no read
    h.want(CURVE, 4.0)
    assert h.r[CURVE]["state"] == "queued"           # near the gate: read despite the cap


def test_tail_reads_closest_curve_first(tmp_path):
    """12-31: tail_loop serves curves closest to completion first."""
    t = _tracker(tmp_path, FakeRPC([], now=1000), tail_sol=20.0)
    order = []
    for c, rem in (("far" + CURVE[3:], 15.0), (CURVE, 1.5)):
        t.h[c] = types.SimpleNamespace(state="ready")
        t.prio[c], t.dirty[c] = rem, True
    t.active = lambda c: True
    t.tail = lambda h: order.append(h)
    stop = __import__("threading").Event()
    t.sleep = lambda s: stop.set()
    t.tail_loop(stop)
    assert order == [t.h[CURVE], t.h["far" + CURVE[3:]]]
