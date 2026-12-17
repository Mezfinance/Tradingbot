"""Box dip runner on the Supermeme dashboard (12-11, Jerome: "stream the log from the Hetzner box to Fly and have it
on the dashboard as the Supermeme section").

The box ships its three dip-runner files to this app with `deploy/box-patches/dipship.py` (a read-only tailer; it never
touches the runner). Each POST carries one chunk of complete lines from one box file:

    POST /api/boxdip/ingest   header X-Box-Token: $TB_BOXDIP_TOKEN
    {"name": "fires"|"trades"|"log", "ident": "<inode>-<hash of first bytes>", "start": <box byte offset>,
     "data": "<complete lines>", "status": {...optional heartbeat...}}

The server remembers, per (name, ident), the box byte offset it holds up to, so a POST is idempotent: a repeat is
ignored, an overlap is trimmed, a gap is refused (409) with the offset to resend from. The shipper keeps no state of its
own: it asks first (empty data) and sends from the offset the server returns. A new ident (the runner's start script
moves dip-fires.jsonl / dip-measure.log aside on every start) starts a new segment of the same stream, so history from
earlier runs stays. JSON rows are stamped `_rx` (receive time) and `_run` (ident); the log is kept as plain text,
trimmed to its last LOG_KEEP bytes.

Files under <db dir>/boxdip/: fires.jsonl, trades.jsonl, log.txt, meta.json. `feed(dir)` builds the dashboard payload.
Never trades, never reaches the box.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import statistics
import threading
import time

NAMES = ("fires", "trades", "log", "capital")   # capital (12-12) = dip-capital.jsonl: deposits / withdrawals
MAX_BODY = 1_000_000          # bytes per POST (the shipper sends <= 256 KB)
LOG_KEEP = 1_000_000          # log.txt is trimmed to its last ~1 MB once it passes 2x this
SLOT_S = 0.4                  # Solana slot time, for the fire-time estimate
IDENT_RE = re.compile(r"^[A-Za-z0-9:_.-]{1,80}$")
_lock = threading.Lock()


def token() -> str:
    return os.environ.get("TB_BOXDIP_TOKEN", "")


def data_dir(cfg) -> str:
    db = getattr(cfg, "db_path", "") or ""
    base = os.path.dirname(os.path.abspath(db)) if db and db != ":memory:" else os.getcwd()
    return os.path.join(base, "boxdip")


def _path(d: str, name: str) -> str:
    return os.path.join(d, "log.txt" if name == "log" else name + ".jsonl")


def _meta(d: str) -> dict:
    try:
        with open(os.path.join(d, "meta.json")) as fh:
            m = json.load(fh)
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_meta(d: str, m: dict) -> None:
    tmp = os.path.join(d, "meta.json.tmp")
    with open(tmp, "w") as fh:
        json.dump(m, fh)
    os.replace(tmp, os.path.join(d, "meta.json"))


def ingest(d: str, tok: str | None, body: bytes, now: float | None = None, names: tuple = NAMES,
           append=None) -> tuple[int, dict]:
    """Apply one shipper POST. Returns (http code, reply). Reply always carries `known` = {ident: offset} for that
    name so the shipper can resume, and `offset` for the ident it sent. `names` / `append` let another box stream
    (boxgrad, 12-17) reuse the same resumable protocol with its own files."""
    want = token()
    if not want:
        return 404, {"error": "box ingest off (no TB_BOXDIP_TOKEN)"}
    if not tok or not hmac.compare_digest(tok.encode(), want.encode()):
        return 401, {"error": "bad token"}
    if len(body) > MAX_BODY:
        return 413, {"error": "too large"}
    try:
        req = json.loads(body or b"{}")
        name, ident = req.get("name"), str(req.get("ident") or "")
        start, data = int(req.get("start") or 0), req.get("data") or ""
    except (ValueError, TypeError, AttributeError):
        return 400, {"error": "bad json"}
    if name not in names or not IDENT_RE.match(ident) or start < 0 or not isinstance(data, str):
        return 400, {"error": "bad name/ident/start"}
    now = time.time() if now is None else now
    raw = data.encode()
    if raw and not raw.endswith(b"\n"):
        return 400, {"error": "data must end on a full line"}
    with _lock:
        os.makedirs(d, exist_ok=True)
        m = _meta(d)
        known = m.setdefault("offsets", {}).setdefault(name, {})
        m["last_seen"] = now
        if isinstance(req.get("status"), dict):
            m["status"] = dict(req["status"], _rx=now)
        off = known.get(ident)
        code = 200
        if raw:
            if off is None:
                off = start                     # new segment: may start mid-file (the log's first ship sends a tail)
            if start > off:
                _save_meta(d, m)
                return 409, {"error": "gap", "offset": off, "known": known}
            skip = off - start
            new = raw[skip:] if skip < len(raw) else b""
            if new:
                (append or _append)(d, name, new, ident, now)
                off = start + len(raw)
            known[ident] = off
            m.setdefault("rx", {})[name] = now if new else m.get("rx", {}).get(name)
        _save_meta(d, m)
    return code, {"ok": True, "offset": known.get(ident), "known": known}


def _append(d: str, name: str, raw: bytes, ident: str, now: float) -> None:
    p = _path(d, name)
    if name == "log":
        with open(p, "ab") as fh:
            fh.write(raw)
        if os.path.getsize(p) > 2 * LOG_KEEP:
            with open(p, "rb") as fh:
                fh.seek(-LOG_KEEP, os.SEEK_END)
                tail = fh.read()
            tail = tail[tail.find(b"\n") + 1:]
            with open(p + ".tmp", "wb") as fh:
                fh.write(tail)
            os.replace(p + ".tmp", p)
        return
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            r["_rx"], r["_run"] = now, ident
            out.append(json.dumps(r))
    if out:
        with open(p, "a") as fh:
            fh.write("\n".join(out) + "\n")


def _rows(p: str, max_bytes: int = 8_000_000) -> list[dict]:
    try:
        with open(p, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - max_bytes))
            raw = fh.read()
    except OSError:
        return []
    if size > max_bytes:
        raw = raw[raw.find(b"\n") + 1:]
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def _agg(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "mean_pct": 100 * statistics.fmean(xs), "median_pct": 100 * statistics.median(xs),
            "win_pct": 100 * sum(x > 0 for x in xs) / len(xs), "traps": sum(x <= -0.999 for x in xs)}


def _busy(f: dict) -> bool:
    """dipsum's trade filter: act10 >= 6 with a full 10-slot window, and the fire passed the runner's trade gate."""
    return bool(f.get("trade_ok", True)) and (f.get("act10") or 0) >= 6 and (f.get("watched_slots") or 0) >= 10


def capital_summary(rows: list[dict], wallet_sol: float | None) -> dict:
    """12-12 (Jerome funded the dip wallet with $100 from the drift account): the dip book's capital account from the
    box ledger dip-capital.jsonl (deploy/box-patches/dipcapital.py). kind opening / deposit add SOL, withdraw takes it
    out; a row repeated by signature counts once. Book P&L = on-chain wallet SOL - net capital in, so a deposit never
    shows as profit (the per-trade sum stays the trades-only view)."""
    seen, out, cin, usd = set(), [], 0.0, 0.0
    for r in sorted(rows, key=lambda r: r.get("ts") or 0):
        k = r.get("sig") or (r.get("ts"), r.get("kind"), r.get("sol"))
        if k in seen or r.get("kind") not in ("opening", "deposit", "withdraw"):
            continue
        seen.add(k)
        sgn = -1.0 if r["kind"] == "withdraw" else 1.0
        cin += sgn * float(r.get("sol") or 0.0)
        usd += sgn * float(r.get("usd") or 0.0)
        out.append({x: r.get(x) for x in ("ts", "kind", "sol", "usd", "src", "sig", "note")})
    return {"rows": out, "in_sol": cin, "in_usd": usd if out else None,
            "pnl_sol": (wallet_sol - cin) if (out and wallet_sol is not None) else None}


PARTIAL_LOSS = -0.25  # loss that, with a pull timed before our sell, counts as trapped (partial pull)
PULL_LOSS = -0.9   # a real trade that lost >= 90% was trapped, whatever the trigger's row says


def _mid_for(t: dict, mids: dict) -> dict | None:
    """The trigger's dip_mid row for this trade's fire (pool, sig_slot; +-2 slots if the executor's slot differs)."""
    s = t.get("sig_slot")
    if s is None:
        return None
    for k in (0, -1, 1, -2, 2):
        m = mids.get((t.get("pool"), s + k))
        if m is not None:
            return m
    return None


def _pull_offset(m: dict) -> int | None:
    """Slots after the fire slot N by which the pool had been pulled, from the mid row: net_h<h> is -1 once SOL fell
    to the pull line inside (N, N+h]; a trap with no earlier -1 means the pull came in the last slot of the hold."""
    if not m or not m.get("trap"):
        return None
    hold = m.get("hold")
    if hold is None:
        return 10 ** 6         # pull seen but its slot unknown: never called a trap without a real loss
    for h in range(1, hold):
        v = m.get("net_h%d" % h)
        if v is not None and v <= -0.999:
            return h
    return hold


def _trap_state(t: dict, mids: dict) -> str | None:
    """12-16 (Jerome: run 8 showed 7 'trapped' where we sold before the pulls): 'trapped' = a real loss of 90%+ or
    the pool was pulled before the slot our sell landed in (fire N + sig_to_buy + hold_slots); 'dodged' = the trigger
    saw the pull in its measure window but after our sell; 'clean' = no pull; None = no true net and no mid row."""
    tn = t.get("true_net")
    if tn is not None and tn <= PULL_LOSS:
        return "trapped"
    m = _mid_for(t, mids)
    off = _pull_offset(m) if m else None
    if off is not None:
        sb, hs = t.get("sig_to_buy"), t.get("hold_slots")
        # our real fill is the truth: a pull timed before our sell only counts when the trade also lost 25%+
        # (a partial pull), so a trade that sold fine is never called trapped by slot arithmetic
        if sb is not None and hs is not None and off < sb + hs and (tn is None or tn <= PARTIAL_LOSS):
            return "trapped"
        return "dodged"
    if tn is None and m is None:
        return None
    return "clean"


def _mean(xs: list) -> float | None:
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def run_stats(ts: list[dict]) -> dict:
    """One run's numbers from its trade rows (landed and dropped)."""
    ld = [t for t in ts if t.get("landed")]
    tn = [t["true_net"] for t in ld if t.get("true_net") is not None]
    pk = [t["pulled"] for t in ld if t.get("pulled") is not None]
    holds = {}
    for t in ld:
        h = t.get("hold_slots")
        if h is not None:
            k = str(h) if h <= 4 else "5+"
            holds[k] = holds.get(k, 0) + 1
    land = [t.get("sig_to_buy") for t in ld if t.get("sig_to_buy") is not None]
    srt = sorted(tn)
    return {"n": len(tn),
            "mean_pct": 100 * sum(tn) / len(tn) if tn else None,
            "median_pct": 100 * (srt[len(srt) // 2] if len(srt) % 2 else (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]) / 2) if srt else None,
            "win_pct": 100 * sum(x > 0 for x in tn) / len(tn) if tn else None,
            "best_pct": 100 * max(tn) if tn else None, "worst_pct": 100 * min(tn) if tn else None,
            "mean_ex_trap_pct": (100 * sum(nt) / len(nt)) if (nt := [t["true_net"] for t in ld if t.get("true_net") is not None and not t.get("pulled")]) else None,
            "n_ex_trap": len([t for t in ld if t.get("true_net") is not None and not t.get("pulled")]),
            "pulls": sum(pk), "pull_known": len(pk), "pull_pct": 100 * sum(pk) / len(pk) if pk else None,
            "dodged": sum(1 for t in ld if t.get("trap_state") == "dodged"),
            "land_n": _mean(land), "land_n1_pct": 100 * sum(x <= 1 for x in land) / len(land) if land else None,
            "send_land": _mean([t.get("land_slots") for t in ld]),
            "hold_mean": _mean([t.get("hold_slots") for t in ld]), "holds": holds,
            "size_sol": _mean([(t["lam"] / 1e9) if t.get("lam") else None for t in ld]),
            "slip_used_bps": _mean([1e4 * t["slip_used"] if t.get("slip_used") is not None else None for t in ld]),
            "slip_bps": max((t.get("slip_bps") or 0 for t in ts), default=None) or None}


def feed(d: str, now: float | None = None, n_fires: int = 300, log_lines: int = 200) -> dict:
    """Dashboard payload: fires joined with their mid-to-mid results, real trades, stats, the log tail, freshness."""
    now = time.time() if now is None else now
    with _lock:
        m = _meta(d)
    rows = _rows(_path(d, "fires"))
    fires, mids = [], {}
    for r in rows:
        if r.get("kind") == "dip":
            fires.append(r)
        elif r.get("kind") == "dip_mid":
            mids[(r.get("pool"), r.get("slot"))] = r
    # fire time: fires carry no wall clock; anchor each run on its newest fire's receive time (live rows land within
    # the shipper's poll, backfilled rows all share one receive time, so slots back from the anchor give the estimate)
    anchor = {}
    for f in fires:
        a = anchor.get(f.get("_run"))
        if f.get("slot") is not None and (a is None or f["slot"] > a[0]):
            anchor[f.get("_run")] = (f["slot"], f.get("_rx") or now)
    out, nets, busy, nets24 = [], [], [], []
    for f in fires:
        a = anchor.get(f.get("_run"))
        est = a[1] - (a[0] - f["slot"]) * SLOT_S if a and f.get("slot") is not None else f.get("_rx")
        mid = mids.get((f.get("pool"), f.get("slot")))
        net = mid.get("mid_net") if mid else None
        row = {"t": est, "pool": f.get("pool"), "mint": f.get("token_mint"), "slot": f.get("slot"),
               "move": f.get("move_fire"), "sol": (f.get("sol") or 0) / 1e9, "size_sol": (f.get("size_lamports") or 0) / 1e9,
               "act10": f.get("act10"), "age_s": f.get("age_s"), "trade_ok": f.get("trade_ok", True),
               "skip_why": f.get("skip_why"), "busy": _busy(f), "hold": f.get("hold"), "run": f.get("_run"),
               "mid_net": net, "trap": mid.get("trap") if mid else None,
               "net_h": {k: mid[k] for k in ("net_h1", "net_h2", "net_h3") if mid and k in mid}}
        out.append(row)
        if net is not None:
            nets.append(net)
            if row["busy"]:
                busy.append(net)
            if est and now - est <= 86400:
                nets24.append(net)
    out.sort(key=lambda r: r["t"] or 0)
    trades = []
    for r in _rows(_path(d, "trades")):
        trades.append({k: r.get(k) for k in ("ts", "pool", "landed", "why", "true_net", "gross", "bal_delta_lam",
                                             "slip_used", "slip_bps", "hold_slots", "land_slots", "sig_to_buy", "lam",
                                             "n_trades", "net_sol_run", "send", "exit_path", "sol_res", "attempts",
                                             "sig_slot", "buy_slot")})
    trades.sort(key=lambda r: r.get("ts") or 0)
    # 12-11 runs: the executor's n_trades counts landed trades from 1 in each run (it restarts with the runner), so a
    # landed row whose n_trades is not above the previous one starts a new run; a jump of more than 1 inside a run =
    # trades the log numbered but whose row was never written (the row write failed)
    runs, run, prev, missing = [], 0, None, 0
    for t in trades:
        k = t.get("n_trades") if t.get("landed") else None
        if k is not None:
            if prev is None or k <= prev:
                run += 1
                missing += max(0, k - 1)
            else:
                missing += max(0, k - prev - 1)
            prev = k
        t["run_no"] = max(run, 1)
        if not runs or runs[-1]["run"] != t["run_no"]:
            runs.append({"run": t["run_no"], "landed": 0, "dropped": 0, "wallet_sol": 0.0, "first_ts": t.get("ts"),
                         "max_no": 0})
        r = runs[-1]
        r["last_ts"] = t.get("ts")
        if t.get("landed"):
            r["landed"] += 1
            r["max_no"] = max(r["max_no"], k or 0)
            r["wallet_sol"] += (t.get("bal_delta_lam") or 0) / 1e9
        else:
            r["dropped"] += 1
    # 12-16 per-run stats (Jerome): trades, mean / median / win, SOL, pulls, landing slot, hold mix, size
    for t in trades:
        t["trap_state"] = _trap_state(t, mids) if t.get("landed") else None
        t["pulled"] = None if t["trap_state"] is None else t["trap_state"] == "trapped"
    for r in runs:
        r.update(run_stats([t for t in trades if t["run_no"] == r["run"]]))
    landed = [t for t in trades if t.get("landed")]
    wallet = [t["bal_delta_lam"] / 1e9 for t in landed if t.get("bal_delta_lam") is not None]
    tnet = [t["true_net"] for t in landed if t.get("true_net") is not None]
    log = []
    try:
        with open(_path(d, "log"), "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - 200_000))
            log = fh.read().decode("utf-8", "replace").splitlines()[-log_lines:]
    except OSError:
        pass
    last = m.get("last_seen")
    return {"built_ts": now, "last_seen": last, "age_s": (now - last) if last else None,
            "rx": m.get("rx", {}), "status": m.get("status") or {},
            "fires": out[-n_fires:], "n_fires": len(out),
            "fires_24h": sum(1 for r in out if r["t"] and now - r["t"] <= 86400),
            "stats": {"all": _agg(nets), "busy": _agg(busy), "last_24h": _agg(nets24)},
            "trades": trades[-200:],
            "runs": runs, "run_all": run_stats(trades),
            "trade_stats": {"landed": len(landed), "dropped": len(trades) - len(landed), "runs": len(runs),
                            "missing_rows": missing,
                            "wallet_sol": sum(wallet) if wallet else 0.0, **_agg(tnet)},
            "capital": capital_summary(_rows(_path(d, "capital")),
                                       ((m.get("status") or {}).get("wallet") or {}).get("sol")),
            "log": log}
