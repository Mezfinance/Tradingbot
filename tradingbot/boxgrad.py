"""Graduation ride sniper on the Supermeme dashboard (12-17, Jerome: "now that we're cooking, let's throw this up on the
supermeme dashboard ... so I can watch it on my mobile").

Same pipe as the Dip book (`boxdip.py`): the box ships the sniper's files with `deploy/box-patches/gradship.py` (a
read-only tailer; it never touches grad_arm.py) to

    POST /api/boxgrad/ingest   header X-Box-Token: $TB_BOXDIP_TOKEN   (the Dip book's token, reused)
    {"name": "rows"|"log", "ident": ..., "start": <box byte offset>, "data": "<complete lines>", "status": {...}}

with boxdip's resumable, idempotent offsets (`boxdip.ingest`). Box files: rows = /root/ls/prev2/grad-ride.jsonl
(grad_arm.py --out), log = grad-ride.log. Rows are split on arrival: trade rows (garm_trade, garm_ride_after,
garm_ride_hold) are kept whole in trades.jsonl; every other row (triggers, skips, lag rows) is kept slim in
events.jsonl, trimmed to its last EVENTS_KEEP bytes. Files under <db dir>/boxgrad/. `feed(dir)` builds the page.
Never trades, never reaches the box.
"""
from __future__ import annotations

import bisect
import hmac
import json
import re
import os
import statistics
import threading
import time

from tradingbot import boxdip

NAMES = ("rows", "log", "marks", "migs")   # marks = grad-marks.jsonl from box gradmarks.py (12-18); migs = the dip
# runner's grad-events.jsonl (12-31: every migration grad_watch saw + its verify row, slimmed into migs.jsonl)
MIGS_KEEP = 2_000_000
MAX_BODY = boxdip.MAX_BODY
TRADE_KINDS = ("garm_trade", "garm_ride_after", "garm_ride_hold", "garm_ride_marks")
# 12-21 bundle-migration tester (grad_arm GRAD_CREW*): decisions + paper rows kept whole in crew.jsonl (the slim
# events file drops rts / top10 / pool reads); its trades are garm_trade rows with crew true, kept out of ride stats
CREW_KINDS = ("garm_crew", "garm_crew_paper", "garm_crew_wait", "garm_crew_repeat")   # 01-02: wait / repeat kept whole
CREW_KEEP = 3_000_000
CREW_DROP = ("buyers", "crew_ledger", "send_results", "variants", "tp", "sell", "close")
CREW_OPEN_S = 1800      # a logged crew BUY with no TRADE line after it counts as open this long (no timestamps in the log)
EVENT_KEYS = ("kind", "mode", "trigger", "curve", "mint", "t", "slot", "skip", "armed", "rem_sol", "curve_max_cost",
              "need_sol", "fee_sol", "error", "shred_fired", "ms_after")
EVENTS_KEEP = 4_000_000
LIVE_MAX_BODY = 2_000_000
_live_lock = threading.Lock()
_LIVE: dict = {"ver": 0, "data": None, "rx": None}   # 12-18 newest box gradlive.py snapshot (memory only, ~1 s)


def token() -> str:
    return boxdip.token()


def data_dir(cfg) -> str:
    return os.path.join(os.path.dirname(boxdip.data_dir(cfg)), "boxgrad")


def _append(d: str, name: str, raw: bytes, ident: str, now: float) -> None:
    if name == "log":
        boxdip._append(d, "log", raw, ident, now)       # log.txt in this dir, trimmed like the dip log
        return
    if name == "migs":
        _append_migs(d, raw, now)
        return
    trades, events, crew = [], [], []
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        if r.get("kind") in CREW_KINDS:
            c = {k: v for k, v in r.items() if k not in CREW_DROP}
            if isinstance(r.get("tp"), dict):
                c["tp"] = {k: v for k, v in r["tp"].items() if k != "path"}
            c["_rx"] = now
            crew.append(json.dumps(c))
        elif r.get("kind") in TRADE_KINDS:
            r["_rx"], r["_run"] = now, ident
            trades.append(json.dumps(r))
        else:
            e = {k: r[k] for k in EVENT_KEYS if k in r}
            e["_rx"] = now
            events.append(json.dumps(e))
    for fn, rows in (("trades.jsonl", trades), ("events.jsonl", events), ("crew.jsonl", crew)):
        if not rows:
            continue
        p = os.path.join(d, fn)
        with open(p, "a") as fh:
            fh.write("\n".join(rows) + "\n")
        keep = {"events.jsonl": EVENTS_KEEP, "crew.jsonl": CREW_KEEP}.get(fn)
        if keep and os.path.getsize(p) > 2 * keep:
            with open(p, "rb") as fh:
                fh.seek(-keep, os.SEEK_END)
                tail = fh.read()
            with open(p + ".tmp", "wb") as fh:
                fh.write(tail[tail.find(b"\n") + 1:])
            os.replace(p + ".tmp", p)


def _trim(p: str, keep: int) -> None:
    if os.path.getsize(p) > 2 * keep:
        with open(p, "rb") as fh:
            fh.seek(-keep, os.SEEK_END)
            tail = fh.read()
        with open(p + ".tmp", "wb") as fh:
            fh.write(tail[tail.find(b"\n") + 1:])
        os.replace(p + ".tmp", p)


def _append_migs(d: str, raw: bytes, now: float) -> None:
    """12-31 grad_watch rows -> migs.jsonl, slim: migration {curve, mint, pool, slot, ts} and verify {pool, cls,
    seed_sol}. The slot-C queue and attempts are dropped."""
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        if r.get("kind") == "migration" and r.get("pool"):
            out.append(json.dumps({"k": "m", "curve": r.get("curve"), "mint": r.get("mint"), "pool": r["pool"],
                                   "slot": r.get("slot"), "ts": r.get("seen_ts"), "_rx": now}))
        elif r.get("kind") == "verify" and r.get("pool"):
            out.append(json.dumps({"k": "v", "pool": r["pool"], "cls": r.get("cls"), "ok": r.get("ok"),
                                   "seed_sol": r.get("seed_sol"), "ts": r.get("ts")}))
    if not out:
        return
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "migs.jsonl")
    with open(p, "a") as fh:
        fh.write("\n".join(out) + "\n")
    _trim(p, MIGS_KEEP)


def ingest(d: str, tok: str | None, body: bytes, now: float | None = None) -> tuple[int, dict]:
    return boxdip.ingest(d, tok, body, now=now, names=NAMES, append=_append)


# -- 12-31 completed curves persist (Jerome: "make sure that the list of completed curves persist") --------------------
# gradlive.py sends only its newest 30 completions in each 1 s snapshot and the snapshot lives in memory, so the list
# emptied on every supermeme deploy / restart and whenever gradlive.py was down, and older rows fell off. Every
# snapshot's completions are now merged by curve into DIR/completions.json (atomic write, only when a row changed,
# newest COMPS_KEEP by completion time); feed() and live() serve the whole stored list.
COMPS_FILE = "completions.json"
COMPS_KEEP = 1000
COMPS_SHOW = 300
_comps_lock = threading.Lock()
_COMPS: dict = {"dir": None, "rows": None}


def _comps_load(d: str) -> dict:
    if _COMPS["dir"] != d or _COMPS["rows"] is None:
        rows = {}
        try:
            with open(os.path.join(d, COMPS_FILE)) as f:
                got = json.load(f)
            if isinstance(got, list):
                rows = {r["curve"]: r for r in got if isinstance(r, dict) and r.get("curve")}
        except (OSError, ValueError):
            pass
        _COMPS.update(dir=d, rows=rows)
    return _COMPS["rows"]


def _comps_sorted(rows: dict) -> list[dict]:
    return sorted(rows.values(), key=lambda r: -(r.get("t_complete") or r.get("t_seen") or 0))


def comps_merge(d: str, comps, now: float | None = None) -> int:
    """Merge one snapshot's completion rows into the stored list; returns how many rows changed."""
    if not d or not isinstance(comps, list):
        return 0
    now = time.time() if now is None else now
    with _comps_lock:
        rows = _comps_load(d)
        changed = 0
        for r in comps:
            if not isinstance(r, dict) or not isinstance(r.get("curve"), str):
                continue
            old = rows.get(r["curve"])
            new = dict(old or {"t_seen": round(now, 1)})
            new.update({k: v for k, v in r.items() if v is not None})
            if new != old:
                rows[r["curve"]] = new
                changed += 1
        if changed:
            keep = _comps_sorted(rows)[:COMPS_KEEP]
            _COMPS["rows"] = {r["curve"]: r for r in keep}
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, COMPS_FILE)
            with open(p + ".tmp", "w") as f:
                json.dump(keep, f)
            os.replace(p + ".tmp", p)
        return changed


