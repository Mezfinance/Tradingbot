#!/usr/bin/env python3
"""gradfeedlat.py (12-22, Jerome: 'shreds didn't get us faster than ws? that seems weird'). READ-ONLY.

Does our shred feed (proxy -> run_localshred --grad 1 -> grad_watch decode -> UDP 127.0.0.1:47311 -> grad_arm) see a
curve trade before Helius's processed WS push of the same curve in the same slot? Nothing on the live sniper or the
feed is touched:
  * shred side: a packet socket on lo with a kernel filter for UDP dst port 47311 copies every message grad_watch
    forwards to grad_arm (grad_arm still gets them). Each message carries w = wall time the runner DECODED that tx and
    ms = ms after the first decoded tx of its slot (so w - ms/1000 = when the runner decoded the slot's first tx).
    Only top-level pump curve buys (cb), migrations (mig) and CPI touches of watched curves are forwarded.
  * WS side: our own Helius WS (same url and same programSubscribe curve filter as grad_arm, byte29 < --byte29),
    plus slotSubscribe and slotsUpdatesSubscribe (firstShredReceived / completed / frozen, if Helius serves it).
  * CPU: run_localshred, grad_arm and the busiest processes' CPU over the run (/proc).
Raw events are appended to gradfeedlat-raw.jsonl as they arrive (checkpoint); `report` re-reads it.

Run (root, RPC env not needed, WS url from ~/.shredenv like grad_arm):
  cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u gradfeedlat.py run --secs 300 > feedlat1.txt
  ~/sv/bin/python gradfeedlat.py report [raw.jsonl]
"""
import ctypes
import json
import os
import socket
import statistics
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PORT = int(os.environ.get("GRAD_SHRED_PORT", "47311"))
RAW = os.path.join(HERE, "gradfeedlat-raw.jsonl")
_lock = threading.Lock()


def _write(fh, row):
    with _lock:
        fh.write(json.dumps(row, separators=(",", ":")) + "\n")


# -- shred side: copy of the UDP forward on lo -----------------------------------------------------------------------
def bpf_udp_dport(port):
    """Classic BPF: IPv4, UDP, not a fragment, dst port == port (14-byte link header, as Linux lo)."""
    ins = [(0x28, 0, 0, 12), (0x15, 0, 8, 0x0800), (0x30, 0, 0, 23), (0x15, 0, 6, 17), (0x28, 0, 0, 20),
           (0x45, 4, 0, 0x1FFF), (0xB1, 0, 0, 14), (0x48, 0, 0, 16), (0x15, 0, 1, port), (0x06, 0, 0, 65535),
           (0x06, 0, 0, 0)]
    return b"".join(struct.pack("HBBI", *x) for x in ins), len(ins)


def parse_lo_frame(frame):
    """Ethernet-like lo frame -> UDP payload (bytes) or None."""
    if len(frame) < 34 or frame[12:14] != b"\x08\x00":
        return None
    ihl = (frame[14] & 0x0F) * 4
    return frame[14 + ihl + 8:]


def sniff_lo(fh, stop, port=PORT):  # pragma: no cover - raw socket
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    prog, n = bpf_udp_dport(port)
    buf = ctypes.create_string_buffer(prog)
    fprog = struct.pack("HL", n, ctypes.addressof(buf))
    s.setsockopt(socket.SOL_SOCKET, 26, fprog)          # SO_ATTACH_FILTER
    s.bind(("lo", 0))
    s.settimeout(0.5)
    while not stop.is_set():
        try:
            frame, addr = s.recvfrom(65535)
        except socket.timeout:
            continue
        t = time.time()
        if len(addr) > 2 and addr[2] == 4:              # PACKET_OUTGOING: lo shows each packet twice
            continue
        p = parse_lo_frame(frame)
        if not p:
            continue
        try:
            m = json.loads(p)
        except ValueError:
            continue
        _write(fh, {"src": "shred", "t": round(t, 4), "k": m.get("k"), "s": m.get("s"), "w": m.get("w"),
                    "ms": m.get("ms"), "n": m.get("n"), "curve": m.get("curve"), "kind": m.get("kind"),
                    "user": (m.get("user") or m.get("p") or "")[:8]})


