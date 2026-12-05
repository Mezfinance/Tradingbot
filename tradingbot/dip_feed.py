"""Box I/O loop for the live dip-buy trigger (12-03): Helius WS vault reserves -> ReserveTracker -> DipTrigger.

Flat-importable on the box beside reserve_ws.py, reserve_tracker.py, dip_trigger.py and pumpswap.py. The prev2
runner (`run_localshred.py --dip`, box patch) builds one DipFeed and starts it on a daemon thread:

    feed = DipFeed(ws_url, fetch_account, trig, is_armed=arm.is_armed)
    consumer = lc.Consumer(..., on_pool=feed.add_pool_with(arm.schedule))
    threading.Thread(target=feed.run, daemon=True).start()

Each pool the shred consumer discovers is queued; once the arm gate says it is hand-made (or at once without an
arm gate) the loop reads the pool account (`fetch_account`, base64 bytes, the same research-key read the arm gate
uses), finds its two vaults (reserve_ws.pool_vaults) and sends `accountSubscribe` for both at `processed`. Every
vault push goes to the tracker, and the pool's pair goes to the trigger once both sides carry the same slot
(dip_trigger.tracker_feed). Subscriptions drop `ttl_s` after the pool is watched (the study's fresh window: the
captures cover ~180-240 s after first sight). Everything runs on one thread, so the socket is never shared.

Long watch (12-04, "10x" thread): the 240 s TTL meant the live book only ever saw a pool's first 4 minutes. With a
longer `ttl_s` a pool is also dropped once it has had no vault push for `idle_s` (dead or abandoned pools stop
costing subscriptions), and `max_live` (0 = no cap) refuses new pools while that many are watched (stat `full`).
`age_s(pool)` = seconds since the pool was first watched, stamped on fires by the runner.
12-05 fix: `run` used to drain the socket until a 5 ms gap with no message; with tens of pools watched the pushes
never left a 5 ms gap, so admit (new pools), expire and the summary line stopped after the first minute while the
already-watched pools kept firing. The drain now yields every `drain_s` (0.25 s).

`connect(url)` returns an object with send(text) and recv(timeout) -> text | None; `ws_connect` adapts either
websocket-client or the `websockets` sync client, whichever the box has. The WS URL comes from the box env
(WS_ENDPOINT / HELIUS_WS_URL, else built from HELIUS_API_KEY = the research key); never put a key on the command
line.
"""
from __future__ import annotations

import collections
import json
import os
import time
from typing import Callable, Optional

try:                                  # in-package and standalone-on-the-box both work
    from . import reserve_ws as rws
    from .reserve_tracker import ReserveTracker
    from .dip_trigger import tracker_feed
except ImportError:                   # box-flat copies sit beside this file
    import reserve_ws as rws
    from reserve_tracker import ReserveTracker
    from dip_trigger import tracker_feed


def ws_url_from_env(env=None) -> str:
    env = os.environ if env is None else env
    url = env.get("WS_ENDPOINT") or env.get("HELIUS_WS_URL")
    if url:
        return url
    key = env.get("HELIUS_API_KEY")
    if not key:
        raise SystemExit("--dip needs WS_ENDPOINT / HELIUS_WS_URL or HELIUS_API_KEY (research key) in ~/.shredenv")
    return "wss://mainnet.helius-rpc.com/?api-key=" + key


class _WSClient:
    def __init__(self, url):
        try:
            import websocket                                  # websocket-client
            self._ws = websocket.create_connection(url, timeout=10)
            self._kind = "websocket-client"
        except ImportError:
            from websockets.sync.client import connect        # websockets >= 11
            self._ws = connect(url, open_timeout=10, max_size=None)
            self._kind = "websockets"

    def send(self, text):
        self._ws.send(text)

    def recv(self, timeout):
        if self._kind == "websocket-client":
            import websocket
            self._ws.settimeout(timeout)
            try:
                return self._ws.recv()
            except websocket.WebSocketTimeoutException:
                return None
        try:
            return self._ws.recv(timeout=timeout)
        except TimeoutError:
            return None

    def close(self):
        try:
            self._ws.close()
        except Exception:
            pass


def ws_connect(url):
    return _WSClient(url)