def comps_list(d: str | None, n: int = COMPS_SHOW) -> list[dict]:
    if not d:
        return []
    with _comps_lock:
        return [dict(r) for r in _comps_sorted(_comps_load(d))[:n]]


def live_ingest(tok: str | None, body: bytes, now: float | None = None, d: str | None = None) -> tuple[int, dict]:
    """12-18 POST /api/boxgrad/live: one gradlive.py snapshot (curves the sniper watches, open trades, completions)
    every ~1 s. Kept in memory (it is replaced a second later); the dashboard pushes it as SSE 'gradlive'. 12-31: with
    the data dir its completions are also merged into the stored list (comps_merge)."""
    want = token()
    if not want:
        return 404, {"error": "box ingest off (no TB_BOXDIP_TOKEN)"}
    if not tok or not hmac.compare_digest(tok.encode(), want.encode()):
        return 401, {"error": "bad token"}
    if len(body) > LIVE_MAX_BODY:
        return 413, {"error": "too large"}
    try:
        snap = json.loads(body or b"{}")
    except ValueError:
        return 400, {"error": "bad json"}
    if not isinstance(snap, dict) or not isinstance(snap.get("curves", []), list):
        return 400, {"error": "bad snapshot"}
    now = time.time() if now is None else now
    with _live_lock:
        _LIVE.update(ver=_LIVE["ver"] + 1, data=snap, rx=now)
    if d:
        try:
            comps_merge(d, snap.get("completions"), now)
        except OSError:
            pass                                         # the live card still works without the stored list
    return 200, {"ok": True}


def live(d: str | None = None) -> tuple[int, dict | None]:
    """(version, snapshot + rx time) of the newest live snapshot; with the data dir, + the last close requests."""
    with _live_lock:
        if _LIVE["data"] is None:
            return _LIVE["ver"], None
        out = {**_LIVE["data"], "rx": _LIVE["rx"]}
        ver = _LIVE["ver"]
    if d:
        out["closes"] = closes(d)
        out["blocks"] = blocks(d)
        stored = comps_list(d)
        if stored:
            out["completions"] = stored                  # 12-31 the whole stored list, not just the box's newest 30
    return ver, out


# -- 12-18 Close button (Jerome: "you need to give me a close button on the dashboard") ---------------------------------
# The dashboard can't reach the box, so a close is a REQUEST: the signed-in page queues it here (typed confirm CLOSE,
# mint must be an open trade in the box's live snapshot), box gradclose.py polls /api/boxgrad/close/pending with the
# box token, runs the sniper's own `grad_arm.py sellbag MINT` once per request and posts the result back.
CLOSE_FILE = "close.json"
CLOSE_TTL_S = 120.0          # a request the box hasn't picked up in 2 min expires (never sells late)
CLOSE_KEEP = 40
LIVE_FRESH_S = 30.0
_close_lock = threading.Lock()
B58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def _box_ok(tok: str | None) -> tuple[int, dict] | None:
    want = token()
    if not want:
        return 404, {"error": "box ingest off (no TB_BOXDIP_TOKEN)"}
    if not tok or not hmac.compare_digest(tok.encode(), want.encode()):
        return 401, {"error": "bad token"}
    return None


def _close_rows(d: str) -> list[dict]:
    try:
        with open(os.path.join(d, CLOSE_FILE)) as f:
            rows = json.load(f)
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _close_save(d: str, rows: list[dict]) -> None:
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, CLOSE_FILE)
    with open(p + ".tmp", "w") as f:
        json.dump(rows[-CLOSE_KEEP:], f)
    os.replace(p + ".tmp", p)


def _close_expire(rows: list[dict], now: float) -> None:
    for r in rows:
        if r.get("state") == "pending" and now - r.get("t", now) > CLOSE_TTL_S:
            r.update(state="expired", t_done=now, msg="the box did not pick it up within %.0f s" % CLOSE_TTL_S)


def close_request(d: str, mint, confirm, now: float | None = None) -> dict:
    """Page -> queue one close (sell the whole bag of `mint` at market from the sniper wallet)."""
    now = time.time() if now is None else now
    if confirm != "CLOSE":
        raise ValueError("type CLOSE to confirm")
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44 or not set(mint) <= B58:
        raise ValueError("bad mint")
    _, snap = live()
    if not snap or now - (snap.get("rx") or 0) > LIVE_FRESH_S:
        raise ValueError("the box's live snapshot is stale (gradlive.py down?): can't confirm the bag is open")
    if mint not in {o.get("mint") for o in snap.get("open") or []}:
        raise ValueError("no open bag for this mint in the sniper wallet right now")
    with _close_lock:
        rows = _close_rows(d)
        _close_expire(rows, now)
        for r in rows:
            if r.get("mint") == mint and r.get("state") in ("pending", "running"):
                raise ValueError("a close for this mint is already %s" % r["state"])
        rid = "%d-%s" % (int(now * 1000), mint[:8])
        rows.append({"id": rid, "mint": mint, "t": now, "state": "pending"})
        _close_save(d, rows)
    return {"ok": True, "id": rid, "msg": "close queued: the box sells within a few seconds"}


def close_pending(d: str, tok: str | None, now: float | None = None) -> tuple[int, dict]:
    """Box (gradclose.py) -> pending requests younger than CLOSE_TTL_S."""
    bad = _box_ok(tok)
    if bad:
        return bad
    now = time.time() if now is None else now
    with _close_lock:
        rows = _close_rows(d)
        _close_expire(rows, now)
        if rows:
            _close_save(d, rows)
    return 200, {"pending": [{"id": r["id"], "mint": r["mint"], "t": r["t"]} for r in rows
                             if r.get("state") == "pending"], "now": now}


def close_result(d: str, tok: str | None, body: bytes, now: float | None = None) -> tuple[int, dict]:
    """Box -> state of one request: running / done / failed / refused, with the sell's output."""
    bad = _box_ok(tok)
    if bad:
        return bad
    try:
        res = json.loads(body or b"{}")
    except ValueError:
        return 400, {"error": "bad json"}
    if not isinstance(res, dict) or res.get("state") not in ("running", "done", "failed", "refused"):
        return 400, {"error": "bad result"}
    now = time.time() if now is None else now
    with _close_lock:
        rows = _close_rows(d)
        for r in rows:
            if r.get("id") == res.get("id"):
                r.update(state=res["state"], t_done=now if res["state"] != "running" else None,
                         **{k: (str(res[k])[:4000] if k in ("out", "msg") else res[k])
                            for k in ("out", "msg", "sig", "sol_out", "where", "rc") if k in res})
                _close_save(d, rows)
                return 200, {"ok": True}
    return 404, {"error": "no such request"}


def closes(d: str, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    with _close_lock:
        rows = _close_rows(d)
    _close_expire(rows, now)
    return rows[-10:][::-1]


# -- 12-23 Block button (Jerome: "block a potential trade on the dashboard ... one I don't want to enter") ---------------
# Same request pattern as Close: the page queues block / unblock here, box gradclose.py posts /api/boxgrad/block/sync
# every ~1 s with the box's block file (grad-blocks.json) + grad_arm's heartbeat (grad-blocks.active.json = what the
# sniper has LOADED IN MEMORY) and gets the pending requests back, applies each once, posts the result. The page shows a
# coin as BLOCKED only when the newest sync lists it in a fresh grad_arm heartbeat.
BLOCK_FILE = "block.json"
BLOCK_TTL_S = 120.0
BLOCK_KEEP = 60
BLOCK_SYNC_FRESH_S = 15.0    # older box sync = "box not answering" (button disabled)
ARM_BEAT_FRESH_S = 15.0      # older grad_arm heartbeat = "sniper not confirming"
_block_lock = threading.Lock()
_BLOCK_SYNC: dict = {"rx": None, "file": {}, "arm": None, "err": None}


def _b58(a) -> bool:
    return isinstance(a, str) and 32 <= len(a) <= 44 and set(a) <= B58


def _block_rows(d: str) -> list[dict]:
    try:
        with open(os.path.join(d, BLOCK_FILE)) as f:
            rows = json.load(f)
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _block_save(d: str, rows: list[dict]) -> None:
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, BLOCK_FILE)
    with open(p + ".tmp", "w") as f:
        json.dump(rows[-BLOCK_KEEP:], f)
    os.replace(p + ".tmp", p)


def _block_expire(rows: list[dict], now: float) -> None:
    for r in rows:
        if r.get("state") == "pending" and now - r.get("t", now) > BLOCK_TTL_S:
            r.update(state="expired", t_done=now, msg="the box did not pick it up within %.0f s" % BLOCK_TTL_S)


