#!/usr/bin/env python3
"""Direct send to the slot leaders over QUIC (12-22, Jerome: 'send to leader, get the send latency down').

A standalone module so any runner on the box can import it (grad_arm ride buys now; the dip runner later, unchanged
for now). It sends the SAME signed tx straight to the TPU QUIC port of the current leader and the next leaders, beside
the existing staked RPC + Sender routes (never instead of them): one signature, so it lands once whichever route wins.

How it works
  LeaderTracker  current slot = max(getSlot processed polled every 2 s + wall-clock extrapolation, a slot hint the caller feeds, e.g. the
                 newest forwarded shred slot); leaders from getSlotLeaders (200 slots ahead, refreshed at half way);
                 TPU QUIC address per leader from getClusterNodes (field tpuQuic; refreshed every 5 min).
  TpuSender      own asyncio thread (aioquic). Keeps QUIC connections open to the leaders of the current window and
                 the next PREWARM windows (a QUIC handshake costs one round trip, so it is done before we need it) and
                 pings them every second. send(raw) writes the tx on one new unidirectional stream to each of the
                 FANOUT leaders (current + next), the same way Agave's own TPU client does. Never blocks the caller.

Our connection is UNSTAKED (self-signed ed25519 client cert from a throwaway key, no stake behind it). Stake-weighted
QoS: Agave 3.1+ keeps 2,000 unstaked connection slots per leader, 8 per IP; in normal load nothing is throttled, when
the leader's TPU passes ~95% of its max the share becomes stake-proportional and unstaked traffic can be paused
(Agave 4.1 proposal: 0 TPS while congested). Helius staked + Sender keep running for exactly that case.

Needs: pip install aioquic (pulls in cryptography). Without it the module loads and send() is a no-op with
available False, so a runner never breaks because of it.

CLI (RPC from env: set -a; . ~/.shredenv; set +a):
  leader_send.py leaders            next leaders, their TPU QUIC address, QUIC handshake ms from this box
  leader_send.py race --n 140       DRY: cost + plan. With --send and CONFIRM=1: tiny self-transfers (GRAD_KEY
                                    wallet) over 7 arms shuffled per round: tpu, staked, sender (swqos_only tip
                                    5,000), jito_min (tip 1,000) / jito_tip (TPU_RACE_JITO_TIP, default 100,000) via
                                    Jito sendTransaction bundleOnly, live3 (tpu + staked + sender at once = live ride
                                    buy), all (live3 + Jito). Prints the total cost first and refuses above
                                    TPU_RACE_MAX_SOL (0.01). Per send: slots + ms send -> first seen (signatureSubscribe,
                                    poll as fallback), landing leader, runs Jito?, block position.
  leader_send.py slots --secs 15    each slot source (rpc poll, ws slotSubscribe, tracker) minus a fresh getSlot.
  12-22 race read: tpu and staked both median 4 slots (live buys land 0-1 after the push), counted from the
  tracker's slot. Tracker now also reads a slotSubscribe WS (TPU_SLOT_WS=0 off), FANOUT 3 / PREWARM 4.
  12-22 slots read: rpc poll median -2 (to -5), ws +1; race 2: tpu 409 ms / staked 372 ms median, n 10 each = too
  few to call. s per slot is now measured (box: ~0.22 s, was assumed 0.4); race = 7 arms incl. Sender and Jito.
"""
import asyncio
import base64
import json
import os
import random
import socket
import statistics
import sys
import threading
import time
import urllib.request

try:                                               # optional: no aioquic -> TpuSender.available False
    from aioquic.asyncio import connect as _qconnect
    from aioquic.quic.configuration import QuicConfiguration
    HAVE_QUIC = True
except Exception:  # noqa: BLE001
    HAVE_QUIC = False

ALPN = "solana-tpu"
SLOTS_PER_LEADER = 4
FANOUT = 3                # leaders a tx goes to: current window + next 2 (12-22: a slot read a slot late still hits)
PREWARM = 4               # windows ahead kept connected (incl. current)
PING_S = 1.0
CONNECT_TIMEOUT_S = 2.0
LEADERS_AHEAD = 200
NODES_REFRESH_S = 300.0
SLOT_POLL_S = 2.0          # getSlot every 2 s (~43k credits/day); in between: wall-clock extrapolation + slot hint
MAX_EXTRAP_SLOTS = 8
WS_EXTRAP_SLOTS = 2        # a WS slot push is fresh: extrapolate it at most 2 slots
SLOT_S_START = 0.4         # s per slot until measured; 12-22 box read 0.22 s/slot (66 slots in 14.6 s), so the
                           # tracker measures it from its own getSlot polls (SLOT_S_MIN_SPAN_S apart) and uses that
SLOT_S_MIN_SPAN_S = 6.0
JITO_BE_DEFAULT = "https://frankfurt.mainnet.block-engine.jito.wtf"
JITO_MIN_TIP = 1_000       # lamports, Jito's minimum (docs.jito.wtf/lowlatencytxnsend)
SENDER_TIP = 5_000         # lamports, Helius Sender swqos_only minimum (as live ride buys)
SENDER_URL_DEFAULT = "http://fra-sender.helius-rpc.com/fast?swqos_only=true"
JITO_TIPS = ["96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
             "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
             "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
             "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"]
