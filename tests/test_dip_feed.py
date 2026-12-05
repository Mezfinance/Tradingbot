"""12-03: dip feed loop (WS vault pushes -> tracker -> dip trigger), driven with a fake socket."""
import json
from tradingbot import dip_feed as dfm
from tradingbot.dip_trigger import DipTrigger
from tradingbot.data import pumpswap as ps
from tests.test_reserve_ws import _pool_account, _vault_blob

SOL = 10**9
SV, TV, MINT = ps.b58encode(b"\x03" * 32), ps.b58encode(b"\x04" * 32), ps.b58encode(b"\x02" * 32)


class FakeWS:
    def __init__(self):
        self.sent, self.inbox = [], []

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self, timeout):
        return self.inbox.pop(0) if self.inbox else None

    def close(self):
        pass


def _push(sub, amount, slot):
    return json.dumps({"method": "accountNotification", "params": {"subscription": sub, "result": {
        "context": {"slot": slot}, "value": {"data": _vault_blob(amount)}}}})


def test_feed_subscribes_armed_pools_and_fires_on_a_dip():
    fires, results, now = [], [], [100.0]
    trig = DipTrigger(fires.append, on_result=results.append)
    ws = FakeWS()
    armed = {"P": None}
    feed = dfm.DipFeed("wss://x", lambda pool: _pool_account(), trig, is_armed=lambda p: armed.get(p, False),
                       connect=lambda url: ws, clock=lambda: now[0], log=lambda *a: None)
    hook = feed.add_pool_with(None)
    hook("P"); hook("Q")
    feed._open()
    feed.admit()
    assert not ws.sent and len(feed.queue) == 1                     # P undecided, Q not armed
    armed["P"] = True
    feed.admit()
    assert [m["params"][0] for m in ws.sent] == [SV, TV] and trig.mints["P"] == MINT
    for m, sid in zip(ws.sent, (11, 12)):
        feed.handle(json.dumps({"id": m["id"], "result": sid}))
    tok0 = 10**12
    for text in (_push(11, 50 * SOL, 5), _push(12, tok0, 5)):
        feed.handle(text)
    s = int(50 * SOL * 0.75 ** 0.5)
    k = int(50 * SOL * tok0 / s)
    feed.handle(_push(12, k, 6))
    assert not fires                                                 # sol side still slot 5
    feed.handle(_push(11, s, 6))
    assert fires and fires[0]["pool"] == "P" and fires[0]["token_mint"] == MINT
    feed.handle(_push(11, s, 20)); feed.handle(_push(12, k, 20))
    assert results and results[0]["slot"] == 6
    now[0] += 300
    feed.expire()
    assert "P" not in feed.vaults and any(m.get("method") == "accountUnsubscribe" for m in ws.sent)
    assert "fires=1" in feed.summary()


def test_ws_url_from_env():
    assert dfm.ws_url_from_env({"WS_ENDPOINT": "wss://a"}) == "wss://a"
    assert dfm.ws_url_from_env({"HELIUS_API_KEY": "k"}).endswith("api-key=k")


def test_feed_long_watch_idle_drop_and_cap():
    """12-04 long watch: idle pools drop before the TTL, max_live refuses new pools, age_s is wall time watched."""
    now = [100.0]
    trig = DipTrigger(lambda f: None)
    ws = FakeWS()
    feed = dfm.DipFeed("wss://x", lambda pool: _pool_account(), trig, connect=lambda url: ws,
                       clock=lambda: now[0], log=lambda *a: None, ttl_s=7200, idle_s=600, max_live=1)
    hook = feed.add_pool_with(None)
    hook("P"); hook("Q")
    feed._open()
    feed.admit()
    assert list(feed.vaults) == ["P"] and feed.stats["full"] == 1
    for m, sid in zip(ws.sent, (11, 12)):
        feed.handle(json.dumps({"id": m["id"], "result": sid}))
    now[0] += 500
    feed.handle(_push(11, 50 * SOL, 5))
    assert feed.age_s("P") == 500
    now[0] += 500
    feed.expire()
    assert "P" in feed.vaults                                        # last push 500 s ago < idle 600
    now[0] += 200
    feed.expire()
    assert "P" not in feed.vaults and feed.stats["idle"] == 1 and feed.stats["expired"] == 0
    assert feed.age_s("P") is None and "peak=1" in feed.summary()


def test_run_keeps_admitting_and_summarising_on_a_socket_that_never_goes_quiet():
    """12-05: a push stream with no 5 ms gap used to trap run() in its drain loop (no admit, expire or summary)."""
    now = [0.0]

    class Busy(FakeWS):
        def recv(self, timeout):
            now[0] += 0.01                                  # a message every 10 ms of fake time, forever
            return json.dumps({"jsonrpc": "2.0", "method": "noop"})

    ws, logs, admits = Busy(), [], []
    trig = DipTrigger(lambda f: None)
    feed = dfm.DipFeed("wss://x", lambda pool: _pool_account(), trig, connect=lambda url: ws,
                       clock=lambda: now[0], log=logs.append, summary_s=1.0)
    real_admit = feed.admit
    feed.admit = lambda: (admits.append(now[0]), real_admit())
    feed.run(stop=lambda: now[0] > 5.0)
    assert len(admits) >= 10 and sum("pools queued" in x for x in logs) >= 3