def block_request(d: str, curve, mint=None, sym=None, action="block", now: float | None = None) -> dict:
    """Page -> queue one block / unblock of a curve (and its mint when known). Never touches an open bag."""
    now = time.time() if now is None else now
    if action not in ("block", "unblock"):
        raise ValueError("action must be block or unblock")
    if not _b58(curve):
        raise ValueError("bad curve address")
    if mint is not None and mint != "" and not _b58(mint):
        raise ValueError("bad mint address")
    mint = mint or None
    sym = (str(sym)[:24] if sym else None)
    with _block_lock:
        rx = _BLOCK_SYNC["rx"]
        if rx is None or now - rx > BLOCK_SYNC_FRESH_S:
            raise ValueError("the box is not answering (gradclose.py block sync %s): nothing queued" %
                             ("never seen" if rx is None else "%.0f s old" % (now - rx)))
        rows = _block_rows(d)
        _block_expire(rows, now)
        for r in rows:
            if r.get("curve") == curve and r.get("state") in ("pending", "running"):
                raise ValueError("a %s for this coin is already %s" % (r.get("action"), r["state"]))
        rid = "%d-%s-%s" % (int(now * 1000), action[0], curve[:8])
        rows.append({"id": rid, "action": action, "curve": curve, "mint": mint, "sym": sym, "t": now,
                     "state": "pending"})
        _block_save(d, rows)
    return {"ok": True, "id": rid, "msg": "%s queued: the box applies it within ~2 s" % action}


def block_sync(d: str, tok: str | None, body: bytes, now: float | None = None) -> tuple[int, dict]:
    """Box -> its block file + grad_arm heartbeat; reply = pending requests to apply."""
    bad = _box_ok(tok)
    if bad:
        return bad
    if len(body) > LIVE_MAX_BODY:
        return 413, {"error": "too large"}
    try:
        b = json.loads(body or b"{}")
    except ValueError:
        return 400, {"error": "bad json"}
    if not isinstance(b, dict) or not isinstance(b.get("file") or {}, dict):
        return 400, {"error": "bad sync"}
    now = time.time() if now is None else now
    arm = b.get("arm") if isinstance(b.get("arm"), dict) else None
    with _block_lock:
        box_t = b.get("box_t") if isinstance(b.get("box_t"), (int, float)) else None
        _BLOCK_SYNC.update(rx=now, file=b.get("file") or {}, arm=arm, err=b.get("err"), box_t=box_t)
        rows = _block_rows(d)
        before = [r.get("state") for r in rows]
        _block_expire(rows, now)
        if [r.get("state") for r in rows] != before:
            _block_save(d, rows)
    return 200, {"pending": [{k: r.get(k) for k in ("id", "action", "curve", "mint", "sym", "t")}
                             for r in rows if r.get("state") == "pending"], "now": now}


def block_result(d: str, tok: str | None, body: bytes, now: float | None = None) -> tuple[int, dict]:
    bad = _box_ok(tok)
    if bad:
        return bad
    try:
        res = json.loads(body or b"{}")
    except ValueError:
        return 400, {"error": "bad json"}
    if not isinstance(res, dict) or res.get("state") not in ("running", "done", "failed", "refused"):
        return 400, {"error": "bad result"}
    now = time.time() if now is None else now
    with _block_lock:
        rows = _block_rows(d)
        for r in rows:
            if r.get("id") == res.get("id"):
                r.update(state=res["state"], t_done=now if res["state"] != "running" else None,
                         msg=str(res.get("msg") or "")[:500])
                _block_save(d, rows)
                return 200, {"ok": True}
    return 404, {"error": "no such request"}


def blocks(d: str | None, now: float | None = None) -> dict:
    """Dashboard view: box sync age, sniper heartbeat age, entries the sniper has loaded (confirmed), entries only on
    the box file, last requests."""
    now = time.time() if now is None else now
    with _block_lock:
        s = dict(_BLOCK_SYNC)
        rows = _block_rows(d) if d else []
    _block_expire(rows, now)
    arm = s.get("arm") or {}
    sync_age = None if s.get("rx") is None else now - s["rx"]
    # heartbeat age on the BOX clock (box_t - arm t) plus how old the sync itself is
    arm_age = None
    if arm.get("t") is not None and s.get("box_t") is not None:
        arm_age = max(0.0, s["box_t"] - arm["t"]) + (sync_age or 0.0)
    fresh = sync_age is not None and sync_age <= BLOCK_SYNC_FRESH_S
    arm_ok = fresh and arm_age is not None and arm_age <= ARM_BEAT_FRESH_S
    loaded = arm.get("entries") if arm_ok and isinstance(arm.get("entries"), dict) else {}
    keys = {}
    for k, e in loaded.items():
        keys[k] = k
        if isinstance(e, dict) and e.get("alt"):
            keys[e["alt"]] = k
    return {"sync_age_s": None if sync_age is None else round(sync_age, 1), "box_ok": fresh,
            "arm_age_s": None if arm_age is None else round(arm_age, 1), "arm_ok": arm_ok,
            "arm_pid": arm.get("pid"), "arm_err": arm.get("err") or s.get("err"),
            "loaded": loaded, "keys": keys, "file": s.get("file") or {},
            "requests": rows[-10:][::-1]}


NOBAG_MAX_GAIN_SOL = 0.005   # a no-bag trade can't gain; above this the wallet moved outside it


def _ts(r: dict) -> float | None:
    t = r.get("t")
    return float(t) if isinstance(t, (int, float)) and t > 1e9 else r.get("_rx")


# 01-02 (Jerome on zhzfrVWy: the Notes column printed "[object Object]" for a no-bag; "the dashboard should explain
# the no bag result, whether it's a slippage rejection etc."): landed_err is the chain's error object
# {'InstructionError': [ix, {'Custom': code}]}; turned into plain words here, so stored rows are covered too.
# Ride buys are pump curve buys (pump program codes), bundle trader buys are pumpswap pool buys (pump_amm codes).
_PUMP_CODES = {6002: "curve needed more SOL than our max (price moved up before we landed)",
               6003: "curve paid less SOL than our minimum",
               6005: "curve already complete: someone else completed it first",
               6006: "curve not complete yet"}
_AMM_CODES = {6040: "price guard: buys landed ahead of ours and the price got worse than our minimum tokens",
              6013: "wrong protocol fee recipient"}
_ANCHOR_CODES = {3012: "no pool: the pool account didn't exist when our buy landed, so the migration we fired on "
                       "failed or hadn't landed yet",
                 3007: "account owned by the wrong program", 3001: "account discriminator mismatch",
                 2006: "seeds constraint (wrong account)"}


def err_parts(err) -> tuple[int | None, int | None, str]:
    """Chain error (dict, or its str() from older rows) -> (instruction index, custom code, raw text)."""
    if not err:
        return None, None, ""
    raw = err if isinstance(err, str) else str(err)
    if isinstance(err, dict):
        ie = err.get("InstructionError")
        if isinstance(ie, (list, tuple)) and len(ie) == 2:
            c = ie[1].get("Custom") if isinstance(ie[1], dict) else None
            return ie[0], c if isinstance(c, int) else None, raw
        return None, None, raw
    m = re.search(r"InstructionError['\"]?:\s*\[(\d+),\s*\{['\"]Custom['\"]:\s*(\d+)", raw)
    if m:
        return int(m.group(1)), int(m.group(2)), raw
    return None, None, raw


def nobag_why(r: dict) -> str | None:
    """Plain-words reason a trade ended with no bag (None when it has one)."""
    tokens = r.get("tokens")
    bag = bool(tokens) if "tokens" in r else bool(r.get("landed_sig"))
    if bag:
        return None
    crew = bool(r.get("crew"))
    err = r.get("landed_err")
    if err:
        ix, code, raw = err_parts(err)
        if code is None:
            if "InsufficientFunds" in raw:
                return "wallet too short of SOL for the buy"
            return "buy landed with an error: %s" % raw[:80]
        txt = _ANCHOR_CODES.get(code) or (_AMM_CODES if crew else _PUMP_CODES).get(code)
        if code == 1:
            txt = "insufficient funds (wallet or token account)"
        extra = []
        if code == 6040:
            if r.get("pool_in_sol") is not None:
                extra.append("%.2f SOL bought into the pool before our read" % r["pool_in_sol"])
            if r.get("min_out_vs_exp") is not None:
                extra.append("our minimum was %.0f%% of the expected tokens" % (100 * r["min_out_vs_exp"]))
        if code == 6005 and r.get("landed_slot") and r.get("slot"):
            try:
                extra.append("we landed %d slots after firing" % (int(r["landed_slot"]) - int(r["slot"])))
            except (TypeError, ValueError):
                pass
        head = txt or "program error"
        return "%s (%s%s)%s" % (head, "error %d" % code, "" if ix is None else ", instruction %d" % ix,
                                ("; " + "; ".join(extra)) if extra else "")
    if r.get("landed", 1) is None or not r.get("landed_slot"):
        return "buy never landed (no route confirmed it before the wait ran out)"
    return "buy landed with no error but no tokens were read in the wallet"