SENDER_TIPS = ["4ACfpUFoaSD9bfPdeu6DBt89gB6ENTeHBXCAi87NhDEE", "D2L6yPZ2FmmmTKPgzaMKdhu6EWZcTpLy1Vhx8uvZe7NZ",
               "9bnz4RShgq1hAnLnZbP8kbgBg1kEmcJBYQq3gQbmnSta", "5VY91ws6B2hMmBFRsXkoAAdsPHBJwRfBht4DXox3xkwn",
               "2nyhqdwKcJZR2vcqCyrYsaPVdAnFoJjiksCXJ7hfEYgD", "2q5pghRs6arqVjRvT5gfgWfWcHWmw1ZuCzphgd5KfWGJ",
               "wyvPkWjVZz1M8fHQnMMCDTQDbkManefNNhweYk5WkcF", "3KCKozbAaF75qEU33jtzozcJ29yJuaLJTy2jFdzUY8bT",
               "4vieeGHPYPG2MmyPRcYjdiDmmhN3ww7hsFNap8pVN3Ey", "4TQLFNWK8AovT1gFvda5jfw2oJeRMKEmw7aH6MGBJ3or"]
RACE_ARMS = ("tpu", "staked", "sender", "jito_min", "jito_tip", "live3", "all")


def _env(name, default, cast=str):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    try:
        return cast(v)
    except (TypeError, ValueError):
        return default


class Rpc:
    """Tiny JSON-RPC client with a kept-alive connection (stdlib)."""

    def __init__(self, url, timeout=5.0):
        self.url, self.timeout = url, timeout

    def call(self, method, params=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            out = json.loads(r.read())
        if out.get("error"):
            raise RuntimeError("%s: %s" % (method, str(out["error"])[:160]))
        return out.get("result")


class LeaderTracker:
    """Who leads now and next, and where their TPU QUIC port is."""

    def __init__(self, rpc, slot_hint=None, clock=time.time, start=True, ws_url=None):
        self.rpc = rpc if isinstance(rpc, Rpc) else Rpc(rpc)
        self.slot_hint, self.clock = slot_hint, clock
        self.rpc_slot, self.rpc_slot_t = 0, 0.0
        self.slot_s = float(os.environ.get("TPU_SLOT_S") or SLOT_S_START)   # measured from polls (refresh_slot)
        self._rate0 = None
        self.ws_slot, self.ws_slot_t = 0, 0.0      # 12-22: slotSubscribe push (freshest RPC-side source)
        self.ws_url, self.ws_errors, self.ws_last_error = ws_url, 0, None
        self.leaders = {}            # slot -> leader pubkey
        self.lead_lo = self.lead_hi = 0
        self.tpu = {}                # pubkey -> (ip, port)
        self.nodes_t = 0.0
        self.errors = 0
        self.last_error = None
        self._lock = threading.Lock()
        if start:
            threading.Thread(target=self._run, daemon=True, name="leader-tracker").start()
            if ws_url:
                threading.Thread(target=self._ws_run, daemon=True, name="leader-slot-ws").start()

    # -- state ----------------------------------------------------------------------------------------------------
    def slot(self):
        """Best current slot: RPC processed slot advanced by wall time (measured s / slot, at most MAX_EXTRAP_SLOTS),
        or the caller's hint (newest shred slot) when that is newer."""
        return max(self.sources().values())

    def sources(self):
        """Each slot source as it stands now: rpc (getSlot every 2 s + measured s/slot extrapolation), ws (slotSubscribe
        push + at most WS_EXTRAP_SLOTS), hint (caller's, e.g. newest forwarded shred slot). slot() = the max."""
        now = self.clock()
        s = self.rpc_slot
        if s and self.rpc_slot_t:
            s += min(MAX_EXTRAP_SLOTS, int((now - self.rpc_slot_t) / self.slot_s))
        w = self.ws_slot
        if w and self.ws_slot_t:
            w += min(WS_EXTRAP_SLOTS, int((now - self.ws_slot_t) / self.slot_s))
        h = 0
        if self.slot_hint:
            try:
                h = int(self.slot_hint() or 0)
            except Exception:  # noqa: BLE001
                h = 0
        return {"rpc": s, "ws": w, "hint": h}

    def windows(self, n, slot=None):
        """Distinct leaders for the window holding `slot` and the next n-1 windows: [(first_slot, pubkey, addr)]."""
        slot = slot if slot is not None else self.slot()
        out, seen = [], set()
        if not slot:
            return out
        w0 = slot - slot % SLOTS_PER_LEADER
        for k in range(n * 3):                  # a leader can hold several windows in a row: look further
            ws = w0 + k * SLOTS_PER_LEADER
            ld = self.leaders.get(ws) or self.leaders.get(ws + 1)
            if ld is None or ld in seen:
                continue
            seen.add(ld)
            out.append((ws, ld, self.tpu.get(ld)))
            if len(out) >= n:
                break
        return out

    # -- refresh --------------------------------------------------------------------------------------------------
    def refresh_slot(self):
        s = self.rpc.call("getSlot", [{"commitment": "processed"}])
        if isinstance(s, int):
            now = self.clock()
            self.rpc_slot, self.rpc_slot_t = s, now
            self.note_rate(s, now)

    def note_rate(self, s, now):
        """12-22: seconds per slot measured between polls >= SLOT_S_MIN_SPAN_S apart (EMA, clamped 0.1..0.6)."""
        if self._rate0 is None or s < self._rate0[0]:
            self._rate0 = (s, now)
            return
        s0, t0 = self._rate0
        if now - t0 >= SLOT_S_MIN_SPAN_S and s > s0:
            r = min(0.6, max(0.1, (now - t0) / (s - s0)))
            self.slot_s = r if self.slot_s == SLOT_S_START else 0.7 * self.slot_s + 0.3 * r
            self._rate0 = (s, now)

    def refresh_leaders(self, force=False):
        s = self.slot()
        if not s:
            return
        if not force and self.lead_hi and s < (self.lead_lo + self.lead_hi) // 2 and s >= self.lead_lo:
            return
        start = s - s % SLOTS_PER_LEADER
        got = self.rpc.call("getSlotLeaders", [start, LEADERS_AHEAD])
        if isinstance(got, list) and got:
            with self._lock:
                self.leaders = {start + i: ld for i, ld in enumerate(got)}
                self.lead_lo, self.lead_hi = start, start + len(got)

    def refresh_nodes(self, force=False):
        if not force and self.clock() - self.nodes_t < NODES_REFRESH_S:
            return
        nodes = self.rpc.call("getClusterNodes") or []
        tpu = {}
        for n in nodes:
            a = n.get("tpuQuic")
            if not a and n.get("tpu"):                       # older nodes: QUIC = UDP TPU port + 6
                h, _, p = n["tpu"].rpartition(":")
                a = "%s:%d" % (h, int(p) + 6) if p.isdigit() else None
            if a:
                h, _, p = a.rpartition(":")
                if p.isdigit():
                    tpu[n.get("pubkey")] = (h.strip("[]"), int(p))
        if tpu:
            self.tpu, self.nodes_t = tpu, self.clock()

    def on_ws_message(self, text):
        """slotSubscribe notification -> ws_slot (newest wins)."""
        try:
            m = json.loads(text)
        except (TypeError, ValueError):
            return
        r = ((m.get("params") or {}).get("result")) if isinstance(m, dict) else None
        s = r.get("slot") if isinstance(r, dict) else None
        if isinstance(s, int) and s > self.ws_slot:
            self.ws_slot, self.ws_slot_t = s, self.clock()

    def _ws_run(self):
        """Own WS (slotSubscribe) so the tracker never waits on a 2 s getSlot poll; reconnects with backoff."""
        back = 1.0
        while True:
            ws = None
            try:
                ws = _ws_connect(self.ws_url)
                ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "slotSubscribe"}))
                back = 1.0
                while True:
                    txt = ws.recv(30.0)
                    if txt is None:
                        raise RuntimeError("no slot push in 30 s")
                    self.on_ws_message(txt)
            except Exception as e:  # noqa: BLE001
                self.ws_errors += 1
                self.ws_last_error = repr(e)[:160]
            finally:
                if ws is not None:
                    ws.close()
            time.sleep(back)
            back = min(30.0, back * 2)

    def _run(self):
        while True:
            try:
                self.refresh_slot()
                self.refresh_nodes()
                self.refresh_leaders()
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                self.last_error = repr(e)[:160]
                time.sleep(1.0)
            time.sleep(SLOT_POLL_S)