class DipFeed:
    def __init__(self, ws_url: str, fetch_account: Callable[[str], Optional[bytes]], trig,
                 is_armed: Optional[Callable[[str], Optional[bool]]] = None, connect=ws_connect,
                 ttl_s: float = 240.0, log=print, clock=time.time, summary_s: float = 60.0,
                 idle_s: float = 0.0, max_live: int = 0):
        self.url, self.fetch, self.trig, self.is_armed = ws_url, fetch_account, trig, is_armed
        self.connect, self.ttl, self.log, self.clock, self.summary_s = connect, ttl_s, log, clock, summary_s
        self.idle_s, self.max_live = idle_s, max_live
        self.drain_s = 0.25
        self.last_push: dict[str, float] = {}
        self.peak_live = 0
        self.tracker = ReserveTracker()
        self.subs = rws.SubManager()
        self.feed = tracker_feed(self.tracker, trig)
        self.queue: collections.deque = collections.deque()
        self.vaults: dict[str, tuple[str, str]] = {}         # pool -> (sol_vault, token_vault)
        self.watch_t: dict[str, float] = {}
        self.max_slot = 0
        self.ws = None
        self.stats = {"queued": 0, "watched": 0, "not_armed": 0, "no_vaults": 0, "expired": 0, "reconnects": 0,
                      "idle": 0, "full": 0}

    # -- consumer hook ----------------------------------------------------------------------------------------
    def add_pool(self, pool: str) -> None:
        self.queue.append((pool, self.clock()))
        self.stats["queued"] += 1

    def add_pool_with(self, other: Optional[Callable[[str], None]]):
        """An on_pool hook that also calls `other` (the arm gate's schedule)."""
        def hook(pool):
            if other is not None:
                other(pool)
            self.add_pool(pool)
        return hook

    # -- loop pieces (each is called from run(); tests drive them directly) -----------------------------------
    def admit(self, max_wait_s: float = 30.0) -> None:
        """Subscribe queued pools that are armed; re-queue the undecided, drop the rest."""
        for _ in range(len(self.queue)):
            pool, t0 = self.queue.popleft()
            if pool in self.vaults:
                continue
            ok = self.is_armed(pool) if self.is_armed else True
            if ok is None:
                if self.clock() - t0 < max_wait_s:
                    self.queue.append((pool, t0))
                continue
            if not ok:
                self.stats["not_armed"] += 1
                continue
            if self.max_live and len(self.vaults) >= self.max_live:
                self.stats["full"] += 1
                continue
            try:
                v = rws.pool_vaults(self.fetch(pool))
            except Exception as e:                            # a bad read never stops the loop
                self.log("[dip] %s account read failed %r" % (pool[:8], e))
                v = None
            if not v:
                self.stats["no_vaults"] += 1
                continue
            self.watch(pool, v)

    def watch(self, pool: str, v: dict) -> None:
        self.vaults[pool] = (v["sol_vault"], v["token_vault"])
        self.watch_t[pool] = self.last_push[pool] = self.clock()
        self.peak_live = max(self.peak_live, len(self.vaults))
        self.tracker.watch(pool, v["sol_vault"], v["token_vault"])
        self.trig.mints[pool] = v.get("token_mint")
        self.stats["watched"] += 1
        if self.ws is not None:
            self._subscribe(pool)

    def _subscribe(self, pool):
        sv, tv = self.vaults[pool]
        for vault in (sv, tv):
            _rid, frame = self.subs.subscribe(pool, vault, self.clock())
            self.ws.send(json.dumps(frame))

    def handle(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            return
        ev = rws.parse_message(msg, self.subs)
        if not ev:
            return
        if ev[0] == "subscribed":
            self.subs.confirm(ev[1], ev[2])
            return
        _kind, vault, data, slot = ev
        self.max_slot = max(self.max_slot, slot)
        self.tracker.on_push(vault, data, slot)
        vp = self.tracker._vault.get(vault)
        if vp:
            self.last_push[vp[0]] = self.clock()
            self.feed(vp[0])

    def age_s(self, pool: str) -> Optional[float]:
        t = self.watch_t.get(pool)
        return None if t is None else self.clock() - t

    def expire(self) -> None:
        now = self.clock()
        for pool, t in list(self.watch_t.items()):
            idle = self.idle_s and now - self.last_push.get(pool, t) > self.idle_s
            if now - t <= self.ttl and not idle:
                continue
            for sid in self.subs.drop(pool):
                if self.ws is not None:
                    try:
                        self.ws.send(json.dumps(rws.account_unsubscribe_request(0, sid)))
                    except Exception:
                        pass
            sv, tv = self.vaults.pop(pool)
            self.tracker.unwatch(pool, sv, tv)
            self.trig.forget(pool)
            self.watch_t.pop(pool, None)
            self.last_push.pop(pool, None)
            self.stats["idle" if idle and now - t <= self.ttl else "expired"] += 1
        if self.max_slot:
            self.trig.flush(self.max_slot)

    def summary(self) -> str:
        s = self.stats
        return ("%s | pools queued=%d watched=%d live=%d peak=%d not_armed=%d no_vaults=%d expired=%d idle=%d full=%d "
                "reconnects=%d" % (self.trig.summary(), s["queued"], s["watched"], len(self.vaults), self.peak_live,
                                   s["not_armed"], s["no_vaults"], s["expired"], s["idle"], s["full"],
                                   s["reconnects"]))

    def _open(self):
        self.ws = self.connect(self.url)
        self.subs = rws.SubManager()                          # fresh ids per connection
        for pool in list(self.vaults):
            self._subscribe(pool)

    def run(self, stop=lambda: False) -> None:
        last_sum = self.clock()
        while not stop():
            try:
                if self.ws is None:
                    self._open()
                self.admit()
                text = self.ws.recv(0.05)
                t_end = self.clock() + self.drain_s           # bounded drain: a busy socket (many pools watched)
                while text is not None:                       # must not starve admit / expire / summary
                    self.handle(text)
                    if self.clock() >= t_end:
                        break
                    text = self.ws.recv(0.005)
                self.expire()
            except Exception as e:                            # drop + reconnect, keep the watched pools
                self.log("[dip] ws error %r -> reconnect" % (e,))
                if self.ws is not None:
                    self.ws.close()
                self.ws = None
                self.stats["reconnects"] += 1
                time.sleep(1.0)
            if self.clock() - last_sum >= self.summary_s:
                last_sum = self.clock()
                self.log(self.summary())