def _trade_view(r: dict, after: dict | None, hold: dict | None, marks: dict | None = None) -> dict:
    sell = r.get("sell") or {}
    mig = r.get("mig_seen") or {}
    tokens = r.get("tokens")
    bag = bool(tokens) if "tokens" in r else bool(r.get("landed_sig"))
    buy = r.get("curve_max_cost")
    net = r.get("true_net_sol")
    # 12-20 (25WKKkk7 +2.9985 SOL with no bag = Jerome's wallet top-up between trades, booked as that trade's net):
    # a trade with no bag can only cost fees, so a gain on one is SOL moved outside the trade: shown as no net
    wallet_note = None
    if not bag and isinstance(net, (int, float)) and net > NOBAG_MAX_GAIN_SOL:
        wallet_note = "wallet changed outside the trade (%+.4f SOL), not P&L" % net
        net = None
    # 12-18: Net % against what the buy really cost (wallet SOL out minus token-account rent, the base the ride
    # stop loss uses); the max-cost cap can be far above it (8a9Uc9Qb: cap 0.764, cost 0.114 SOL)
    cost = r.get("cost_lam") / 1e9 if isinstance(r.get("cost_lam"), (int, float)) and r.get("cost_lam") > 0 else None
    if r.get("crew") and buy is None:
        buy = r.get("crew_sol")
    base = cost or buy
    v = {"ts": _ts(r), "mint": r.get("mint"), "curve": r.get("curve"), "pool": r.get("pool"), "mode": r.get("mode"),
         "ride": bool(r.get("ride")), "trigger": r.get("trigger"), "exit": r.get("exit"), "buy_sol": buy,
         "cost_sol": cost, "tokens": tokens, "bag": bag, "counted": bag and r.get("trade_counted", True) is not False,
         "landed_route": r.get("landed_route"), "landed_slot": r.get("landed_slot"),
         "landed_err": r.get("landed_err"), "no_land": r.get("landed", 1) is None,
         "mig_by": mig.get("by"), "mig_s": mig.get("s_after_land"), "hold_s": r.get("hold_s"),
         "sold_by": sell.get("sold_by"), "sell_slot": sell.get("sell_slot"), "sell_sig": sell.get("sell_sig"),
         "bag_left": r.get("bag_left"), "error": r.get("error"), "net_sol": net,
         "net_pct": round(100 * net / base, 2) if net is not None and base else None,
         "crank_won": (r.get("crank") or {}).get("won"), "wallet_note": wallet_note, "crew": bool(r.get("crew")),
         "why": nobag_why(r)}
    if r.get("crew"):
        v.update({k: r.get(k) for k in CREW_TRADE_KEYS})
        v["ledger_unread"] = r.get("crew_ledger_unread") or []
    if after:
        v.update(sell_after_mig_slots=after.get("sell_after_mig_slots"), big_buy_sol=after.get("big_buy_sol"),
                 mig_slot=after.get("mig_slot"))
    if hold:
        v["hold_after"] = [{"d": x.get("d"), "pct": x.get("vs_sold_pct"), "net_if_held_sol": x.get("net_if_held_sol"),
                            "txs": x.get("txs_since"), "err": x.get("err")} for x in hold.get("hold") or []]
        v["hold_error"] = hold.get("hold_error") or hold.get("error")
    if marks:
        # 12-18 Jerome: P&L had we sold at intervals from the migration to our sell (box gradmarks.py)
        v["marks"] = [{"s": x.get("s"), "net_sol": x.get("net_sol"), "pct": x.get("pct"), "err": x.get("err")}
                      for x in marks.get("marks") or []]
        v["marks_sell"] = marks.get("sell")
        v["marks_error"] = marks.get("error")
        v["mig_to_sell_s"] = marks.get("hold_s")
        v["marks_cost_sol"] = marks.get("cost_sol")
    return v


HOLD_TOTAL_S = (5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300)   # total hold from the migration (gradmarks MARKS)
HOLD_STOP_PCT, HOLD_STOP_FROM_S = -30.0, 2                          # Jerome's live ride stop: SL 30 from +2 s


def total_hold_path(t: dict) -> tuple[list, str | None]:
    """12-24 (Jerome: the hold-after table measured from OUR SELL mixes different total holds, so you can't read the
    best hold off it): one trade's net SOL at points in time measured from the WINNING MIGRATION, joined from
    gradmarks (marks before our sell), our real sell, and hold-after (delays after our sell, priced with our sell
    undone). Returns ([(s, net_sol, source)], why-not) sorted by s; source mark / sell / after."""
    s_sell = t.get("mig_to_sell_s")
    if s_sell is None or t.get("net_sol") is None:
        return [], ("no marks row (gradmarks has not priced this trade)" if not t.get("marks") and
                    t.get("mig_to_sell_s") is None else "no migration -> sell time")
    pts = [(x["s"], x["net_sol"], "mark") for x in t.get("marks") or []
           if x.get("net_sol") is not None and x.get("s") is not None and x["s"] < s_sell]
    pts.append((s_sell, t["net_sol"], "sell"))
    pts += [(s_sell + x["d"], x["net_if_held_sol"], "after") for x in t.get("hold_after") or []
            if x.get("net_if_held_sol") is not None and x.get("d")]
    return sorted(pts), None


def hold_total_value(pts: list, s_sell: float, T: float) -> tuple[float | None, str]:
    """Net SOL had we held T s from the migration. Exact when a point sits at T; between two points AFTER our sell
    (hold-after grid 5/15/30/60/120/300) the value is linearly interpolated ('interp', an estimate); before our
    sell only a mark at exactly T counts (gradmarks prices every HOLD_TOTAL_S mark). Else (None, reason)."""
    for s, n, src in pts:
        if abs(s - T) < 1e-9:
            return n, ("sell" if src == "sell" else "exact")
    if T < s_sell:
        return None, "mark missing / unreadable"
    after = [(s, n) for s, n, src in pts if s >= s_sell]
    lo = [p for p in after if p[0] < T]
    hi = [p for p in after if p[0] > T]
    if not hi:
        return None, ("beyond hold-after (sell + 300 s)" if len(after) > 1 else "no hold-after row")
    (s0, n0), (s1, n1) = lo[-1], hi[0]
    return n0 + (n1 - n0) * (T - s0) / (s1 - s0), "interp"


def _stop_exit(pts: list, T: float, cost: float | None) -> tuple[float | None, bool]:
    """With the live stop (SL 30 from +2 s): first known point at or after +2 s, up to T, at <= -30% of cost ends
    the trade at that point's value. Rough: points are 5-60 s apart, so a trip between them is missed and the fill
    is the point's value, not the trip."""
    if not cost:
        return None, False
    for s, n, _ in pts:
        if s > T:
            break
        if s >= HOLD_STOP_FROM_S and 100 * n / cost <= HOLD_STOP_PCT:
            return n, True
    return None, False


def hold_total(bag: list, holds=HOLD_TOTAL_S, common=(60, 120, 300)) -> dict:
    """Rows per total hold T: n covered, exact / interpolated, mean / median % of cost, win, net SOL if held T
    (plain, and with the live stop), net as sold for the SAME trades, and why the rest are not covered; plus the
    same columns on the trades covered at every 'common' hold so 60 vs 120 vs 300 compare like for like."""
    per = []
    for t in bag:
        pts, why = total_hold_path(t)
        cost = t.get("cost_sol") or t.get("marks_cost_sol")       # real buy cost = the live stop's base
        vals = {}
        for T in holds:
            if why:
                vals[T] = (None, why, None, False)
                continue
            n, how = hold_total_value(pts, t["mig_to_sell_s"], T)
            sn, hit = _stop_exit(pts, T, cost) if n is not None else (None, False)
            vals[T] = (n, how, sn if hit else n, hit)
        per.append((t, cost, vals))

    def row(T, items):
        got = [(t, c, v[T]) for t, c, v in items if v[T][0] is not None]
        miss: dict = {}
        for _, _, v in items:
            if v[T][0] is None:
                miss[v[T][1]] = miss.get(v[T][1], 0) + 1
        nets = [x[2][0] for x in got]
        snets = [x[2][2] for x in got]
        pcts = [100 * x[2][0] / x[1] for x in got if x[1]]
        spcts = [100 * x[2][2] / x[1] for x in got if x[1]]
        return {"s": T, "n": len(got), "of": len(items),
                "exact": sum(1 for x in got if x[2][1] in ("exact", "sell")),
                "interp": sum(1 for x in got if x[2][1] == "interp"),
                "at_sell": sum(1 for x in got if x[2][1] == "sell"),
                "mean_pct": statistics.fmean(pcts) if pcts else None,
                "median_pct": statistics.median(pcts) if pcts else None,
                "win_pct": 100 * sum(n > 0 for n in nets) / len(nets) if nets else None,
                "net_sol": round(sum(nets), 6), "net_stop_sol": round(sum(snets), 6),
                "stop_mean_pct": statistics.fmean(spcts) if spcts else None,
                "stopped": sum(1 for x in got if x[2][3]),
                "net_sold_sol": round(sum(x[0]["net_sol"] for x in got), 6),
                "missing": sorted(miss.items(), key=lambda kv: -kv[1])}
    rows = [row(T, per) for T in holds]
    both = [x for x in per if all(x[2][T][0] is not None for T in common)]
    return {"rows": rows, "common_holds": list(common), "common_n": len(both),
            "common": [row(T, both) for T in common] if both else [],
            "trades": len(bag), "with_marks": sum(1 for t in bag if t.get("mig_to_sell_s") is not None)}