class _WS:
    """Minimal sync WS client: websocket-client or the websockets sync client, whichever the box has."""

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
        except Exception:  # noqa: BLE001
            pass


def _ws_connect(url):
    return _WS(url)


def ws_url_from_env(env=None):
    """WS_ENDPOINT / HELIUS_WS_URL, else wss://mainnet.helius-rpc.com from HELIUS_API_KEY; None if none (WS off)."""
    env = os.environ if env is None else env
    if str(env.get("TPU_SLOT_WS", "1")) == "0":
        return None
    url = env.get("WS_ENDPOINT") or env.get("HELIUS_WS_URL")
    if url:
        return url
    k = env.get("HELIUS_API_KEY")
    return ("wss://mainnet.helius-rpc.com/?api-key=" + k) if k else None


def _client_identity():
    """Throwaway ed25519 key + self-signed cert (unstaked: the key holds no stake)."""
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.x509.oid import NameOID
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Solana node")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, None))
    return cert, key


class TpuSender:
    """QUIC sends to the leaders' TPU ports from one background asyncio loop."""

    def __init__(self, tracker, fanout=None, prewarm=None, log=None, start=True):
        self.tracker = tracker
        self.fanout = fanout or _env("TPU_FANOUT", FANOUT, int)
        self.prewarm = max(self.fanout, prewarm or _env("TPU_PREWARM", PREWARM, int))
        self.log = log or (lambda s: None)
        self.available = HAVE_QUIC
        self.conns = {}          # addr -> {"proto", "state", "t_ok", "hs_ms", "err", "cm"}
        self.stats = {"sends": 0, "streams": 0, "no_addr": 0, "not_ready": 0, "stream_err": 0,
                      "connects": 0, "connect_fail": 0}
        self.loop = None
        if not self.available:
            return
        self.cfg_cert = _client_identity()
        if start:
            ready = threading.Event()
            threading.Thread(target=self._thread, args=(ready,), daemon=True, name="tpu-sender").start()
            ready.wait(5)

    # -- public (any thread) --------------------------------------------------------------------------------------
    def send(self, raw):
        """raw: signed tx bytes or base64 str. Returns at once with where it goes:
        {"leaders": [[first_slot, pubkey[:8], "ip:port", ready]], "slot": s} (ready = connection open at send)."""
        if isinstance(raw, str):
            raw = base64.b64decode(raw)
        s = self.tracker.slot()
        tg = self.tracker.windows(self.fanout, s)
        info = {"slot": s, "leaders": [[w, (ld or "")[:8], ("%s:%d" % a) if a else None,
                                        bool(a and (self.conns.get(a) or {}).get("state") == "ok")]
                                       for w, ld, a in tg]}
        if not self.available or self.loop is None:
            info["error"] = "aioquic not installed" if not self.available else "loop not running"
            return info
        self.stats["sends"] += 1
        addrs = [a for _w, _ld, a in tg if a]
        self.stats["no_addr"] += len(tg) - len(addrs)
        self.loop.call_soon_threadsafe(self._send_now, raw, addrs)
        return info

    def status(self):
        ok = sum(1 for c in self.conns.values() if c.get("state") == "ok")
        hs = [c["hs_ms"] for c in self.conns.values() if c.get("hs_ms") is not None]
        src = self.tracker.sources()
        return dict(self.stats, conns_ok=ok, conns=len(self.conns),
                    hs_ms_med=round(statistics.median(hs), 1) if hs else None,
                    slot=max(src.values()), slot_rpc=src["rpc"], slot_ws=src["ws"], slot_hint=src["hint"],
                    slot_s=round(self.tracker.slot_s, 3), tracker_errors=self.tracker.errors,
                    ws_errors=self.tracker.ws_errors)

    # -- loop thread ----------------------------------------------------------------------------------------------
    def _thread(self, ready):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.create_task(self._maintain())
        ready.set()
        self.loop.run_forever()

    def _config(self):
        cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN], idle_timeout=10.0,
                                max_datagram_size=1350)
        cfg.verify_mode = __import__("ssl").CERT_NONE
        cfg.certificate, cfg.private_key = self.cfg_cert
        cfg.server_name = "connect"
        return cfg

    async def _connect(self, addr):
        c = self.conns[addr]
        t = time.time()
        self.stats["connects"] += 1
        try:
            cm = _qconnect(addr[0], addr[1], configuration=self._config(), wait_connected=True)
            proto = await asyncio.wait_for(cm.__aenter__(), CONNECT_TIMEOUT_S)
            c.update(proto=proto, cm=cm, state="ok", t_ok=time.time(), hs_ms=round(1000 * (time.time() - t), 1))
            for raw in c.pop("pending", []):         # sends that came in while connecting
                self._stream(addr, raw)
        except Exception as e:  # noqa: BLE001
            self.stats["connect_fail"] += 1
            c.update(state="fail", err=repr(e)[:120], t_fail=time.time(), proto=None, pending=[])

    def _stream(self, addr, raw):
        c = self.conns.get(addr) or {}
        p = c.get("proto")
        if p is None:
            return False
        try:
            q = p._quic
            sid = q.get_next_available_stream_id(is_unidirectional=True)
            q.send_stream_data(sid, raw, end_stream=True)
            p.transmit()
            self.stats["streams"] += 1
            return True
        except Exception as e:  # noqa: BLE001
            self.stats["stream_err"] += 1
            c.update(state="fail", err=repr(e)[:120], t_fail=time.time(), proto=None)
            return False

    def _send_now(self, raw, addrs):
        for a in addrs:
            c = self.conns.get(a)
            if c and c.get("state") == "ok":
                self._stream(a, raw)
                continue
            self.stats["not_ready"] += 1
            if c is None or (c.get("state") == "fail" and time.time() - c.get("t_fail", 0) > 0.5):
                c = self.conns[a] = {"state": "connecting", "pending": [raw]}
                self.loop.create_task(self._connect(a))
            elif c.get("state") == "connecting":
                c.setdefault("pending", []).append(raw)

    async def _maintain(self):
        last_ping = 0.0
        while True:
            try:
                want = {a for _w, _ld, a in self.tracker.windows(self.prewarm) if a}
                for a in want:
                    c = self.conns.get(a)
                    if c is None or (c.get("state") == "fail" and time.time() - c.get("t_fail", 0) > 2.0):
                        self.conns[a] = {"state": "connecting"}
                        self.loop.create_task(self._connect(a))
                now = time.time()
                for a, c in list(self.conns.items()):
                    if a in want:
                        c["t_want"] = now
                        continue
                    if now - c.get("t_want", now) > 10.0 or c.get("state") == "fail":
                        await self._close(a)
                if now - last_ping >= PING_S:
                    last_ping = now
                    for a, c in list(self.conns.items()):
                        p = c.get("proto")
                        if p is not None and c.get("state") == "ok":
                            try:
                                p._quic.send_ping(random.getrandbits(32))
                                p.transmit()
                            except Exception as e:  # noqa: BLE001
                                c.update(state="fail", err=repr(e)[:120], t_fail=now, proto=None)
            except Exception as e:  # noqa: BLE001
                self.log("[tpu] maintain error %r" % (e,))
            await asyncio.sleep(0.1)

    async def _close(self, a):
        c = self.conns.pop(a, None) or {}
        cm = c.get("cm")
        if cm is not None and c.get("state") == "ok":
            try:
                await asyncio.wait_for(cm.__aexit__(None, None, None), 1.0)
            except Exception:  # noqa: BLE001
                pass