# -- WS side ---------------------------------------------------------------------------------------------------------
def ws_loop(fh, stop, byte29, log=print):  # pragma: no cover - box I/O
    import dip_feed  # type: ignore
    import grad_curve as gcv  # type: ignore
    url = dip_feed.ws_url_from_env()
    ws = dip_feed.ws_connect(url)
    frames = gcv.subscribe_frames(byte29)
    for f in frames:
        ws.send(json.dumps(f))
    ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "slotSubscribe"}))
    ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "slotsUpdatesSubscribe"}))
    subs = {}
    while not stop.is_set():
        txt = ws.recv(1.0)
        t = time.time()
        if txt is None:
            continue
        try:
            m = json.loads(txt)
        except ValueError:
            continue
        if "id" in m:
            subs[m.get("result")] = m.get("id")
            if m.get("error"):
                _write(fh, {"src": "ws_err", "t": t, "id": m.get("id"), "err": str(m["error"])[:160]})
            continue
        meth, pr = m.get("method"), m.get("params") or {}
        r = pr.get("result") or {}
        if meth == "programNotification":
            v = r.get("value") or {}
            _write(fh, {"src": "ws", "t": round(t, 4), "curve": v.get("pubkey"),
                        "s": (r.get("context") or {}).get("slot")})
        elif meth == "slotNotification":
            _write(fh, {"src": "slot", "t": round(t, 4), "s": r.get("slot")})
        elif meth == "slotsUpdatesNotification":
            _write(fh, {"src": "slotup", "t": round(t, 4), "s": r.get("slot"), "type": r.get("type"),
                        "ts": r.get("timestamp")})
    ws.close()


# -- CPU -------------------------------------------------------------------------------------------------------------
def _procs():
    out = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % pid) as f:
                st = f.read()
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        rest = st[st.rfind(")") + 2:].split()
        out[int(pid)] = (int(rest[11]) + int(rest[12]), cmd[:90])
    return out


def cpu_report(p0, p1, secs):
    hz = os.sysconf("SC_CLK_TCK")
    rows = []
    for pid, (t1, cmd) in p1.items():
        t0 = p0.get(pid, (t1, cmd))[0]
        rows.append((100.0 * (t1 - t0) / hz / secs, pid, cmd))
    rows.sort(reverse=True)
    print("\n== CPU over the run (%% of one core; box has %d cores, load %s)" % (
        os.cpu_count() or 0, " ".join("%.2f" % x for x in os.getloadavg())))
    for pct, pid, cmd in rows[:8]:
        print("  %5.1f%%  %6d  %s" % (pct, pid, cmd))
    for key in ("run_localshred", "grad_arm.py run"):
        hit = [r for r in rows if key in r[2]]
        print("  %-15s %s" % (key, ", ".join("%.1f%% (pid %d)" % (r[0], r[1]) for r in hit) or "NOT RUNNING"))


# -- report ----------------------------------------------------------------------------------------------------------
def _q(v, f):
    v = sorted(v)
    return v[min(len(v) - 1, int(f * len(v)))] if v else None


def _line(name, v, unit="ms"):
    if not v:
        return "  %-58s n 0" % name
    return "  %-58s n %5d  p10 %7.1f  median %7.1f  p90 %7.1f %s" % (name, len(v), _q(v, .1), statistics.median(v),
                                                                    _q(v, .9), unit)