CREW_TRADE_KEYS = ("slot", "landed_slot", "land_slots_after_mig", "pool_read_lag", "pool_in_sol", "rts", "top10",
                   "buys_in_slot", "buy_sol_in_slot", "mig_payer", "crew_sol", "crew_net_sol", "landed_err",
                   "min_out_vs_exp", "top1", "rearm", "waited", "after_rearm")
CREW_DEC_KEYS = ("t", "curve", "mint", "pool", "slot", "skip", "armed", "error", "buys_in_slot", "buy_sol_in_slot",
                 "mig_payer", "mig_payer_bought", "watched", "rts", "top10", "rts_state", "pool_in_sol",
                 "pool_read_lag", "pool_match", "wallet_sol", "crew_sol", "need_sol", "fee_sol")


def _crew_skip_key(s) -> str:
    return re.sub(r"[-+]?\d[\d.]*", "#", str(s).split(" (")[0].split(":")[0])[:60]   # 'rts # > ...' groups


# 12-29 (Jerome: "the sniper column should also show top10 holder skips and rts skips ... for the history"): the ride
# gate skip text carries the value and the limit ("rts 0.412 > GRAD_RIDE_MAX_RTS 0.350", "top10 0.512 >=
# GRAD_RIDE_MAX_TOP10 0.500", "top1 ... > GRAD_RIDE_MAX_TOP1 ...", "rts unknown (history tail, chunks 6/6)").
_GATE_RX = re.compile(r"^(rts|top10|top1) ([\d.]+) (>=?) GRAD_RIDE_MAX_\w+ ([\d.]+)")
_GATE_UNK_RX = re.compile(r"^(rts|top10|top1) unknown(?: \((.*)\))?")


def ride_gate(skip) -> dict | None:
    """Ride skip text -> {gate, val, lim, op} for an over-the-limit skip, {gate, unknown: why} for a not-yet-known
    one, None for any other skip."""
    s = str(skip or "")
    m = _GATE_RX.match(s)
    if m:
        return {"gate": m.group(1), "val": float(m.group(2)), "op": m.group(3), "lim": float(m.group(4))}
    m = _GATE_UNK_RX.match(s)
    if m:
        return {"gate": m.group(1), "unknown": (m.group(2) or "")[:60]}
    return None


def crew_open_from_log(log: list[str]) -> list[dict]:
    """Tester buys in flight: a '[garm] CREW <m8> MATCH ... -> BUY' log line with no '[garm] TRADE crew <m8>' line
    after it (the trade row is only written once the bag is sold). Last such line per mint wins."""
    opened: dict = {}
    for i, line in enumerate(log):
        mm = re.search(r"\[garm\] CREW (\w{1,8}) MATCH slot (\d+).*-> BUY ([\d.]+) SOL", line)
        if mm:
            o = {"m8": mm.group(1), "slot": int(mm.group(2)), "sol": float(mm.group(3)), "i": i}
            for k, rx in (("buys_in_slot", r"curve buys (\d+)"), ("buy_sol_in_slot", r"curve buys \d+ \(([\d.]+) SOL"),
                          ("rts", r"rts ([\d.]+)"), ("top10", r"top10 ([\d.]+)"),
                          ("pool_in_sol", r"pool in ([+-][\d.]+) SOL"), ("pool_read_lag", r"read \+(\d+) slots")):
                x = re.search(rx, line)
                if x:
                    o[k] = int(x.group(1)) if k in ("buys_in_slot", "pool_read_lag") else float(x.group(1))
            opened[mm.group(1)] = o
            continue
        mm = re.search(r"\[garm\] (?:TRADE crew|CREW BAG LEFT) (\w{1,8})", line)
        if mm and "TRADE crew" in line:
            opened.pop(mm.group(1), None)
    for o in opened.values():
        o["phase"] = "selling" if any("[garm] CREW %s exit" % o["m8"] in x for x in log[o["i"]:]) else "holding"
        o.pop("i", None)
    return list(opened.values())


# 01-02 (Jerome on 8PWxjHVD: bought on a failed migrate attempt (3012, re-armed), then the real migration 108 slots
# later was skipped on rts 0.384 > 0.35; "just need the info on the trader for all the attempts, not just the first
# one"): every bundle-trader row of a coin in slot order = one attempt line each, plus one plain result for the coin.
#   garm_crew_wait    the curve wasn't complete yet: waiting for the migration after its completing buy
#   garm_crew         a decision: skip (why) or error (the armed BUY itself is the garm_trade crew row)
#   garm_trade crew   the buy: bag (net) or no bag (nobag_why), re-armed n/N after a 3012
#   garm_crew_repeat  a later migration message for a coin already decided (ignored by the trader)
# Wait / repeat rows went to the slim events file before 01-02 (kind, curve, mint, t, slot only).


def _att_one(r: dict) -> dict:
    k = r.get("kind")
    a = {"ts": _ts(r), "slot": r.get("slot"), "rts": r.get("rts"), "top10": r.get("top10"), "top1": r.get("top1")}
    if k == "garm_crew_wait":
        if r.get("end") == "timeout":
            a.update(act="wait", res="stopped waiting: no completing buy seen after %s attempts" % r.get("attempts"),
                     slot=r.get("first_slot") or r.get("slot"))
        elif r.get("error"):
            a.update(act="error", res="wait check error: %s" % str(r["error"])[:100])
        else:
            rem = r.get("ws_rem_sol")
            a.update(act="wait", res="migration attempt seen with the curve %s from complete: waiting for the one "
                     "after the completing buy" % ("%.2f SOL" % rem if isinstance(rem, (int, float)) else "not yet"))
        return a
    if k == "garm_crew_repeat":
        a.update(act="repeat", res="another migration seen after the coin was decided: ignored")
        return a
    if k == "garm_trade":
        a.update(act="buy", net_sol=r.get("net_sol"), net_pct=r.get("net_pct"), bag=r.get("bag"), mint=r.get("mint"))
        if r.get("bag"):
            a["res"] = "bought %s SOL: %s, exit %s" % (
                "%.3f" % r["cost_sol"] if r.get("cost_sol") else r.get("buy_sol"),
                "net %+.4f SOL" % r["net_sol"] if r.get("net_sol") is not None else "net unread", r.get("exit") or "-")
        else:
            a["res"] = "no bag: %s" % (r.get("why") or "buy gave no tokens")
        if isinstance(r.get("rearm"), int):
            a["res"] += "; re-armed for the next migration (%d)" % r["rearm"]
        elif r.get("rearm"):
            a["res"] += "; not re-armed (%s)" % r["rearm"]
    elif r.get("error"):
        a.update(act="error", res="error: %s" % str(r["error"])[:100])
    else:
        a.update(act="skip", res="skipped: %s" % str(r.get("skip") or "no reason logged")[:140])
    w = r.get("waited")
    if isinstance(w, dict) and w.get("attempts"):
        a["waited"] = "fired after %s earlier attempt%s (%s slots, %s s)" % (
            w["attempts"], "" if w["attempts"] == 1 else "s", w.get("slots"), w.get("s"))
    return a