def from_env(rpc_url=None, slot_hint=None, log=None):
    """TpuSender from env (RPC url from the arg or env RPC); None without a url."""
    url = rpc_url or os.environ.get("RPC")
    if not url:
        return None
    tr = LeaderTracker(url, slot_hint=slot_hint, ws_url=ws_url_from_env())
    return TpuSender(tr, log=log)


# -- CLI ------------------------------------------------------------------------------------------------------------
def _cli_leaders():
    url = os.environ.get("RPC")
    if not url:
        raise SystemExit("RPC not set: run  set -a; . ~/.shredenv; set +a  first")
    tr = LeaderTracker(url, start=False)
    tr.refresh_slot()
    tr.refresh_nodes(force=True)
    tr.refresh_leaders(force=True)
    print("aioquic %s | slot %s | nodes with TPU QUIC %d" % ("yes" if HAVE_QUIC else "NOT INSTALLED", tr.slot(),
                                                             len(tr.tpu)))
    ts = TpuSender(tr, start=HAVE_QUIC)
    rows = tr.windows(8)
    if HAVE_QUIC:
        for _w, _ld, a in rows:
            if a and a not in ts.conns:
                ts.conns[a] = {"state": "connecting"}
                asyncio.run_coroutine_threadsafe(ts._connect(a), ts.loop)
        time.sleep(CONNECT_TIMEOUT_S + 0.5)
    print("window_slot  leader    tpu_quic               quic_handshake_ms")
    for w, ld, a in rows:
        c = ts.conns.get(a) or {}
        hs = c.get("hs_ms") if c.get("state") == "ok" else ("FAIL " + (c.get("err") or "")[:60] if c else "-")
        print("%-11s  %-8s  %-21s  %s" % (w, (ld or "")[:8], ("%s:%d" % a) if a else "no address", hs))
    return 0