def report(rows):
    sh = [r for r in rows if r["src"] == "shred" and r.get("s") is not None]
    ws = [r for r in rows if r["src"] == "ws" and r.get("s") is not None]
    sl = [r for r in rows if r["src"] == "slot"]
    su = [r for r in rows if r["src"] == "slotup"]
    errs = [r for r in rows if r["src"] == "ws_err"]
    span = (max(r["t"] for r in rows) - min(r["t"] for r in rows)) if rows else 0
    print("== events: shred forwards %d (cb %d, touch %d, mig %d) | WS curve pushes %d | slot pushes %d | "
          "slot updates %d | span %.0f s" % (len(sh), sum(1 for r in sh if r["k"] == "cb"),
                                             sum(1 for r in sh if r["k"] == "touch"),
                                             sum(1 for r in sh if r["k"] == "mig"), len(ws), len(sl), len(su), span))
    for e in errs:
        print("  WS subscribe error id %s: %s" % (e["id"], e["err"]))
    # A. pipeline: decode -> forward on lo
    print("\n== A. inside our pipeline (shred side)")
    print(_line("decode (w) -> UDP packet seen on lo", [1000 * (r["t"] - r["w"]) for r in sh if r.get("w")]))
    print("  (grad_arm's own read delay = ms_fwd on its rows; the proxy -> runner -> decode delay is before w and "
          "is measured against Helius's firstShredReceived in B)")
    # B. slot level
    first_dec, first_w = {}, {}
    for r in sh:
        if r.get("w") and r.get("ms") is not None:
            d = r["w"] - r["ms"] / 1000.0
            first_dec[r["s"]] = min(first_dec.get(r["s"], d), d)
            first_w[r["s"]] = min(first_w.get(r["s"], r["w"]), r["w"])
    slot_t = {}
    for r in sl:
        slot_t.setdefault(r["s"], r["t"])
    up = {}
    for r in su:
        up.setdefault((r["s"], r["type"]), r["t"])
    types = sorted({r["type"] for r in su})
    print("\n== B. slot level: when OUR runner decoded the slot's first tx vs Helius (+ = ours earlier)")
    print("  slot updates types seen: %s" % (", ".join(types) or "none (slotsUpdatesSubscribe not served)"))
    for ty in ("firstShredReceived", "completed", "createdBank", "frozen"):
        v = [1000 * (up[(s, ty)] - d) for s, d in first_dec.items() if (s, ty) in up]
        if v:
            print(_line("Helius %s minus our first decode" % ty, v))
    print(_line("Helius slotSubscribe push minus our first decode", [1000 * (slot_t[s] - d) for s, d in first_dec.items()
                                                                     if s in slot_t]))
    print(_line("our first FORWARDED pump tx minus our first decode", [1000 * (first_w[s] - d)
                                                                       for s, d in first_dec.items()]))
    # C. same curve, same slot
    wsf = {}
    for r in ws:
        k = (r["curve"], r["s"])
        wsf[k] = min(wsf.get(k, r["t"]), r["t"])
    shf, shms = {}, {}
    for r in sh:
        if r.get("curve") and r["k"] in ("cb", "touch") and r.get("w"):
            k = (r["curve"], r["s"])
            if r["w"] < shf.get(k, 9e18):
                shf[k], shms[k] = r["w"], r.get("ms")
    both = [k for k in wsf if k in shf]
    print("\n== C. same curve, same slot: Helius WS push minus our shred decode (+ = shreds earlier)")
    print("  WS pushes (curve, slot) %d | with a shred row %d | WS only %d (router/CPI buy on an unwatched curve, "
          "a sell, or a decode miss) | shred only %d (curve outside the WS filter window)" % (
              len(wsf), len(both), len(wsf) - len(both), len(shf) - len(set(shf) & set(wsf))))
    g = [1000 * (wsf[k] - shf[k]) for k in both]
    print(_line("WS first push minus first shred decode", g))
    if g:
        print("  shreds earlier in %d of %d (%.0f%%), WS earlier in %d" % (sum(1 for x in g if x > 0), len(g),
                                                                      100.0 * sum(1 for x in g if x > 0) / len(g),
                                                                      sum(1 for x in g if x < 0)))
        for lo, hi in ((0, 100), (100, 200), (200, 400), (400, 99999)):
            v = [1000 * (wsf[k] - shf[k]) for k in both if shms.get(k) is not None and lo <= shms[k] < hi]
            print(_line("  tx decoded %d-%s ms after the slot's first decode" % (lo, hi if hi < 99999 else "+"), v))
    print("\nread: A ~0 and B/C positive = shreds lead and the live trigger is late downstream (grad_arm); B negative "
          "(Helius sees the slot before we decode it) = our shred source or proxy is late; C negative with B positive "
          "= the curve's own buy reaches us late in the slot (entry batching) or via a path we don't decode.")


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] not in ("run", "report"):
        print(__doc__)
        return 1
    if a[0] == "report":
        path = a[1] if len(a) > 1 else RAW
        rows = [json.loads(x) for x in open(path) if x.strip()]
        report(rows)
        return 0
    secs = float(a[a.index("--secs") + 1]) if "--secs" in a else 300.0
    byte29 = int(a[a.index("--byte29") + 1]) if "--byte29" in a else int(os.environ.get("GRAD_NEAR_BYTE29", "55"))
    path = a[a.index("--raw") + 1] if "--raw" in a else RAW
    t_start = time.time()
    stop = threading.Event()
    fh = open(path, "a", buffering=1)
    p0 = _procs()
    th = [threading.Thread(target=sniff_lo, args=(fh, stop), daemon=True),
          threading.Thread(target=ws_loop, args=(fh, stop, byte29), daemon=True)]
    for x in th:
        x.start()
    print("gradfeedlat: %.0f s, lo port %d, WS byte29 < %d, raw -> %s (read-only)" % (secs, PORT, byte29, path),
          flush=True)
    time.sleep(secs)
    stop.set()
    for x in th:
        x.join(3.0)
    p1 = _procs()
    fh.close()
    rows = [json.loads(x) for x in open(path) if x.strip()]
    rows = [r for r in rows if r.get("t", 0) >= t_start]
    report(rows)
    cpu_report(p0, p1, secs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