def crew_coins(crew_rows: list[dict], events: list[dict], trades: list[dict], now: float, n: int = 80) -> list[dict]:
    """Every bundle-trader attempt per coin (curve), oldest first, with the slots since the attempt before it and a
    final result. Coins whose only rows are 'not bundled' skips are left out (no attempt worth showing)."""
    src = [r for r in crew_rows if r.get("kind") in ("garm_crew", "garm_crew_wait", "garm_crew_repeat")]
    seen = {(r.get("kind"), r.get("curve"), r.get("slot"), r.get("end")) for r in src}
    for e in events:                  # rows shipped before 01-02 (slim), unless the whole row is in crew.jsonl too
        if e.get("kind") in ("garm_crew_wait", "garm_crew_repeat") and \
                (e.get("kind"), e.get("curve"), e.get("slot"), e.get("end")) not in seen:
            src.append(e)
    by: dict = {}
    mints: dict = {}
    for r in src:
        if r.get("curve"):
            by.setdefault(r["curve"], []).append(_att_one(r))
            if r.get("mint"):
                mints[r["curve"]] = r["mint"]
    pools: dict = {r["curve"]: r["pool"] for r in crew_rows if r.get("curve") and r.get("pool")}
    for t in trades:
        if t.get("curve"):
            by.setdefault(t["curve"], []).append(_att_one(dict(t, kind="garm_trade")))
            mints[t["curve"]] = t.get("mint") or mints.get(t["curve"])
            if t.get("pool"):
                pools[t["curve"]] = t["pool"]
    out = []
    for curve, att in by.items():
        if all(a["act"] == "skip" and a["res"].startswith("skipped: not bundled") for a in att):
            continue
        att.sort(key=lambda a: (a.get("slot") or 0, a.get("ts") or 0))
        prev = None
        for a in att:
            a["slots_after_prev"] = (a["slot"] - prev) if isinstance(a.get("slot"), int) and isinstance(prev, int) \
                else None
            if isinstance(a.get("slot"), int):
                prev = a["slot"]
        main = [a for a in att if a["act"] != "repeat"] or att
        last, buys = main[-1], [a for a in att if a["act"] == "buy"]
        bag = [a for a in buys if a.get("bag")]
        if bag:
            b = bag[-1]
            final = "bought: %s" % ("net %+.4f SOL%s" % (b["net_sol"], " (%+.1f%%)" % b["net_pct"]
                                    if b.get("net_pct") is not None else "") if b.get("net_sol") is not None
                                    else "net unread")
        elif last["act"] == "skip":
            final = "not bought: " + last["res"][len("skipped: "):]
        elif last["act"] == "buy":
            final = "no bag" + (", waiting for the next migration" if "re-armed" in last["res"]
                                and (now - (last.get("ts") or 0)) < 1800 else
                                ", no later migration seen" if "re-armed" in last["res"] else "")
        elif last["act"] == "wait":
            final = "waiting for the completing buy" if not last["res"].startswith("stopped") and \
                (now - (last.get("ts") or 0)) < 1800 else "never fired (" + last["res"] + ")"
        else:
            final = last["res"]
        net = sum(a.get("net_sol") or 0 for a in buys if a.get("net_sol") is not None)
        out.append({"curve": curve, "mint": mints.get(curve), "pool": pools.get(curve), "final": final,
                    "net_sol": round(net, 6) if buys else None, "bought": bool(bag), "n": len(att),
                    "ts": max((a.get("ts") or 0) for a in att) or None, "attempts": att})
    out.sort(key=lambda c: c["ts"] or 0)
    return out[-n:][::-1]


def _crew_feed(d: str, trades: list[dict], log: list[str], status: dict, now: float, n_rows: int = 150,
               events: list[dict] | None = None) -> dict:
    rows = boxdip._rows(os.path.join(d, "crew.jsonl"), max_bytes=CREW_KEEP)
    dec = [r for r in rows if r.get("kind") == "garm_crew"]
    paper = [r for r in rows if r.get("kind") == "garm_crew_paper"]
    # decisions = every logged garm_crew row (skips) + every tester trade (the armed BUY row is written at the end)
    decs = [{k: r.get(k) for k in CREW_DEC_KEYS} | {"ts": _ts(r), "decision": "skip" if r.get("skip") else
             ("error" if r.get("error") else "match")} for r in dec]
    for t in trades:
        decs.append({k: t.get(k) for k in CREW_DEC_KEYS if k in t} | {
            "ts": t["ts"], "decision": "BUY", "mint": t["mint"], "curve": t["curve"], "pool": t["pool"],
            "net_sol": t["net_sol"], "bag": t["bag"]})
    decs.sort(key=lambda x: x.get("ts") or 0)
    d24 = [x for x in decs if (x.get("ts") or 0) >= now - 86400]
    sk: dict = {}
    for x in d24:
        if x.get("skip"):
            k = _crew_skip_key(x["skip"])
            sk[k] = sk.get(k, 0) + 1
    pv = []
    for r in paper:
        pv.append({"ts": _ts(r), "mint": r.get("mint"), "curve": r.get("curve"), "slot": r.get("slot"),
                   "skip": r.get("skip"), "exit": r.get("exit"), "pct": r.get("paper_pct"),
                   "net_sol": r.get("paper_net_sol"), "entry_slots_after_mig": r.get("entry_slots_after_mig"),
                   "entry_quote_sol": r.get("entry_quote_sol"), "error": r.get("error")})
    pn = [x["pct"] for x in pv if x.get("pct") is not None]
    traded = {(t.get("mint") or "")[:8] for t in trades}
    opn = [o for o in crew_open_from_log(log) if o["m8"] not in traded]
    env = {}
    for pr in (status.get("procs") or []):
        env.update({k: v for k, v in (pr.get("env") or {}).items() if k.startswith("GRAD_CREW")})
    return {"settings": env, "open": opn, "coins": crew_coins(rows, events or [], trades, now),
            "trades": trades[-200:], "n_trades": len(trades),
            "stats": {"all": _stats(trades), "last_24h": _stats([t for t in trades if (t["ts"] or 0) >= now - 86400])},
            "decisions": decs[-n_rows:], "n_decisions": len(decs), "decisions_24h": len(d24),
            "buys_24h": sum(1 for x in d24 if x["decision"] == "BUY"),
            "skips_24h": sorted(sk.items(), key=lambda kv: -kv[1])[:12],
            "paper": pv[-n_rows:], "paper_stats": {
                "n": len(pn), "mean_pct": statistics.fmean(pn) if pn else None,
                "median_pct": statistics.median(pn) if pn else None,
                "win_pct": 100 * sum(p > 0 for p in pn) / len(pn) if pn else None,
                "net_sol": round(sum(x["net_sol"] or 0 for x in pv), 6)}}


# -- 12-31 ride skip stats over every completed curve (Jerome: "stats for skips the same way as we have for bundled
# traders, that includes curve completed outside of our window etc.") ---------------------------------------------------
# Universe = every standard migration the dip runner's grad_watch verified (migs.jsonl: cls ok, seed 50-100 SOL) plus
# every completion gradlive.py saw on a watched curve (completions.json). One reason per curve, keyed by mint:
#   bought / fired, no bag / measure only           what the sniper did
#   limit: rts / top10 / top1 over                  a real gate fail (value over the limit)
#   data not loaded in time (...)                   rts / top10 / top1 still unknown when the trigger came (history
#                                                   loading, tail not caught up, balance read missing or stale)
#   history capped / credit budget                  grad_rts refused to load the curve (too many txs / day budget)
#   busy / blocked / limits / dust / stale / ...    the other skip texts, grouped
#   no sniper decision, split by what we know:      sniper not running (no grad_arm minute row within 3 min) /
#     never on our watch list (completed from further out than the WS window, e.g. one big buy) /
#     jumped past the buy cap (gradlive's last open read had more SOL left than the cap) /
#     inside the cap, no decision (a real miss) / watched, no trigger (window not logged: older gradlive or no read)
# The deciding skip is the sniper's last ride skip on that coin at or before the completion.
MISS_ORDER = ("bought", "fired, no bag", "measure only (would have fired)", "limit: rts over", "limit: top10 over",
              "limit: top1 over", "data not loaded in time", "history capped / credit budget", "busy (a trade open)",
              "blocked", "trade limits / wallet / halt", "dust completion", "stale push / shred", "not tradable",
              "other skip", "sniper not running", "never on our watch list", "jumped past the buy cap",
              "watched, no trigger (window not logged)", "inside the cap, no decision")


def miss_reason(skip) -> tuple[str, str | None]:
    """Ride skip text -> (reason group, detail)."""
    s = str(skip or "")
    if _is_measure_skip(s):
        return "measure only (would have fired)", None
    g = ride_gate(s)
    if g and g.get("val") is not None:
        return "limit: %s over" % g["gate"], "%s %.3f %s %.3f" % (g["gate"], g["val"], g["op"], g["lim"])
    if g:
        why = g.get("unknown") or ""
        if re.search(r"capped|budget|too busy", why):
            return "history capped / credit budget", "%s unknown (%s)" % (g["gate"], why)
        return "data not loaded in time", "%s unknown (%s)" % (g["gate"], why)
    low = s.lower()
    for key, grp in (("busy", "busy (a trade open)"), ("blocked", "blocked"), ("max trades", "trade limits / wallet / halt"),
                     ("max loss", "trade limits / wallet / halt"), ("halt file", "trade limits / wallet / halt"),
                     ("wallet ", "trade limits / wallet / halt"), ("nonce", "trade limits / wallet / halt"),
                     ("blockhash", "trade limits / wallet / halt"), ("dust", "dust completion"),
                     ("stale", "stale push / shred"), ("not tradable", "not tradable"), ("no mint", "not tradable")):
        if key in low:
            return grp, s[:80]
    return "other skip", s[:80]


