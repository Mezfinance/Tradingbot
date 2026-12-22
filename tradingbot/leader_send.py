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
  leader_send.py race --n 20        DRY: prints what it would send. With --send and CONFIRM=1: tiny self-transfers
                                    (fee ~0.00001 SOL each, GRAD_KEY wallet) sent by turns via TPU only and via the
                                    staked RPC only; prints slots from send to landing per route.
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
FANOUT = 2                # leaders a tx goes to: current window + next
PREWARM = 3               # windows ahead kept connected (incl. current)
PING_S = 1.0
CONNECT_TIMEOUT_S = 2.0
LEADERS_AHEAD = 200
NODES_REFRESH_S = 300.0
SLOT_POLL_S = 2.0          # getSlot every 2 s (~43k credits/day); in between: wall-clock extrapolation + slot hint
MAX_EXTRAP_SLOTS = 8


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

    def __init__(self, rpc, slot_hint=None, clock=time.time, start=True):
        self.rpc = rpc if isinstance(rpc, Rpc) else Rpc(rpc)
        self.slot_hint, self.clock = slot_hint, clock
        self.rpc_slot, self.rpc_slot_t = 0, 0.0
        self.leaders = {}            # slot -> leader pubkey
        self.lead_lo = self.lead_hi = 0
        self.tpu = {}                # pubkey -> (ip, port)
        self.nodes_t = 0.0
        self.errors = 0
        self.last_error = None
        self._lock = threading.Lock()
        if start:
            threading.Thread(target=self._run, daemon=True, name="leader-tracker").start()

    # -- state ----------------------------------------------------------------------------------------------------
    def slot(self):
        """Best current slot: RPC processed slot advanced by wall time (~0.4 s / slot, at most MAX_EXTRAP_SLOTS),
        or the caller's hint (newest shred slot) when that is newer."""
        s = self.rpc_slot
        if s and self.rpc_slot_t:
            s += min(MAX_EXTRAP_SLOTS, int((self.clock() - self.rpc_slot_t) / 0.4))
        h = 0
        if self.slot_hint:
            try:
                h = int(self.slot_hint() or 0)
            except Exception:  # noqa: BLE001
                h = 0
        return max(s, h)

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
            self.rpc_slot, self.rpc_slot_t = s, self.clock()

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
        return dict(self.stats, conns_ok=ok, conns=len(self.conns),
                    hs_ms_med=round(statistics.median(hs), 1) if hs else None,
                    slot=self.tracker.slot(), tracker_errors=self.tracker.errors)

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
    tr = LeaderTracker(url, slot_hint=slot_hint)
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


def _cli_race(n, send):
    url = os.environ.get("RPC")
    k = os.environ.get("HELIUS_MAIN_KEY")
    if not url or not k:
        raise SystemExit("RPC / HELIUS_MAIN_KEY not set: run  set -a; . ~/.shredenv; set +a  first")
    if not HAVE_QUIC:
        raise SystemExit("aioquic not installed: ~/sv/bin/pip install aioquic")
    from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
    from solders.hash import Hash
    from solders.keypair import Keypair
    from solders.system_program import TransferParams, transfer
    from solders.transaction import Transaction
    kp = Keypair.from_bytes(bytes(json.load(open(_env("GRAD_KEY", "/root/grad_key.json")))))
    micro = _env("TPU_RACE_MICRO", 2_000_000, int)
    staked = Rpc("https://mainnet.helius-rpc.com/?api-key=" + k)
    rpc = Rpc(url)
    tr = LeaderTracker(url)
    ts = TpuSender(tr)
    time.sleep(3.0)                     # tracker + prewarm
    live = send and os.environ.get("CONFIRM") == "1"
    print("wallet %s | %d sends, alternating tpu / staked | micro %d | %s" % (
        str(kp.pubkey())[:8], n, micro, "LIVE" if live else "DRY (add --send and CONFIRM=1)"))
    res = {"tpu": [], "staked": []}
    for i in range(n):
        route = "tpu" if i % 2 == 0 else "staked"
        bh = Hash.from_string(rpc.call("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"])
        ixs = [set_compute_unit_limit(1_000), set_compute_unit_price(micro),
               transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=kp.pubkey(), lamports=i + 1))]
        tx = Transaction.new_signed_with_payer(ixs, kp.pubkey(), [kp], bh)
        raw, sig = bytes(tx), str(tx.signatures[0])
        s0 = tr.slot()
        if not live:
            print("  %2d %-6s would send at slot %s to %s" % (i, route, s0, ts.send.__name__ if route == "tpu" else "staked"))
            continue
        if route == "tpu":
            info = ts.send(raw)
        else:
            info = {"slot": s0}
            staked.call("sendTransaction", [base64.b64encode(raw).decode(),
                                            {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}])
        land = None
        t0 = time.time()
        while time.time() - t0 < 20:
            time.sleep(0.2)
            st = (rpc.call("getSignatureStatuses", [[sig]]) or {}).get("value") or [None]
            if st[0]:
                land = st[0].get("slot")
                break
        d = (land - info["slot"]) if land else None
        res[route].append(d)
        print("  %2d %-6s sent slot %s landed %s -> %s slots %s" % (
            i, route, info["slot"], land, d, json.dumps(info.get("leaders"))[:120] if route == "tpu" else ""))
        time.sleep(1.0)
    if live:
        for r, v in res.items():
            ok = [x for x in v if x is not None]
            print("%-6s landed %d/%d  slots send->land median %s  min %s  max %s" % (
                r, len(ok), len(v), statistics.median(ok) if ok else "-", min(ok) if ok else "-",
                max(ok) if ok else "-"))
        print("tpu sender:", json.dumps(ts.status()))
    return 0


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if a[0] == "leaders":
        return _cli_leaders()
    if a[0] == "race":
        n = int(a[a.index("--n") + 1]) if "--n" in a else 20
        return _cli_race(n, "--send" in a)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