def _cli_slots(secs):
    """12-22: how far each slot source sits behind a fresh getSlot (processed), every 0.5 s."""
    url = os.environ.get("RPC")
    if not url:
        raise SystemExit("RPC not set: run  set -a; . ~/.shredenv; set +a  first")
    rpc = Rpc(url)
    tr = LeaderTracker(url, ws_url=ws_url_from_env())
    time.sleep(3.0)
    print("ws %s" % ("on" if tr.ws_url else "OFF (no WS_ENDPOINT / HELIUS_WS_URL / HELIUS_API_KEY)"))
    print("  t_s  getSlot  rpc-x  ws-x  tracker-x  getSlot_ms   (x = source minus a fresh getSlot; - = behind)")
    rows = {"rpc": [], "ws": [], "tracker": []}
    t0 = time.time()
    while time.time() - t0 < secs:
        src = tr.sources()
        t = time.time()
        g = rpc.call("getSlot", [{"commitment": "processed"}])
        ms = 1000 * (time.time() - t)
        d = {"rpc": src["rpc"] - g, "ws": (src["ws"] - g) if src["ws"] else None, "tracker": max(src.values()) - g}
        for k, v in d.items():
            if v is not None:
                rows[k].append(v)
        print("%5.1f  %s  %5s  %4s  %9s  %8.0f" % (t - t0, g, d["rpc"], d["ws"] if d["ws"] is not None else "-",
                                                   d["tracker"], ms))
        time.sleep(0.5)
    for k, v in rows.items():
        if v:
            print("%-8s vs getSlot: median %+.1f  min %+d  max %+d  (n %d)" % (k, statistics.median(v), min(v),
                                                                              max(v), len(v)))
    print("ws errors %d %s" % (tr.ws_errors, tr.ws_last_error or ""))
    return 0