def ride_misses(d: str, trades: list[dict], ev: list[dict], now: float, n_rows: int = 200) -> dict:
    by_mint: dict = {}
    pools: dict = {}
    verify: dict = {}
    excluded: dict = {}
    for r in boxdip._rows(os.path.join(d, "migs.jsonl"), max_bytes=MIGS_KEEP):
        if r.get("k") == "m" and r.get("pool"):
            pools.setdefault(r["pool"], r)              # first attempt per pool
        elif r.get("k") == "v" and r.get("pool"):
            verify[r["pool"]] = r
    for pool, m in pools.items():
        v = verify.get(pool)
        if v is None:
            excluded["not verified yet"] = excluded.get("not verified yet", 0) + 1
            continue
        if not v.get("ok"):
            k = "failed / repeat attempt (%s)" % v.get("cls")
            excluded[k] = excluded.get(k, 0) + 1
            continue
        seed = (v.get("seed_sol") or 0) / 1e9
        if not 50 <= seed <= 100:
            excluded["non-standard (seed outside 50-100 SOL)"] = excluded.get(
                "non-standard (seed outside 50-100 SOL)", 0) + 1
            continue
        if m.get("mint"):
            by_mint.setdefault(m["mint"], {"mint": m["mint"], "t": m.get("ts"), "seed_sol": round(seed, 1),
                                           "src": "migration"})
    for c in comps_list(d, COMPS_KEEP):
        mint = c.get("mint")
        if not mint:
            continue
        row = by_mint.setdefault(mint, {"mint": mint, "t": c.get("t_complete"), "src": "gradlive"})
        row.update(curve=c.get("curve"), symbol=c.get("symbol"), real_sol=c.get("real_sol"),
                   left_before_sol=c.get("left_before_sol"), cap_sol=c.get("cap_sol"), seen_before=c.get("seen_before"),
                   gl=True)
        if c.get("t_complete"):
            row["t"] = c["t_complete"]
    alive = sorted(_ts(e) or 0 for e in ev if e.get("kind") == "garm_rpc_min")
    watched = {e.get("mint") for e in ev if e.get("kind") == "garm_shred_mig" and e.get("mint")}
    dec: dict = {}
    for e in ev:
        if e.get("kind") != "garm" or not e.get("mint"):
            continue
        dec.setdefault(e["mint"], []).append(e)
    tr = {}
    for t in trades:
        if t.get("mint"):
            tr.setdefault(t["mint"], t)
    ev_from = min((_ts(e) or now) for e in ev) if ev else now

    def sniper_alive(t):
        if not alive or t is None:
            return None
        i = bisect.bisect_left(alive, t - 180)
        return i < len(alive) and alive[i] <= t + 180

    rows = []
    for mint, r in by_mint.items():
        t = r.get("t")
        if t is None or t < ev_from:
            continue                                     # before the oldest sniper row we hold: can't tell
        es = [e for e in dec.get(mint, []) if (_ts(e) or 0) <= (t or now) + 30]
        detail = None
        if mint in tr:
            reason = "bought" if tr[mint].get("bag") else "fired, no bag"
            detail = tr[mint].get("exit")
        elif any(not e.get("skip") for e in es):
            reason = "fired, no bag"
        elif es:
            reason, detail = miss_reason(es[-1]["skip"])
        elif sniper_alive(t) is False:
            reason = "sniper not running"
        elif r.get("gl") and r.get("left_before_sol") is not None and r.get("cap_sol") is not None:
            if r["left_before_sol"] > r["cap_sol"]:
                reason = "jumped past the buy cap"
                detail = "last read %.2f SOL left, cap %.2f" % (r["left_before_sol"], r["cap_sol"])
            else:
                reason = "inside the cap, no decision"
                detail = "last read %.2f SOL left, cap %.2f" % (r["left_before_sol"], r["cap_sol"])
        elif r.get("gl") or mint in watched:
            reason = "watched, no trigger (window not logged)"
            if r.get("seen_before") is False:
                detail = "first read already complete"
        else:
            reason = "never on our watch list"
        rows.append({"t": t, "mint": mint, "curve": r.get("curve"), "symbol": r.get("symbol"),
                     "seed_sol": r.get("seed_sol"), "real_sol": r.get("real_sol"),
                     "left_before_sol": r.get("left_before_sol"), "cap_sol": r.get("cap_sol"),
                     "reason": reason, "detail": detail, "skips": len(es)})
    rows.sort(key=lambda x: -(x["t"] or 0))

    def count(rs):
        c: dict = {}
        for x in rs:
            c[x["reason"]] = c.get(x["reason"], 0) + 1
        return c
    c24, call = count([x for x in rows if (x["t"] or 0) >= now - 86400]), count(rows)
    order = [k for k in MISS_ORDER if k in call] + sorted(k for k in call if k not in MISS_ORDER)
    return {"since": ev_from if rows else None, "n": len(rows), "n_24h": sum(c24.values()),
            "table": [{"reason": k, "n_24h": c24.get(k, 0), "n": call[k]} for k in order],
            "excluded": sorted(excluded.items(), key=lambda kv: -kv[1]), "rows": rows[:n_rows],
            "migs_on": bool(pools), "gl_window": any(x.get("left_before_sol") is not None for x in rows)}


def _stats(ts: list[dict]) -> dict:
    bag = [t for t in ts if t["bag"] and t["net_sol"] is not None]
    nets = [t["net_sol"] for t in bag]
    pcts = [t["net_pct"] for t in bag if t["net_pct"] is not None]
    exits: dict = {}
    for t in bag:
        exits[t["exit"] or "-"] = exits.get(t["exit"] or "-", 0) + 1
    fees = [t["net_sol"] for t in ts if not t["bag"] and t["net_sol"] is not None]
    out = {"n": len(bag), "attempts": len(ts), "no_bag": len(ts) - len([t for t in ts if t["bag"]]),
           "net_sol": round(sum(nets), 6) if nets else 0.0, "no_bag_sol": round(sum(fees), 6) if fees else 0.0,
           "total_sol": round(sum(nets) + sum(fees), 6),
           "mean_sol": statistics.fmean(nets) if nets else None,
           "median_sol": statistics.median(nets) if nets else None,
           "mean_pct": statistics.fmean(pcts) if pcts else None,
           "median_pct": statistics.median(pcts) if pcts else None,
           "win_pct": 100 * sum(x > 0 for x in nets) / len(nets) if nets else None,
           "best_sol": max(nets) if nets else None, "worst_sol": min(nets) if nets else None,
           "exits": exits, "bag_left": sum(1 for t in ts if t.get("bag_left")),
           "errors": sum(1 for t in ts if t.get("error"))}
    # hold-after: mean move vs our sell at each delay, and what holding would have made in sum
    by: dict = {}
    for t in bag:
        for x in t.get("hold_after") or []:
            if x.get("pct") is None:
                continue
            b = by.setdefault(x["d"], {"pcts": [], "held": 0.0, "sold": 0.0})
            b["pcts"].append(x["pct"])
            if x.get("net_if_held_sol") is not None:
                b["held"] += x["net_if_held_sol"]
                b["sold"] += t["net_sol"]
    # 12-18 migration -> sell marks: what selling every trade at +s after the migration would have made in sum
    mk: dict = {}
    for t in bag:
        for x in t.get("marks") or []:
            if x.get("net_sol") is None:
                continue
            b = mk.setdefault(x["s"], {"nets": [], "pcts": [], "sold": 0.0})
            b["nets"].append(x["net_sol"])
            if x.get("pct") is not None:
                b["pcts"].append(x["pct"])
            b["sold"] += t["net_sol"]
    out["marks"] = [{"s": s, "n": len(b["nets"]), "net_sol": round(sum(b["nets"]), 6),
                     "net_sold_sol": round(b["sold"], 6),
                     "mean_pct": statistics.fmean(b["pcts"]) if b["pcts"] else None,
                     "median_pct": statistics.median(b["pcts"]) if b["pcts"] else None,
                     "win_pct": 100 * sum(n > 0 for n in b["nets"]) / len(b["nets"])} for s, b in sorted(mk.items())]
    out["hold_total"] = hold_total(bag)      # 12-24: return at each TOTAL hold from the migration
    out["hold_after"] = [{"d": d, "n": len(b["pcts"]), "mean_pct": statistics.fmean(b["pcts"]),
                          "median_pct": statistics.median(b["pcts"]), "up_pct": 100 * sum(p > 0 for p in b["pcts"])
                          / len(b["pcts"]), "net_if_held_sol": round(b["held"], 6), "net_sold_sol": round(b["sold"], 6)}
                         for d, b in sorted(by.items())]
    return out