class SigWatch:
    """12-22: signatureSubscribe (processed) on one WS: the time each signature is first reported processed, on a
    finer clock than a 50 ms getSignatureStatuses poll. subscribe(sig) BEFORE the send; seen[sig] = (t, slot)."""

    def __init__(self, url):
        self.url, self.seen, self.errors, self.last_error = url, {}, 0, None
        self._req, self._subs, self._acks = {}, {}, {}
        self._n, self._lock, self.ws = 100, threading.Lock(), None
        if url:
            try:
                self.ws = _ws_connect(url)
                threading.Thread(target=self._read, daemon=True, name="sig-watch").start()
            except Exception as e:  # noqa: BLE001
                self.errors, self.last_error, self.ws = 1, repr(e)[:160], None

    def subscribe(self, sig, wait_s=1.0):
        if self.ws is None:
            return False
        with self._lock:
            self._n += 1
            rid = self._n
            self._req[rid] = sig
            ev = self._acks[rid] = threading.Event()
        try:
            self.ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": "signatureSubscribe",
                                     "params": [sig, {"commitment": "processed"}]}))
        except Exception as e:  # noqa: BLE001
            self.errors, self.last_error = self.errors + 1, repr(e)[:160]
            return False
        return ev.wait(wait_s)

    def on_message(self, text, now=None):
        now = time.time() if now is None else now
        try:
            m = json.loads(text)
        except (TypeError, ValueError):
            return
        if not isinstance(m, dict):
            return
        if "id" in m and m.get("id") in self._req:
            with self._lock:
                sig = self._req.pop(m["id"])
                if isinstance(m.get("result"), int):
                    self._subs[m["result"]] = sig
                ev = self._acks.pop(m["id"], None)
            if ev:
                ev.set()
            return
        pr = m.get("params") or {}
        sig = self._subs.get(pr.get("subscription"))
        if sig and sig not in self.seen:
            slot = ((pr.get("result") or {}).get("context") or {}).get("slot")
            self.seen[sig] = (now, slot)

    def _read(self):
        while self.ws is not None:
            try:
                txt = self.ws.recv(30.0)
            except Exception as e:  # noqa: BLE001
                self.errors, self.last_error = self.errors + 1, repr(e)[:160]
                return
            if txt is not None:
                self.on_message(txt)