MEASURE_SKIP = "ride measure only"
RIDE_START = "[garm] RIDE: wait"                  # grad_arm's ride banner, printed once per start
RIDE_MEASURE_LINE = "RIDE MEASURE ONLY"           # grad_arm cbd6a755: printed after it when GRAD_RIDE_FIRE=0


def _is_measure_skip(skip) -> bool:
    return str(skip or "").startswith(MEASURE_SKIP)


def ride_mode(status: dict, log_tail: list) -> dict:
    """12-21 (Jerome: the tab said ARMED while the ride was measure only): the ride's real state.
    armed = --fire + CONFIRM=1 and GRAD_RIDE_FIRE not 0; measure = --fire + CONFIRM=1 with GRAD_RIDE_FIRE=0 (ride
    triggers logged as 'ride measure only' skips, the bundle tester may still be armed); dry = no --fire / CONFIRM;
    stopped = no grad_arm process. GRAD_RIDE_FIRE comes from the process env (gradship ships GRAD_*); when it is
    not in the env, the newest start banner in the log tail decides (RIDE MEASURE ONLY right after it = measure)."""
    procs = status.get("procs") or []
    if not procs:
        return {"mode": "stopped", "source": "procs"}
    fire = any("--fire" in (p.get("cmd") or "") and (p.get("env") or {}).get("CONFIRM") == "1" for p in procs)
    if not fire:
        return {"mode": "dry", "source": "procs"}
    vals = [(p.get("env") or {}).get("GRAD_RIDE_FIRE") for p in procs]
    vals = [v for v in vals if v is not None]
    if vals:
        return {"mode": "measure" if all(str(v).strip() == "0" for v in vals) else "armed", "source": "env"}
    start = meas = -1
    for i, x in enumerate(log_tail):
        if RIDE_START in x:
            start = i
        elif RIDE_MEASURE_LINE in x:
            meas = i
    if meas >= 0 and meas > start:
        return {"mode": "measure", "source": "log"}
    return {"mode": "armed", "source": "log" if start >= 0 else "default"}


def feed(d: str, now: float | None = None, n_events: int = 150, log_lines: int = 200) -> dict:
    """Dashboard payload: trades joined with their ride_after / hold-after rows, stats overall / 24 h / by UTC day,
    recent triggers with skip reasons, the log tail and the shipper's heartbeat (processes, settings, wallet)."""
    now = time.time() if now is None else now
    m = boxdip._meta(d)
    rows = boxdip._rows(os.path.join(d, "trades.jsonl"))
    afters, holds, marks, trades = {}, {}, {}, []
    for r in rows:
        k = r.get("kind")
        if k == "garm_ride_after" and r.get("sell_sig"):
            afters[r["sell_sig"]] = r
        elif k == "garm_ride_after" and r.get("curve"):
            afters.setdefault("curve:" + r["curve"], r)
        elif k == "garm_ride_hold" and r.get("sell_sig") and r.get("v", 1) >= 3:
            holds[r["sell_sig"]] = r                     # newest v3 row wins (v1/v2 had paging bugs)
        elif k == "garm_ride_marks" and r.get("sell_sig"):
            marks[r["sell_sig"]] = r                     # newest row wins
        elif k == "garm_trade":
            trades.append(r)
    seen, out = set(), []
    for r in trades:
        key = ((r.get("variants") or [{}])[0].get("sig"), r.get("curve"), r.get("t"))
        if key in seen:                                  # shipped twice (should not happen; belt and braces)
            continue
        seen.add(key)
        sig = (r.get("sell") or {}).get("sell_sig")
        out.append(_trade_view(r, afters.get(sig) if sig else afters.get("curve:" + (r.get("curve") or "")),
                               holds.get(sig) if sig else None, marks.get(sig) if sig else None))
    out.sort(key=lambda t: t["ts"] or 0)
    crew_tr = [t for t in out if t.get("crew")]
    out = [t for t in out if not t.get("crew")]          # ride totals stay ride-only (12-21 Jerome)
    days: dict = {}
    for t in out:
        if t["ts"]:
            days.setdefault(time.strftime("%Y-%m-%d", time.gmtime(t["ts"])), []).append(t)
    ev = boxdip._rows(os.path.join(d, "events.jsonl"), max_bytes=3_000_000)
    trig = [e for e in ev if e.get("kind") == "garm"]
    t24 = [e for e in trig if (_ts(e) or 0) >= now - 86400]
    skips: dict = {}
    gate_skips: list = []
    measured: list = []
    for e in t24:
        if e.get("skip"):
            if _is_measure_skip(e["skip"]):              # 12-21 GRAD_RIDE_FIRE=0: a measure decision, not a miss
                measured.append(e)
                continue
            s = _crew_skip_key(e["skip"])                # 12-29: numbers -> '#', so 'rts # > ...' is one row
            skips[s] = skips.get(s, 0) + 1
            g = ride_gate(e["skip"])
            if g:
                gate_skips.append(g | {"ts": _ts(e), "curve": e.get("curve"), "mint": e.get("mint"),
                                       "rem_sol": e.get("rem_sol"), "trigger": e.get("trigger")})
    # 12-18 live section: what the sniper did per curve in the last 24 h (joined with the live curves / completions)
    by_curve: dict = {}
    for e in t24:
        c = e.get("curve")
        if not c:
            continue
        b = by_curve.setdefault(c, {"fired": [], "skip": None, "ts": None})
        if e.get("skip") and _is_measure_skip(e["skip"]):
            b["measured"] = True                         # would have fired; ride is measure only
            b["skip"] = None
            b["gate"] = None
        elif e.get("skip"):
            b["skip"] = str(e["skip"])[:80]
            g = ride_gate(e["skip"])
            b["gate"] = g
            if g and g.get("val") is not None:
                b["gate_skips"] = b.get("gate_skips", 0) + 1
        elif e.get("mode") and e["mode"] not in b["fired"]:
            b["fired"].append(e["mode"])
        b["ts"] = _ts(e)
    for t in out:
        if t.get("curve") and (t["ts"] or 0) >= now - 86400:
            b = by_curve.setdefault(t["curve"], {"fired": [], "skip": None, "ts": t["ts"]})
            b.update(trade_net_sol=t["net_sol"], trade_net_pct=t["net_pct"], trade_exit=t["exit"], bag=t["bag"])
    log, crew_log, tail = [], [], []
    try:
        with open(os.path.join(d, "log.txt"), "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - 1_000_000))
            tail = fh.read().decode("utf-8", "replace").splitlines()
            log = tail[-log_lines:]
            crew_log = [x for x in tail if "CREW" in x or "TRADE crew" in x]   # open tester bags (300 s hold)
    except OSError:
        pass
    last = m.get("last_seen")
    ride = ride_mode(m.get("status") or {}, tail)
    return {"built_ts": now, "last_seen": last, "age_s": (now - last) if last else None,
            "rx": m.get("rx", {}), "status": m.get("status") or {},
            "trades": out[-200:], "n_trades": len(out),
            "stats": {"all": _stats(out), "last_24h": _stats([t for t in out if (t["ts"] or 0) >= now - 86400])},
            "days": [{"day": k, **_stats(v)} for k, v in sorted(days.items())],
            "ride_mode": ride, "measured_24h": len(measured),
            "measured": [{k: e.get(k) for k in ("mint", "curve", "trigger", "rem_sol")} | {"ts": _ts(e)}
                         for e in measured[-50:]],
            "triggers_24h": len(t24), "skips_24h": sorted(skips.items(), key=lambda kv: -kv[1])[:12],
            "gate_skips": gate_skips[-200:][::-1],
            "events": [{k: e.get(k) for k in ("kind", "mode", "trigger", "mint", "curve", "skip", "rem_sol",
                                               "curve_max_cost", "error")} | {"ts": _ts(e)} for e in ev[-n_events:]],
            "by_curve": by_curve, "log": log,
            "completions": comps_list(d),                # 12-31 stored completed curves (survive restarts)
            "ride_misses": ride_misses(d, out, ev, now),
            "crew": _crew_feed(d, crew_tr, crew_log, m.get("status") or {}, now, events=ev)}