def race_cost(n, micro, cu, jito_tip):
    """Upper bound in lamports of a race of n sends spread evenly over RACE_ARMS (every send landing)."""
    per = {"tpu": 0, "staked": 0, "sender": SENDER_TIP, "jito_min": JITO_MIN_TIP, "jito_tip": jito_tip,
           "live3": SENDER_TIP, "all": SENDER_TIP + JITO_MIN_TIP}
    fee = 5_000 + (micro * cu + 999_999) // 1_000_000
    k = -(-n // len(RACE_ARMS))
    return sum(k * (fee + per[a]) for a in RACE_ARMS), fee, per


def _post(url, payload, timeout=5.0):
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get(url, timeout=8.0):
    req = urllib.request.Request(url, headers={"User-Agent": "leader-send/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _jito_leaders(rpc):
    """node pubkey -> running Jito? from Jito's public validator list (by vote account) + getVoteAccounts."""
    try:
        v = _get("https://kobe.mainnet.jito.network/api/v1/validators")
        vals = v.get("validators") if isinstance(v, dict) else v
        jv = {x.get("vote_account"): bool(x.get("running_jito")) for x in vals or [] if isinstance(x, dict)}
        va = rpc.call("getVoteAccounts") or {}
        out = {}
        for x in (va.get("current") or []) + (va.get("delinquent") or []):
            if x.get("votePubkey") in jv:
                out[x.get("nodePubkey")] = jv[x["votePubkey"]]
        return out, None
    except Exception as e:  # noqa: BLE001
        return {}, repr(e)[:120]


def _q(v, f):
    v = sorted(v)
    return v[min(len(v) - 1, int(f * len(v)))] if v else None


def _boot_diff(a, b, k=2000, seed=7):
    """90% bootstrap range of median(a) - median(b)."""
    if len(a) < 3 or len(b) < 3:
        return None
    rnd = random.Random(seed)
    d = sorted(statistics.median(rnd.choices(a, k=len(a))) - statistics.median(rnd.choices(b, k=len(b)))
               for _ in range(k))
    return d[int(0.05 * k)], d[int(0.95 * k)]


def _cli_race(n, send):
    """12-22 four routes + combos, measure only: tiny self-transfers, one arm per send, arms shuffled per round so
    each sees similar leaders. Arms: tpu (direct QUIC), staked (Helius staked RPC), sender (Helius Sender
    swqos_only + 5,000 lamport tip, as live), jito_min / jito_tip (Jito sendTransaction bundleOnly, tip 1,000 /
    TPU_RACE_JITO_TIP), live3 (same tx to tpu + staked + sender at once = live ride buy), all (live3 + Jito)."""
    url = os.environ.get("RPC")
    k = os.environ.get("HELIUS_MAIN_KEY")
    if not url or not k:
        raise SystemExit("RPC / HELIUS_MAIN_KEY not set: run  set -a; . ~/.shredenv; set +a  first")
    if not HAVE_QUIC:
        raise SystemExit("aioquic not installed: ~/sv/bin/pip install aioquic")
    from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
    from solders.hash import Hash
    from solders.keypair import Keypair
    from solders.pubkey import Pubkey
    from solders.system_program import TransferParams, transfer
    from solders.transaction import Transaction
    kp = Keypair.from_bytes(bytes(json.load(open(_env("GRAD_KEY", "/root/grad_key.json")))))
    micro = _env("TPU_RACE_MICRO", 2_000_000, int)
    cu = 1_400
    jito_tip = _env("TPU_RACE_JITO_TIP", 100_000, int)
    cap_sol = _env("TPU_RACE_MAX_SOL", 0.01, float)
    jito_url = _env("JITO_BE", JITO_BE_DEFAULT).rstrip("/") + "/api/v1/transactions?bundleOnly=true"
    sender_url = os.environ.get("GRAD_SENDER_URL", "").strip() or SENDER_URL_DEFAULT
    if not sender_url.startswith("http"):
        sender_url = "http://%s-sender.helius-rpc.com/fast?swqos_only=true" % sender_url
    staked = Rpc("https://mainnet.helius-rpc.com/?api-key=" + k)
    rpc = Rpc(url)
    total, fee, per = race_cost(n, micro, cu, jito_tip)
    floor = None
    try:
        tf = _get("https://bundles.jito.wtf/api/v1/bundles/tip_floor")
        tf = tf[0] if isinstance(tf, list) and tf else tf
        floor = {q: tf.get("landed_tips_%s_percentile" % q) for q in ("50th", "75th", "95th")}
    except Exception as e:  # noqa: BLE001
        floor = {"error": repr(e)[:80]}
    live = send and os.environ.get("CONFIRM") == "1"
    print("wallet %s | %d sends over %d arms (%s) | micro %d cu %d | fee/send %d lamports" % (
        str(kp.pubkey())[:8], n, len(RACE_ARMS), ",".join(RACE_ARMS), micro, cu, fee))
    print("tips (lamports): %s | jito tip floor now (SOL): %s" % (json.dumps(per), json.dumps(floor)))
    print("jito %s | sender %s" % (jito_url.split("?")[0], sender_url.split("?")[0]))
    print("COST if every send lands: %d lamports = %.6f SOL (cap TPU_RACE_MAX_SOL %.4f) -> %s" % (
        total, total / 1e9, cap_sol, "OK" if total / 1e9 <= cap_sol else "REFUSED"))
    if total / 1e9 > cap_sol:
        raise SystemExit("cost over the cap: lower --n or TPU_RACE_JITO_TIP, or raise TPU_RACE_MAX_SOL")
    tr = LeaderTracker(url, ws_url=ws_url_from_env())
    ts = TpuSender(tr)
    sw = SigWatch(ws_url_from_env({**os.environ, "TPU_SLOT_WS": "1"}))
    jl, jl_err = _jito_leaders(rpc)
    time.sleep(3.0)                     # tracker + prewarm
    print("sig watch %s | jito validator map %d nodes %s | slot ws %s | %s" % (
        "on" if sw.ws else "OFF (poll only)", len(jl), jl_err or "", "on" if tr.ws_url else "OFF",
        "LIVE" if live else "DRY (add --send and CONFIRM=1)"))
    print("  slot = fresh getSlot (processed) before the send; ms = send -> first seen (sub = signatureSubscribe, "
          "poll = getSignatureStatuses every 50 ms); pos = index in the block / block size")
    rounds = -(-n // len(RACE_ARMS))
    plan, rnd = [], random.Random(int(time.time()))
    for _ in range(rounds):
        r = list(RACE_ARMS)
        rnd.shuffle(r)
        plan += r
    plan = plan[:n]
    rows, last_jito = [], -9.0
    for i, arm in enumerate(plan):
        bh = Hash.from_string(rpc.call("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"])
        ixs = [set_compute_unit_limit(cu), set_compute_unit_price(micro),
               transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=kp.pubkey(), lamports=i + 1))]
        if arm in ("sender", "live3", "all"):
            ixs.append(transfer(TransferParams(from_pubkey=kp.pubkey(), lamports=SENDER_TIP,
                                               to_pubkey=Pubkey.from_string(rnd.choice(SENDER_TIPS)))))
        jt = {"jito_min": JITO_MIN_TIP, "jito_tip": jito_tip, "all": JITO_MIN_TIP}.get(arm)
        if jt:
            ixs.append(transfer(TransferParams(from_pubkey=kp.pubkey(), lamports=jt,
                                               to_pubkey=Pubkey.from_string(rnd.choice(JITO_TIPS)))))
        tx = Transaction.new_signed_with_payer(ixs, kp.pubkey(), [kp], bh)
        raw, sig = bytes(tx), str(tx.signatures[0])
        b64 = base64.b64encode(raw).decode()
        if not live:
            print("  %3d %-8s would send (%d bytes)" % (i, arm, len(raw)))
            continue
        if jt:                                          # Jito default limit: 1 request / s / IP / region
            while time.time() - last_jito < 1.1:
                time.sleep(0.05)
        subbed = sw.subscribe(sig)
        g = rpc.call("getSlot", [{"commitment": "processed"}])
        trk = max(tr.sources().values()) - g
        errs, info = [], {}
        t_send = time.time()
        if arm in ("tpu", "live3", "all"):
            info = ts.send(raw) or {}

        def _bg(name, fn):
            def run():
                try:
                    out = fn()
                    if isinstance(out, dict) and out.get("error"):
                        errs.append("%s %s" % (name, str(out["error"])[:80]))
                except Exception as e:  # noqa: BLE001
                    errs.append("%s %s" % (name, repr(e)[:80]))
            th = threading.Thread(target=run, daemon=True)
            th.start()
            return th
        ths = []
        prm = [b64, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}]
        if arm in ("staked", "live3", "all"):
            ths.append(_bg("staked", lambda: staked.call("sendTransaction", prm)))
        if arm in ("sender", "live3", "all"):
            ths.append(_bg("sender", lambda: _post(sender_url, {"jsonrpc": "2.0", "id": 1, "method":
                                                                "sendTransaction", "params": prm})))
        if jt:
            last_jito = t_send
            ths.append(_bg("jito", lambda: _post(jito_url, {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                                                            "params": [b64, {"encoding": "base64"}]})))
        land, ms_poll = None, None
        while time.time() - t_send < 15:
            time.sleep(0.05)
            if sig in sw.seen and land is None:
                land = sw.seen[sig][1]
            st = (rpc.call("getSignatureStatuses", [[sig]]) or {}).get("value") or [None]
            if st[0]:
                land, ms_poll = st[0].get("slot"), round(1000 * (time.time() - t_send))
                break
        for th in ths:
            th.join(2.0)
        sub = sw.seen.get(sig)
        ms_sub = round(1000 * (sub[0] - t_send)) if sub else None
        ms = ms_sub if ms_sub is not None else ms_poll
        d = (land - g) if land else None
        lld = (tr.leaders.get(land) or tr.leaders.get(land - land % SLOTS_PER_LEADER) or "") if land else ""
        tg = [x[1] for x in info.get("leaders") or []]
        hit = (("tgt#%d" % (tg.index(lld) + 1)) if lld in tg else "NOT tgt") if (land and tg) else ""
        jito_ld = jl.get(lld) if lld else None
        rows.append({"arm": arm, "sig": sig, "slot": g, "trk": trk, "land": land, "d": d, "ms": ms,
                     "ms_sub": ms_sub, "ms_poll": ms_poll, "leader": lld, "jito": jito_ld, "hit": hit,
                     "errs": errs, "subbed": subbed})
        print("  %3d %-8s slot %s trk %+d land %s -> %s slots | ms sub %s poll %s | leader %s jito %s %s %s" % (
            i, arm, g, trk, land, d, ms_sub, ms_poll, lld[:8], {True: "yes", False: "NO", None: "?"}[jito_ld],
            hit, ("ERR " + "; ".join(errs)) if errs else ""))
        time.sleep(0.6)
    if not live:
        return 0
    # block position, after the sends so it never delays them
    blocks = {}
    for r in rows:
        s = r["land"]
        if s and s not in blocks:
            try:
                b = rpc.call("getBlock", [s, {"transactionDetails": "signatures", "rewards": False,
                                              "commitment": "confirmed", "maxSupportedTransactionVersion": 0}])
                blocks[s] = (b or {}).get("signatures") or []
            except Exception:  # noqa: BLE001
                blocks[s] = []
        sg = blocks.get(s) or []
        r["pos"] = (sg.index(r["sig"]), len(sg)) if r["sig"] in sg else None
    print("\nper arm (ms = sub where seen, else poll; pos = median position as % of the block; p90 = 90th pct)")
    print("  arm       landed   slots med/p90/max   ms med/p90/max     pos%% med  jito-leader landed  ERR sends")
    base = [r["ms"] for r in rows if r["arm"] == "staked" and r["ms"] is not None]
    for a in RACE_ARMS:
        v = [r for r in rows if r["arm"] == a]
        if not v:
            continue
        ok = [r for r in v if r["land"]]
        sl, mss = [r["d"] for r in ok], [r["ms"] for r in ok if r["ms"] is not None]
        ps = [100.0 * r["pos"][0] / max(1, r["pos"][1]) for r in ok if r.get("pos")]
        jy = sum(1 for r in ok if r["jito"] is True)
        jn = sum(1 for r in ok if r["jito"] is False)
        bd = _boot_diff(mss, base) if a != "staked" else None
        print("  %-9s %2d/%-2d   %s/%s/%s           %s/%s/%s   %s   yes %d no %d ?%d   %d%s" % (
            a, len(ok), len(v), statistics.median(sl) if sl else "-", _q(sl, 0.9), max(sl) if sl else "-",
            statistics.median(mss) if mss else "-", _q(mss, 0.9), max(mss) if mss else "-",
            ("%.0f" % statistics.median(ps)) if ps else "-", jy, jn, len(ok) - jy - jn,
            sum(1 for r in v if r["errs"]),
            ("   vs staked ms median diff 90%% [%+.0f, %+.0f]" % bd) if bd else ""))
    for a in ("jito_min", "jito_tip", "all"):
        ok = [r for r in rows if r["arm"] == a and r["land"]]
        for flag, lab in ((True, "jito leader"), (False, "non-jito leader")):
            m = [r["ms"] for r in ok if r["jito"] is flag and r["ms"] is not None]
            if m:
                print("  %-9s on %-15s n %2d  ms median %s" % (a, lab, len(m), statistics.median(m)))
    miss = [r for r in rows if not r["land"]]
    if miss:
        print("not landed in 15 s: " + ", ".join("%s(%s)" % (r["arm"], "; ".join(r["errs"]) or "no error")
                                                 for r in miss))
    print("sig watch errors %d %s | tpu sender: %s" % (sw.errors, sw.last_error or "", json.dumps(ts.status())))
    return 0


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if a[0] == "leaders":
        return _cli_leaders()
    if a[0] == "slots":
        return _cli_slots(float(a[a.index("--secs") + 1]) if "--secs" in a else 15.0)
    if a[0] == "race":
        n = int(a[a.index("--n") + 1]) if "--n" in a else 140
        return _cli_race(n, "--send" in a)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
